#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断：自研编码器 vs 参照编码器的差异到底落在哪些块（并列 / 边界 / 其它）。"""
import sys
from pathlib import Path

import cv2
import numpy as np
import pywt

ROOT = Path(r"D:\CodeWork\copycatch")
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")
import cc_forensic_wm as wm  # noqa: E402
from imwatermark import WatermarkDecoder, WatermarkEncoder  # noqa: E402
from imwatermark.maxDct import EmbedMaxDct  # noqa: E402

BITS = wm.SDXL_BITS


def texture(h, w, seed):
    r = np.random.default_rng(seed)
    acc = np.zeros((h, w), np.float32)
    for s in (4, 12, 48):
        n = r.random((max(2, h // s), max(2, w // s))).astype(np.float32)
        acc += cv2.resize(n, (w, h), interpolation=cv2.INTER_CUBIC) * s ** 0.5
    acc = (acc - acc.min()) / max(np.ptp(acc), 1e-6)
    col = r.random((h // 64 + 1, w // 64 + 1, 3)).astype(np.float32)
    col = cv2.resize(col, (w, h), interpolation=cv2.INTER_CUBIC)
    return np.clip((acc[..., None] * 0.7 + col * 0.3) * 255, 0, 255).astype(np.uint8)


def photo_like(h, w, seed):
    r = np.random.default_rng(seed)
    n = r.integers(0, 256, (h, w, 3)).astype(np.uint8)
    return cv2.GaussianBlur(n, (0, 0), 1.0)


def ref_encode(im):
    e = WatermarkEncoder()
    e.set_watermark("bits", BITS)
    return e.encode(im, "dwtDct")


def ref_decode(im):
    return [int(x) for x in WatermarkDecoder("bits", 48).decode(im, "dwtDct")]


# 0. 变换本身 vs pywt（符号约定 + 精度）
rng = np.random.default_rng(1)
img = cv2.GaussianBlur((rng.random((300, 320, 3)) * 255).astype(np.uint8), (0, 0), 1.5)
yuv = cv2.cvtColor(img, cv2.COLOR_BGR2YUV)
U = yuv[:300, :320, 1]
ca, (chp, cvp, cdp) = pywt.dwt2(U.astype(np.float64), 'haar')
a, b, c, d = wm._dwt2(U)
print("fwd maxdiff cA %.2e cH %.2e cV %.2e cD %.2e" % (np.abs(a - ca).max(), np.abs(b - chp).max(),
                                                       np.abs(c - cvp).max(), np.abs(d - cdp).max()))
recp = pywt.idwt2((ca, (chp, cvp, cdp)), 'haar')
print("inv vs pywt %.2e, vs orig %.2e" % (np.abs(wm._idwt2(a, b, c, d) - recp).max(), np.abs(wm._idwt2(a, b, c, d) - U).max()))
recq = pywt.idwt2((ca, (cvp, chp, cdp)), 'haar')
print("inv quirk vs pywt %.2e" % np.abs(wm._idwt2(a, c, b, d) - recq).max())

r2 = np.random.default_rng(0)
imgs = [texture(int(r2.integers(260, 1500)) // 2 * 2, int(r2.integers(260, 1500)) // 2 * 2, 100 + i) for i in range(12)]
imgs += [photo_like(int(r2.integers(300, 1200)) // 2 * 2, int(r2.integers(300, 1200)) // 2 * 2, 200 + i) for i in range(6)]

tot_tie = tot_blk = nontie = boundary = 0
n_px = n_refok = n_mineok = 0
for im in imgs:
    mine = wm.encode_sdxl(im)
    ref = ref_encode(im)
    n_px += int(np.array_equal(mine, ref))
    n_refok += int(ref_decode(mine) == BITS)
    n_mineok += int(wm.decode_plain(mine, BITS)["ber"] == 0)
    y = cv2.cvtColor(im, cv2.COLOR_BGR2YUV)
    H, W = y.shape[0] // 4 * 4, y.shape[1] // 4 * 4
    ca, (h1, v1, d1) = pywt.dwt2(y[:H, :W, 1].astype(np.float64), 'haar')
    car = ca.copy()
    EmbedMaxDct(BITS, wmLen=48).encode_frame(car, 36)
    ll, ch, cv_, cd = wm._dwt2(y[:H, :W, 1])
    I, J = ll.shape[0] // 4, ll.shape[1] // 4
    pos, val, blk = wm._max_coef(ll)
    bit = np.array(BITS, np.float32)[(np.arange(I)[:, None] * J + np.arange(J)[None, :]) % 48]
    new = np.where(val >= 0, (np.floor(val / 36) + 0.25 + 0.5 * bit) * 36,
                   -(np.floor(np.abs(val) / 36) + 0.25 + 0.5 * bit) * 36).astype(np.float32)
    blk[np.arange(I)[:, None], np.arange(J)[None, :], pos] = new
    llf = ll.copy()
    llf[:I * 4, :J * 4] = blk.reshape(I, J, 4, 4).transpose(0, 2, 1, 3).reshape(I * 4, J * 4)
    dd = np.abs(llf[:I * 4, :J * 4] - car[:I * 4, :J * 4]).reshape(I, 4, J, 4).transpose(0, 2, 1, 3).reshape(I, J, 16).sum(axis=2)
    bad = set(zip(*[x.tolist() for x in np.nonzero(dd > 1e-3)]))
    orig_blk = wm._max_coef(ll)[2]
    srt = np.sort(np.abs(orig_blk[..., 1:]), axis=-1)
    tie = np.abs(srt[..., -1] - srt[..., -2]) < 1e-2
    ties = set(zip(*[x.tolist() for x in np.nonzero(tie)]))
    tot_tie += len(ties)
    tot_blk += I * J
    rest = bad - ties
    # 非并列的差异：是否落在量化格点边界（|val| 恰为 36 的整数倍）
    ovals = np.abs(val)
    bnd = {(bi, bj) for (bi, bj) in rest if abs((ovals[bi, bj] / 36) - round(ovals[bi, bj] / 36)) < 1e-3}
    boundary += len(bnd)
    nontie += len(rest - bnd)
    for (bi, bj) in list(rest - bnd)[:5]:
        print("  unexplained block", (bi, bj), "val", ovals[bi, bj], "blk", np.round(wm._max_coef(ll)[2][bi, bj], 3))

print("pixel-equal %d/18" % n_px)
print("ref_decode(mine)==BITS %d/18 ; mine-decode(mine) BER0 %d/18" % (n_refok, n_mineok))
print("tie blocks %d / %d ; disagree non-tie boundary %d ; unexplained %d" % (tot_tie, tot_blk, boundary, nontie))
