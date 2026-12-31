# -*- coding: utf-8 -*-
"""整理 PPT 素材：把真实引擎输出绘制的图件与真实界面截图裁剪/降采样后归档到 assets/。
用法: python prep_assets.py
  源: %TEMP%/cc_ppt/figs/*.png（make_figs.py 产物）、%TEMP%/cc_ppt/shots/*.png（cdp_shots.mjs 产物）
  出: ../assets/
截图统一缩到 1600px 宽（投影与打印足够，控制体积）；个别截图只取需要的区域。
"""
import os
import cv2
import numpy as np

SRC = r"C:\Users\liuda\AppData\Local\Temp\cc_ppt"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets")
os.makedirs(OUT, exist_ok=True)


def rd(p):
    return cv2.imdecode(np.fromfile(p, np.uint8), cv2.IMREAD_UNCHANGED)


def wr(name, im, maxw=None):
    if maxw and im.shape[1] > maxw:
        s = maxw / im.shape[1]
        inter = cv2.INTER_AREA if im.dtype == np.uint8 else cv2.INTER_AREA
        im = cv2.resize(im, (int(round(im.shape[1] * s)), int(round(im.shape[0] * s))), interpolation=inter)
    p = os.path.join(OUT, name)
    ok, buf = cv2.imencode(".png", im, [cv2.IMWRITE_PNG_COMPRESSION, 6])
    buf.tofile(p)
    h = im.shape[0]
    print(f"{name:34s} {im.shape[1]:5d}x{h:<5d} {os.path.getsize(p)/1e6:5.2f}MB")


# ---------- 算法图件（真实引擎输出绘制） ----------
for f in ["fig_gate", "fig_channels", "fig_cross_region", "fig_forensic", "fig_degenerate", "fig_lib_trace", "fig_intra"]:
    wr(f + ".png", rd(os.path.join(SRC, "figs", f + ".png")))
wr("fig_grow.png", rd(os.path.join(SRC, "figs", "fig_grow.png")), maxw=2800)
for f in ["mask_row1", "mask_row2", "mask_row3", "robust_1", "robust_2", "robust_3", "robust_4", "robust_5"]:
    wr(f + ".png", rd(os.path.join(SRC, "figs", f + ".png")))

# ---------- 界面截图（Electron + CDP，实底窗口、独立 userData） ----------
full = ["ui_empty", "ui_batch_similar", "ui_batch_similar_tall", "ui_batch_intra", "ui_daylight_intra",
        "ui_detail_intra", "ui_detail_cross", "ui_library_detail", "ui_library_query_scaled",
        "ui_library_query_scaled_tall", "ui_library_query_bigcrop", "ui_library_query_mirror",
        "ui_library_search_empty"]
for f in full:
    im = rd(os.path.join(SRC, "shots", f + ".png"))
    wr(f + ".png", im[:, :, :3], maxw=1600)

# 只取需要的区域（原图 2960px 宽，逻辑 1480 CSS px @2x）
crops = {  # name: (y0, y1)
    "ui_forensic_cropped": (0, 2720),          # 取证标记：AI 嫌疑 + PS/拼接痕迹两节
    "ui_library_source_cropped": (0, 1150),    # 来源详情：PDF 抽出的 4 张图及页码定位
    "ui_progress_cropped": (0, 250),           # 进度条
    "ui_settings_cropped": (0, 760),           # 默认阈值与外观
}
for name, (y0, y1) in crops.items():
    src = {"ui_forensic_cropped": "ui_forensic_tall", "ui_library_source_cropped": "ui_library_source_detail",
           "ui_progress_cropped": "ui_progress_b", "ui_settings_cropped": "ui_settings"}[name]
    im = rd(os.path.join(SRC, "shots", src + ".png"))
    wr(name + ".png", im[y0:y1, :, :3], maxw=1600)
print("assets ->", os.path.normpath(OUT))
