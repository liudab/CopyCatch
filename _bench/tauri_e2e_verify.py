#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tauri(Windows) 壳端到端验收：跑真实检测 + 命令冒烟 + 与 acceptance 基线逐位比对。

用法：python _bench/tauri_e2e_verify.py [--modes intra,forensic] [--device auto] [--no-smoke]
产物：_bench/tauri_e2e.json（runDetection 返回）、.boot（页面就绪）、.smoke（命令冒烟）、tauri_e2e_app.log
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "perf_research" / "proto"))
try:
    import canon  # noqa: E402
except ImportError:
    sys.exit("本脚本依赖未公开的内部验收材料（perf_research/proto/canon.py），"
             "公开仓库中不可用；需要时请联系维护者索取。")

EXE = ROOT / "app-tauri" / "target" / "release" / "copycatch.exe"
OUT = ROOT / "_bench" / "tauri_e2e.json"
LOG = ROOT / "_bench" / "tauri_e2e_app.log"
IMG = ROOT / "_bench" / "subset" / "图片1__000_图片_._.png"
EXPECT_32MP = ("925740b37644ad1c", "7b20cab246124782")


def digests(results_json: pathlib.Path):
    m, f, a = canon.load_canonical(results_json)
    return canon.digest(m), canon.digest(f), canon.digest(a)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default="intra,forensic")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--input", default=str(IMG))
    ap.add_argument("--no-smoke", action="store_true")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--env", action="append", default=[], help="KEY=VAL 透传给应用")
    ap.add_argument("--expect", default="", help="matches,flags 期望摘要（缺省按 32MP 基线）")
    args = ap.parse_args()

    if not EXE.exists():
        print(f"FAIL: 找不到 {EXE}")
        return 1
    for f in (OUT, pathlib.Path(f"{OUT}.boot"), pathlib.Path(f"{OUT}.smoke"),
              pathlib.Path(f"{OUT}.tmp")):
        if f.exists():
            f.unlink()

    env = dict(os.environ)
    env.update({
        "COPYCATCH_E2E": "1",
        "COPYCATCH_E2E_INPUT": args.input,
        "COPYCATCH_E2E_OUT": str(OUT),
        "COPYCATCH_E2E_MODES": args.modes,
        "COPYCATCH_E2E_DEVICE": args.device,
        "CC_MEM_PROFILE": "high",
    })
    if not args.no_smoke:
        env["COPYCATCH_E2E_SMOKE"] = "1"
    for kv in args.env:
        k, _, v = kv.partition("=")
        env[k] = v

    t0 = time.time()
    with open(LOG, "w", encoding="utf-8") as logf:
        proc = subprocess.Popen([str(EXE)], env=env, cwd=str(ROOT / "app-tauri"),
                                stdout=logf, stderr=subprocess.STDOUT)
        try:
            while time.time() - t0 < args.timeout:
                if OUT.exists() and OUT.stat().st_size > 2:
                    # 冒烟文件稍后才写：等到它出现或再等 20s
                    smoke = pathlib.Path(f"{OUT}.smoke")
                    if args.no_smoke or smoke.exists():
                        break
                if proc.poll() is not None:
                    break
                time.sleep(2)
        finally:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True)
    print(f"[耗时] {time.time() - t0:.1f}s")

    ok = True
    if not OUT.exists():
        print("FAIL: 没有产出 tauri_e2e.json（应用未跑起来或注入失败）")
        print(LOG.read_text(encoding="utf-8", errors="replace")[-3000:])
        return 1

    det = json.loads(OUT.read_text(encoding="utf-8"))
    print("[检测返回]", json.dumps(det, ensure_ascii=False)[:300])
    if det.get("error") or not det.get("ok"):
        print("FAIL: runDetection 未成功")
        ok = False
    else:
        rp = pathlib.Path(det["resultsPath"])
        d = digests(rp)
        print(f"[摘要] matches={d[0]} flags={d[1]} assets={d[2]}")
        exp = tuple(args.expect.split(",")) if args.expect else (
            EXPECT_32MP if (args.modes == "intra,forensic"
                            and pathlib.Path(args.input) == IMG) else ())
        if exp:
            same = (d[0], d[1]) == exp
            print(f"[基线比对] {'PASS' if same else 'FAIL'}  期望 {exp}")
            ok &= same

    boot = pathlib.Path(f"{OUT}.boot")
    if boot.exists():
        b = json.loads(boot.read_text(encoding="utf-8"))
        print("[页面就绪]", json.dumps(b, ensure_ascii=False)[:300])
        if b.get("platform") != "win32":
            print("FAIL: 桥上报的 platform 不是 win32")
            ok = False
        if not b.get("drag"):
            print("FAIL: 顶栏缺 data-tauri-drag-region")
            ok = False
    else:
        print("FAIL: 没有 .boot")
        ok = False

    smoke = pathlib.Path(f"{OUT}.smoke")
    if not args.no_smoke:
        if smoke.exists():
            r = json.loads(smoke.read_text(encoding="utf-8"))
            for k, v in r.items():
                txt = json.dumps(v, ensure_ascii=False)
                print(f"  [冒烟] {k}: {txt[:120]}")
                if isinstance(v, str) and v.startswith("ERR: "):
                    print(f"  FAIL: {k} 报错")
                    ok = False
        else:
            print("FAIL: 没有 .smoke（命令冒烟未执行）")
            ok = False

    print("\n==== TAURI E2E", "PASS" if ok else "FAIL", "====")
    if not ok:
        print("应用日志尾部：")
        print(LOG.read_text(encoding="utf-8", errors="replace")[-2500:])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
