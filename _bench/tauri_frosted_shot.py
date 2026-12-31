#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动 Tauri 壳（不注入 E2E），等磨砂层就绪后截**整屏**，人工核对成品观感。

用法：python _bench/tauri_frosted_shot.py [--wait 6] [--out _bench/tauri_frosted_screen.png]
注意：会真实弹出应用窗口（用户桌面可见）。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import time

from PIL import ImageGrab

ROOT = pathlib.Path(r"D:\CodeWork\copycatch")
EXE = ROOT / "app-tauri" / "target" / "release" / "copycatch.exe"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=float, default=6.0, help="启动后等几秒再截（等首帧截屏+淡入）")
    ap.add_argument("--out", default=str(ROOT / "_bench" / "tauri_frosted_screen.png"))
    ap.add_argument("--debug-dir", default="", help="可选：COPYCATCH_BACKDROP_DEBUG 目录")
    args = ap.parse_args()

    if not EXE.exists():
        print(f"FAIL: 找不到 {EXE}")
        return 1
    env = dict(os.environ)
    if args.debug_dir:
        env["COPYCATCH_BACKDROP_DEBUG"] = args.debug_dir
    log = ROOT / "_bench" / "tauri_frosted_app.log"
    t0 = time.time()
    with open(log, "w", encoding="utf-8") as lf:
        proc = subprocess.Popen([str(EXE)], env=env, cwd=str(ROOT / "app-tauri"),
                                stdout=lf, stderr=subprocess.STDOUT)
        try:
            time.sleep(args.wait)
            img = ImageGrab.grab()
            out = pathlib.Path(args.out)
            img.save(out)
            print(f"[截屏] {out}  {img.size}  等待 {time.time() - t0:.1f}s")
        finally:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    print("[应用日志]")
    print(log.read_text(encoding="utf-8", errors="replace")[-1200:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
