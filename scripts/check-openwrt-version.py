#!/usr/bin/env python3
"""检查 OpenWrt 官方最新稳定版，与 config/build.conf 的 VERSION 对比。

设计目的：把「每次出镜像前人工查官方版本」这一步自动化，杜绝用旧版本构建。

用法（在 openwrt-imagebuilder 仓库根目录执行）：
    python scripts/check-openwrt-version.py              # 只检查，打印结论（arch 取 build.conf）
    python scripts/check-openwrt-version.py --arch r2s   # 校验 r2s 目标的产物就绪（rockchip/armv8）
    python scripts/check-openwrt-version.py --apply      # 同 series 有新补丁版时自动写回 build.conf
    python scripts/check-openwrt-version.py --json       # 机器可读输出（供上层脚本消费）

判定口径：
    - 双源交叉验证：GitHub openwrt/openwrt releases 与 downloads.openwrt.org/releases/ 目录
      都指向同一最新版本才采信，避免单一源滞后或 CDN 缓存导致误判。
    - 产物就绪校验：确认该版本的 x86_64 ImageBuilder、sha256sums、Packages.gz 都可访问，
      避免「tag 发布了但产物没上传完」就急着改版本导致 CI 构建失败。
    - 同 series（major.minor 相同，如 25.12.6 -> 25.12.7）：补丁升级，安全，--apply 自动写回。
    - 跨 series（25.12.x -> 26.01.x）：涉及内核/kmod/包源结构变化，只报告不自动改。

退出码：
    0 = 已是最新，或 --apply 成功写回
    2 = 参数/环境错误
    3 = 发现同 series 新版本但未加 --apply（需更新）
    4 = 发现跨 series 新版本（需人工判断，不自动改）
    5 = 网络失败或双源不一致（无法可靠判定）
"""

import argparse
import io
import json
import os
import re
import subprocess
import sys
import urllib.request

GH_API = "https://api.github.com/repos/openwrt/openwrt/releases?per_page=10"
DL_ROOT = "https://downloads.openwrt.org/releases/"
PROXY = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
UA = "wakaka-openwrt-version-check"
VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _opener(with_proxy=True):
    if with_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler(PROXY))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url, timeout=30, with_proxy=True):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return _opener(with_proxy).open(req, timeout=timeout).read().decode("utf-8", "replace")


def _token():
    """从 PATH 的 git-credential-manager 取 token，仅用于抬高 GitHub API 限额。"""
    try:
        out = subprocess.run(
            ["git-credential-manager", "get"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=20,
        ).stdout
        for line in out.splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1]
    except Exception:
        pass
    return None


def github_latest():
    """GitHub releases 里最新的非 prerelease 版本号。"""
    tok = _token()
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(GH_API, headers=headers)
    data = json.loads(_opener().open(req, timeout=30).read().decode("utf-8"))
    for rel in data:
        if rel.get("prerelease") or rel.get("draft"):
            continue
        tag = rel.get("tag_name", "").lstrip("v")
        if VER_RE.match(tag):
            return tag
    return None


def downloads_latest():
    """官方下载站 releases/ 目录里版本号最大的稳定版。"""
    html = _get(DL_ROOT)
    found = set()
    for m in re.finditer(r'href="(\d+\.\d+\.\d+)/"', html):
        v = m.group(1)
        if VER_RE.match(v):
            found.add(v)
    if not found:
        return None
    return max(found, key=lambda s: tuple(int(x) for x in s.split(".")))


def read_arch_conf(path):
    """读取 config/<arch>.conf 里的 target 三元组与 IB 包名 tag。"""
    with io.open(path, encoding="utf-8") as fh:
        text = fh.read()
    vals = {}
    for key in ("CONF_ARCH", "TARGET", "SUBTARGET", "ARCH_PACKAGES", "IB_ARCH_TAG", "IB_HOST_TAG"):
        m = re.search(r'^%s="([^"]+)"' % key, text, re.M)
        vals[key] = m.group(1) if m else None
    missing = [k for k, v in vals.items() if not v]
    if missing:
        raise SystemExit("config %s missing: %s" % (path, ", ".join(missing)))
    return vals


def artifacts_ready(ver, arch_conf):
    """校验目标版本的产物都可达（HEAD 请求，只看 HTTP 200）。arch_conf 来自 config/<arch>.conf。"""
    # 25.12 起包源是 apk：索引按 feed 分目录，文件名是 Packages.manifest
    # （不是旧 opkg 的 Packages.gz，也不是 APKINDEX.tar.gz）。
    t = arch_conf["TARGET"]
    st = arch_conf["SUBTARGET"]
    apk_arch = arch_conf["ARCH_PACKAGES"]
    ib_name = "openwrt-imagebuilder-%s-%s.%s.tar.zst" % (
        ver, arch_conf["IB_ARCH_TAG"], arch_conf["IB_HOST_TAG"])
    target_base = f"https://downloads.openwrt.org/releases/{ver}/targets/{t}/{st}"
    checks = {
        "imagebuilder": f"{target_base}/{ib_name}",
        "sha256sums": f"{target_base}/sha256sums",
        "packages": f"https://downloads.openwrt.org/releases/{ver}/packages/{apk_arch}/base/Packages.manifest",
    }
    result = {}
    for name, url in checks.items():
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            r = _opener().open(req, timeout=30)
            result[name] = (r.status == 200)
        except Exception:
            result[name] = False
    return result


