#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
15% 小重叠硬指标测试（需求基线：15–20% 小重叠必须检出）
========================================================
ALGORITHM.md §8 遗留项："极小重叠（<15%）未系统测试——这正是项目 15%
硬指标的主战场"。本测试合成小重叠复用对（沿用 §6 的多倍频纹理生成法），
走**完整生产路径**（引擎 + 扩展自然掩膜 + whole 检测 + 双闸验证），断言
verified 检出。

构造：面板 A/B 取自同一纹理的两次裁剪，垂直错位 ov 像素——共享条带面积
恰为面板面积的 overlap_frac。变体：direct / mirror_h / scaled(0.85×,
有效重叠 ≈ 0.85²·名义值，作为超纲压力项)。

用法：python cc_hardtest.py  （产物在 selftest_out/hardtest/）
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "selftest_out" / "hardtest"
RESULTS: list[tuple[str, bool, str]] = []


def texture(h: int, w: int, seed: int = 42) -> np.ndarray:
    """多倍频模糊噪声，与 selftest 同法（§6）——关键：归一化到全量程
    [0,255]。零均值噪声直接裁剪会整幅贴着画布底色，底色规则吃掉 85%
    面板像素（实测教训：首轮 hardtest 全挂的根因）。"""
    rng = np.random.default_rng(seed)
    acc = np.zeros((h, w), np.float32)
    for scale in (3, 7, 15, 31):
        small = rng.random((max(4, h // scale), max(4, w // scale))).astype(np.float32)
        img = cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)
        img = cv2.GaussianBlur(img, (0, 0), scale / 4)
        acc += img * (scale ** 0.5)
    acc -= acc.min()
    acc /= max(acc.max(), 1e-6)
    dots = (rng.random((h, w)) > 0.9995).astype(np.float32)
    dots = cv2.GaussianBlur(dots, (0, 0), 2.5)
    acc = np.clip(acc * 0.75 + dots * 0.6, 0, 1)
    return (acc * 255).astype(np.uint8)


def make_case(name: str, overlap_frac: float, variant: str) -> Path:
    import zlib
    T = texture(760, 760, seed=zlib.crc32(name.encode()) % 10000)
    H = W = 300
    ov = int(round(H * overlap_frac))
    A = T[0:H, 0:W].copy()
    B = T[H - ov:2 * H - ov, 0:W].copy()
    if variant == "mirror_h":
        B = cv2.flip(B, 1)
    elif variant == "scaled":
        B = cv2.resize(B, (int(W * 0.85), int(H * 0.85)),
                       interpolation=cv2.INTER_CUBIC)
    hB, wB = B.shape[:2]
    gap, m = 44, 40
    canvas = np.zeros((H + 2 * m + 34, W + gap + wB + 2 * m), np.uint8)
    canvas[:] = 8
    canvas[m:m + H, m:m + W] = A
    canvas[m:m + hB, m + W + gap:m + W + gap + wB] = B
    cv2.putText(canvas, "Fig A", (m, canvas.shape[0] - 12),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, 220, 1, cv2.LINE_AA)
    cv2.putText(canvas, "Fig B", (m + W + gap, canvas.shape[0] - 12),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, 220, 1, cv2.LINE_AA)
    p = OUT / f"hard_{name}.png"
    ok, buf = cv2.imencode(".png", canvas)
    p.write_bytes(buf.tobytes())
    return p


def run_engine(img: Path, tag: str) -> dict:
    outdir = OUT / f"run_{tag}"
    r = subprocess.run(
        [sys.executable, str(HERE / "copycatch_engine.py"),
         "--input", str(img), "--outdir", str(outdir),
         "--device", "cpu", "--modes", "intra"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-500:])
    return json.loads((outdir / "results.json").read_text(encoding="utf-8"))


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    # (名称, 名义重叠, 变体, 是否硬指标要求)
    cases = [
        ("direct20", 0.20, "direct", True),
        ("direct15", 0.15, "direct", True),
        ("mirror15", 0.15, "mirror_h", True),
        ("scaled15", 0.15, "scaled", False),   # 压力项：有效重叠≈10.8%
    ]
    for name, frac, variant, required in cases:
        img = make_case(name, frac, variant)
        rep = run_engine(img, name)
        verified = [m for m in rep["matches"]
                    if m["kind"] == "intra" and m["verdict"]["level"] == "verified"]
        best = max(verified, key=lambda m: m["geometry"]["inliers"]) \
            if verified else None
        detail = (f"簇 {len(verified)}，最佳 内点{best['geometry']['inliers']} "
                  f"NCC {best['similarity']['ncc']} "
                  f"重叠(图幅) {best['regions']['overlap_frac_a']}"
                  if best else "无 verified 簇")
        ok = bool(best) and best["similarity"]["ncc"] is not None \
            and best["similarity"]["ncc"] >= 0.8
        tag = "硬指标" if required else "压力项(超纲)"
        RESULTS.append((name, ok, f"[{tag}] {detail}"))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {tag} {detail}")
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    hard_ok = sum(1 for n, ok, _ in RESULTS
                  if ok and n != "scaled15")
    print(f"\n15% 硬指标（direct20/direct15/mirror15）：{hard_ok}/3 "
          f"{'PASS' if hard_ok == 3 else 'FAIL'}；压力项 scaled15："
          f"{'PASS' if any(n == 'scaled15' and ok for n, ok, _ in RESULTS) else 'FAIL（记录，不阻塞）'}")
    sys.exit(0 if hard_ok == 3 else 1)


if __name__ == "__main__":
    main()
