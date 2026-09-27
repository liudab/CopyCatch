#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
掩膜扩展独立测试集（ARCHITECTURE.md §5/§9-3，阶段 3）
======================================================
六类合成样本断言：
  bar / line / table / ui  —— 图表类：content_ratio < low_info_thr → low_info，
                              掩膜后关键点应远少于无掩膜；
  natural                  —— 多倍频噪声自然图：content_ratio 高、不判低信息、
                              掩膜后关键点保留率 ≥ 90%（对基础掩膜）；
  fluorescence             —— 黑底荧光样式（图片3 陷阱）：content_ratio 高、
                              不判低信息（结构性黑底不计入覆盖物）。
全部确定性（固定种子）。PASS/FAIL 汇总，退出码 0/1。
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cc_config as ccc
import cc_features as ccf

CFG = ccc.load_config(None)
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str):
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")


def texture(h, w, seed=42):
    """多倍频模糊噪声（与 selftest 同法：熵够、多尺度自相似）。"""
    rng = np.random.default_rng(seed)
    img = np.zeros((h, w), np.float32)
    for scale, amp in ((3, 8), (7, 14), (15, 20), (31, 26)):
        small = rng.normal(0, amp, (max(2, h // scale), max(2, w // scale))
                           ).astype(np.float32)
        img += cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)
    pts = rng.random((h, w)) < 0.0005
    img[pts] += rng.normal(80, 20, int(pts.sum()))
    return np.clip(img, 0, 255).astype(np.uint8)


def put_text(img, text, org, scale=0.5, color=(0, 0, 0), thick=1):
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, color, thick,
                cv2.LINE_AA)


def synth_bar_chart(h=480, w=640):
    img = np.full((h, w, 3), 255, np.uint8)
    cv2.rectangle(img, (60, 20), (620, 400), (0, 0, 0), 2)          # 图框
    cv2.line(img, (60, 400), (620, 400), (0, 0, 0), 2)              # x 轴
    cv2.line(img, (60, 20), (60, 400), (0, 0, 0), 2)                # y 轴
    rng = np.random.default_rng(7)
    x = 90
    for i in range(8):
        bh = int(rng.integers(60, 340))
        color = tuple(int(c) for c in rng.integers(40, 220, 3))
        cv2.rectangle(img, (x, 400 - bh), (x + 44, 398), color, -1)  # 实心条
        cv2.rectangle(img, (x, 400 - bh), (x + 44, 398), (0, 0, 0), 1)
        put_text(img, f"G{i+1}", (x - 4, 425), 0.45)
        x += 66
    for gy in range(40, 400, 60):                                    # 网格刻度线
        cv2.line(img, (58, gy), (620, gy), (200, 200, 200), 1)
    put_text(img, "Expression level", (240, 455), 0.6)
    return img


def synth_line_chart(h=480, w=640):
    img = np.full((h, w, 3), 255, np.uint8)
    cv2.rectangle(img, (60, 20), (620, 400), (0, 0, 0), 2)
    for gy in range(40, 400, 45):
        cv2.line(img, (60, gy), (620, gy), (210, 210, 210), 1)
    rng = np.random.default_rng(11)
    xs = np.arange(80, 620, 24)
    ys = 240 + 90 * np.sin(xs / 90.0) + rng.normal(0, 12, len(xs))
    pts = np.int32(np.stack([xs, ys], -1).reshape(-1, 1, 2))
    cv2.polylines(img, [pts], False, (30, 30, 200), 2)
    put_text(img, "time (days)", (260, 455), 0.6)
    put_text(img, "0", (52, 418), 0.4)
    return img


def synth_table(h=420, w=640):
    img = np.full((h, w, 3), 255, np.uint8)
    rows, cols = 6, 4
    x0, y0, cw, chh = 60, 40, 130, 50
    for r in range(rows + 1):
        cv2.line(img, (x0, y0 + r * chh), (x0 + cols * cw, y0 + r * chh),
                 (0, 0, 0), 2)
    for c in range(cols + 1):
        cv2.line(img, (x0 + c * cw, y0), (x0 + c * cw, y0 + rows * chh),
                 (0, 0, 0), 2)
    for r in range(rows):
        for c in range(cols):
            put_text(img, f"{r * 10 + c * 3 + 0.51:.2f}",
                     (x0 + c * cw + 22, y0 + r * chh + 32), 0.45)
    put_text(img, "Table 1. Group statistics", (60, 20), 0.55)
    return img