def read_build_conf(path):
    with io.open(path, encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r'^VERSION="([^"]+)"', text, re.M)
    if not m:
        raise SystemExit("cannot find VERSION in " + path)
    return m.group(1), text


def write_build_conf(path, text, new_ver):
    new_text, n = re.subn(r'^VERSION="[^"]+"', 'VERSION="%s"' % new_ver, text, count=1, flags=re.M)
    if n != 1:
        raise SystemExit("failed to rewrite VERSION in " + path)
    with io.open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)


def series(v):
    m = VER_RE.match(v)
    return (m.group(1), m.group(2)) if m else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="同 series 有新补丁版时自动写回 build.conf")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--arch", default=None,
                    help="构建目标（如 x86_64 / r2s），默认读 build.conf 的 ARCH；产物就绪按 config/<arch>.conf 校验")
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    help="imagebuilder 仓库根目录（默认脚本上级目录）")
    args = ap.parse_args()

    conf_path = os.path.join(args.repo, "config", "build.conf")
    current, conf_text = read_build_conf(conf_path)

    # 目标：--arch 优先，否则用 build.conf 的 ARCH
    with io.open(conf_path, encoding="utf-8") as fh:
        arch_current = re.search(r'^ARCH="([^"]+)"', fh.read(), re.M)
    arch = args.arch or (arch_current.group(1) if arch_current else None)
    if not arch:
        raise SystemExit("no arch: --arch not given and build.conf has no ARCH")
    arch_conf = read_arch_conf(os.path.join(args.repo, "config", arch + ".conf"))

    out = {"current": current, "arch": arch, "gh": None, "downloads": None, "latest": None,
           "artifacts": None, "verdict": None, "detail": ""}

    try:
        out["gh"] = github_latest()
    except Exception as e:
        out["detail"] = "GitHub API 查询失败: %s" % repr(e)[:120]
    try:
        out["downloads"] = downloads_latest()
    except Exception as e:
        out["detail"] = (out["detail"] + " | " if out["detail"] else "") + \
                        "下载站查询失败: %s" % repr(e)[:120]

    if not out["gh"] or not out["downloads"]:
        out["verdict"] = "error"
        _emit(out, args.json)
        return 5

    if out["gh"] != out["downloads"]:
        out["verdict"] = "mismatch"
        out["detail"] = "双源不一致: GitHub=%s 下载站=%s，无法可靠判定" % (out["gh"], out["downloads"])
        _emit(out, args.json)
        return 5

    latest = out["gh"]
    out["latest"] = latest
    out["artifacts"] = artifacts_ready(latest, arch_conf)

    if not all(out["artifacts"].values()):
        out["verdict"] = "not-ready"
        out["detail"] = "官方已发布 %s，但产物未全部就绪: %s" % (
            latest, ", ".join(k for k, v in out["artifacts"].items() if not v))
        _emit(out, args.json)
        return 5

    if latest == current:
        out["verdict"] = "up-to-date"
        out["detail"] = "当前 %s 已是官方最新稳定版，产物就绪" % current
        _emit(out, args.json)
        return 0

    if series(latest) == series(current):
        out["verdict"] = "patch-available"
        if args.apply:
            write_build_conf(conf_path, conf_text, latest)
            out["verdict"] = "applied"
            out["detail"] = "同 series 补丁升级 %s -> %s，已写入 %s（push 将自动触发 CI 构建）" % (
                current, latest, conf_path)
        else:
            out["detail"] = "同 series 补丁升级可用 %s -> %s（加 --apply 自动写回）" % (current, latest)
        _emit(out, args.json)
        return 0 if args.apply else 3

    out["verdict"] = "series-jump"
    out["detail"] = "跨 series 升级 %s -> %s，涉及内核/kmod/包源结构变化，需人工判断后手动改 build.conf" % (
        current, latest)
    _emit(out, args.json)
    return 4


def _emit(out, as_json):
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("current   : %s  (arch=%s)" % (out["current"], out.get("arch", "?")))
        print("latest    : %s" % out["latest"])
        print("github    : %s" % out["gh"])
        print("downloads : %s" % out["downloads"])
        if out["artifacts"]:
            print("artifacts : %s" % ", ".join("%s=%s" % (k, "OK" if v else "MISSING")
                                               for k, v in out["artifacts"].items()))
        print("verdict   : %s" % out["verdict"])
        print("detail    : %s" % out["detail"])


if __name__ == "__main__":
    sys.exit(main())
