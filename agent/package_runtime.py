#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把引擎打成可发布的 runtime 压缩包（+ sha256），供 skill 的 ``setup.py`` 自动获取/安装。

skill 分发出去以后，目标机器上可能没有 CopyCatch。这个脚本产出**最小可用产物**：
只含引擎（onefile，自带 numpy/cv2/PIL/PyMuPDF/c2pa/faiss，不含 torch/onnxruntime），
桥与 MCP server 由 skill 自带，所以不需要把整个安装包搬过去。

    python agent/package_runtime.py                      # 用 dist/copycatch_engine.exe
    python agent/package_runtime.py --engine <路径> --outdir <目录> --version 1.0.0

产物::

    dist_runtime/copycatch-engine-<版本>-<平台>.zip
    dist_runtime/copycatch-engine-<版本>-<平台>.zip.sha256.txt

发布到任意 HTTP(S) 地址后，目标机器上::

    python scripts/setup.py --from https://<你的地址>/copycatch-engine-<版本>-<平台>.zip

setup 会下载、校验 sha256（同名 ``.sha256.txt``）、解压到 ``~/.copycatch/runtime/``、
写 ``~/.copycatch/agent.json``，再注册 MCP 并自检。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "dist_runtime")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _platform_tag():
    sysname = platform.system().lower()
    mach = platform.machine().lower()
    if sysname.startswith("win"):
        return "win64" if mach in ("amd64", "x86_64") else f"win-{mach}"
    if sysname == "darwin":
        return "macos-arm64" if mach in ("arm64", "aarch64") else "macos-x64"
    return f"linux-{mach}"


def _default_version():
    p = os.path.join(ROOT, "app", "package.json")
    try:
        with open(p, encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "0.0.0")
    except Exception:  # noqa: BLE001
        return "0.0.0"


def main(argv=None):
    ap = argparse.ArgumentParser(description="打包 CopyCatch 引擎 runtime（zip + sha256）")
    ap.add_argument("--engine", help="引擎文件（默认 dist/copycatch_engine.exe，缺失时回退 copycatch_engine.py）")
    ap.add_argument("--outdir", default=DEFAULT_OUT, help="输出目录（默认 dist_runtime/）")
    ap.add_argument("--version", default=None, help="版本号（默认读 app/package.json）")
    args = ap.parse_args(argv)

    engine = args.engine
    if not engine:
        for cand in (os.path.join(ROOT, "dist", "copycatch_engine.exe"),
                     os.path.join(ROOT, "copycatch_engine.py")):
            if os.path.isfile(cand):
                engine = cand
                break
    if not engine or not os.path.isfile(engine):
        print("找不到引擎：先重建包（python -m PyInstaller copycatch_engine.spec --noconfirm）"
              "或用 --engine 指定。", file=sys.stderr)
        return 1

    version = args.version or _default_version()
    tag = _platform_tag()
    stem = f"copycatch-engine-{version}-{tag}"
    os.makedirs(args.outdir, exist_ok=True)
    zip_path = os.path.join(args.outdir, stem + ".zip")

    readme = (
        "CopyCatch agent runtime\n"
        f"version: {version}\n"
        f"platform: {tag}\n\n"
        "内容：CopyCatch 检测引擎（onefile，自带 numpy/cv2/PIL/PyMuPDF/c2pa/faiss；"
        "不含 torch 与 onnxruntime）。\n"
        "用途：给 copycatch-academic-integrity skill 的 setup.py 自动安装。\n"
        "安装：python scripts/setup.py --from <本文件路径或 URL>\n"
        "桥与 MCP server 由 skill 自带，只需 Python >= 3.8（标准库）。\n"
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.write(engine, arcname=os.path.join(stem, os.path.basename(engine)))
        z.writestr(os.path.join(stem, "README.txt"), readme)

    digest = _sha256(zip_path)
    side = zip_path + ".sha256.txt"
    with open(side, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{digest}  {os.path.basename(zip_path)}\n")

    size = os.path.getsize(zip_path)
    print(f"产物：{zip_path}")
    print(f"大小：{size / 1e6:.1f} MB")
    print(f"sha256：{digest}")
    print(f"校验文件：{side}")
    print("发布后目标机器执行：")
    print(f"  python scripts/setup.py --from <URL>/{os.path.basename(zip_path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