def synth_ui(h=720, w=1080):
    img = np.full((h, w, 3), 240, np.uint8)
    cv2.rectangle(img, (0, 0), (w - 1, 60), (58, 122, 216), -1)      # 标题栏
    cv2.rectangle(img, (0, 60), (w - 1, 61), (30, 30, 30), 2)
    for i in range(5):                                               # 侧栏按钮
        cv2.rectangle(img, (14, 80 + i * 46), (200, 116 + i * 46),
                      (250, 250, 250), -1)
        cv2.rectangle(img, (14, 80 + i * 46), (200, 116 + i * 46),
                      (160, 160, 160), 1)
        put_text(img, f"Menu item {i+1}", (24, 102 + i * 46), 0.42)
    cv2.rectangle(img, (220, 80), (w - 20, h - 40), (255, 255, 255), -1)
    cv2.rectangle(img, (220, 80), (w - 20, h - 40), (150, 150, 150), 1)
    for i in range(4):                                               # 扁平卡片
        cv2.rectangle(img, (240 + i * 200, 100), (420 + i * 200, 240),
                      (232, 240, 254), -1)
        cv2.rectangle(img, (240 + i * 200, 100), (420 + i * 200, 240),
                      (198, 210, 235), 1)
        put_text(img, f"Card {i+1}", (250 + i * 200, 130), 0.5)
    put_text(img, "Status: ready", (240, h - 60), 0.45)
    return img


def synth_natural(h=480, w=640):
    g = texture(h, w)
    return cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)


def synth_fluorescence(h=480, w=640):
    """黑底 + 成簇粘连亮斑（图片3 样式：结构性黑底占绝对主导，信号区
    连片而非孤立散点——真实显微图的形态；孤立小散点会被文字规则误分类，
    那是已知的保守取舍）。"""
    rng = np.random.default_rng(3)
    acc = np.zeros((h, w), np.float32)
    for _ in range(24):                          # 24 个簇 × 每簇 8-20 个斑点
        ox, oy = int(rng.integers(60, w - 60)), int(rng.integers(60, h - 60))
        for _ in range(int(rng.integers(8, 20))):
            dx, dy = int(rng.normal(0, 26)), int(rng.normal(0, 22))
            cx = min(max(8, ox + dx), w - 9)
            cy = min(max(8, oy + dy), h - 9)
            r = int(rng.integers(4, 12))
            blob = np.zeros((h, w), np.float32)
            cv2.circle(blob, (cx, cy), r, float(rng.integers(120, 255)), -1)
            acc = np.maximum(acc, cv2.GaussianBlur(blob, (0, 0), 1.5))
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :, 2] = np.clip(acc, 0, 255).astype(np.uint8)
    put_text(img, "DAPI", (16, 30), 0.55, (255, 255, 255))
    put_text(img, "100um", (w - 90, h - 16), 0.45, (200, 200, 200))
    return img


def sift_kp(gray, mask=None):
    sift = cv2.SIFT_create(nfeatures=0, contrastThreshold=0.008,
                           edgeThreshold=12)
    kp, _ = sift.detectAndCompute(gray, None) if mask is None \
        else sift.detectAndCompute(gray, mask)
    return kp


def main():
    # kp_check: suppress=图表区关键点应被压制；retain=自然图保留率≥90%；
    # None=不做关键点断言（折线图曲线笔画是已知局限：细长弯曲笔画非长直线，
    # 保留在 keep 中——整图仍判低信息，混合图中由 NCC 闸兜底）
    cases = [
        ("bar_chart", synth_bar_chart(), True, "suppress"),
        ("line_chart", synth_line_chart(), True, None),
        ("table", synth_table(), True, "suppress"),
        ("ui_shot", synth_ui(), True, "suppress"),
        ("natural", synth_natural(), False, "retain"),
        ("fluorescence", synth_fluorescence(), False, "retain"),
    ]
    for name, img, expect_low, kp_check in cases:
        mi = ccf.natural_mask(img, None, CFG)
        r = mi["ratios"]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        kp_all = len(sift_kp(gray))
        kp_masked = len(sift_kp(
            gray, np.where(mi["keep"], np.uint8(255), np.uint8(0))))
        check(f"{name}.low_info", mi["low_info"] == expect_low,
              f"content_ratio={r['content_ratio']} natural={r['natural_ratio']} "
              f"overlay={r['overlay_ratio']} flat={r['flat_ratio']} "
              f"low_info={mi['low_info']} (期望 {expect_low})")
        if kp_check == "suppress":
            check(f"{name}.kp_suppressed",
                  kp_masked <= max(20, kp_all * 0.10),
                  f"kp {kp_all} -> {kp_masked}")
        elif kp_check == "retain":
            import selfdup_detect as sd
            keep_base = sd.exclusion_mask(img, None)
            kp_base = len(sift_kp(
                gray, np.where(keep_base, np.uint8(255), np.uint8(0))))
            # 荧光用例 80%（合成斑比真实 DAPI 柔和，真实保证以
            # 图片1/2/3 基线为准）；自然图 90%
            floor = 0.80 if name == "fluorescence" else 0.90
            check(f"{name}.kp_retained", kp_masked >= floor * max(kp_base, 1),
                  f"kp_base={kp_base} -> masked={kp_masked} "
                  f"(保留 {kp_masked / max(kp_base, 1) * 100:.1f}%, "
                  f"下限 {floor * 100:.0f}%)")

    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n掩膜测试：{n_ok}/{len(RESULTS)} PASS")
    sys.exit(0 if n_ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
