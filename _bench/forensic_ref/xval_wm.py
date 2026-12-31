#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交叉验证：cc_forensic_wm（自研移植 + 贴近度加权改进）vs invisible-watermark。
用法：python xval_wm.py"""
import glob
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import pywt

ROOT = Path(r"D:\CodeWork\copycatch")
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")
import cc_forensic_wm as wm  # noqa: E402
from imwatermark import WatermarkDecoder, WatermarkEncoder  # noqa: E402

rng = np.random.default_rng(0)
BITS = wm.SDXL_BITS
fails = 0


def check(name, ok, detail=""):
    global fails
    fails += 0 if ok else 1
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))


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


def ref_encode(img):
    e = WatermarkEncoder()
    e.set_watermark("bits", BITS)
    return e.encode(img, "dwtDct")


def ref_decode(img):
    return [int(b) for b in WatermarkDecoder("bits", 48).decode(img, "dwtDct")]


def jpeg(img, q, ss):
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q,
                                         cv2.IMWRITE_JPEG_SAMPLING_FACTOR, ss])
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


imgs = [texture(int(rng.integers(260, 1500)) // 2 * 2, int(rng.integers(260, 1500)) // 2 * 2, 100 + i)
        for i in range(12)]
imgs += [photo_like(int(rng.integers(300, 1200)) // 2 * 2, int(rng.integers(300, 1200)) // 2 * 2, 200 + i)
         for i in range(6)]
encs = [ref_encode(im) for im in imgs]

# 1. 参照库语义：reference=True 与参照解码器逐位一致。只在照片类（无精确并列
#    最大值）的图上要求逐位相等——色度平滑的纹理图里块内常有多系数幅值完全
#    相等，pywt 的 float64 舍入会任意打破并列，与本模块的精确半整数不同；
#    这种并列块上参照库自己的读数本就是任意的。
n_same = sum(int(list(wm.decode_plain(e, BITS, reference=True)["bits"]) == ref_decode(e)) for e in encs[12:])
check("reference=True 与参照解码器逐位一致（照片类 6 图）", n_same == 6, f"{n_same}/6")
ref_ok = sum(int(ref_decode(e) == BITS) for e in encs)
mine_ok = sum(int(wm.decode_plain(e, BITS)["ber"] == 0) for e in encs)
ref_ber = [sum(int(a != b) for a, b in zip(ref_decode(e), BITS)) for e in encs]
mine_ber = [wm.decode_plain(e, BITS)["ber"] for e in encs]
print(f"  参照库自解全对 {ref_ok}/18（误码 {ref_ber}）；本模块（加权）全对 {mine_ok}/18（误码 {mine_ber}）")
check("本模块误码 ≤ 参照库（18 图）且全 ≤4", all(m <= r for m, r in zip(mine_ber, ref_ber)) and max(mine_ber) <= 4)

# 2. 自研编码 == 参照编码（系数级）。像素级逐位相等做不到、也没必要：块内最大
#    系数精确并列时取哪一个由参照库的 float64 舍入任意决定；写回 uint8 时
#    float64 的 127.99999999999999 截成 127 而本模块精确值 128。要守的是：
#    改动的系数只在并列块上不同，且两种解码器都把自研编码读成该载荷。
from imwatermark.maxDct import EmbedMaxDct  # noqa: E402

nontie = n_refok_photo = n_mineok = 0
for im in imgs:
    mine = wm.encode_sdxl(im)
    n_mineok += int(wm.decode_plain(mine, BITS)["ber"] <= 1)
    y = cv2.cvtColor(im, cv2.COLOR_BGR2YUV)
    H, W = y.shape[0] // 4 * 4, y.shape[1] // 4 * 4
    ca, _ = pywt.dwt2(y[:H, :W, 1].astype(np.float64), "haar")
    car = ca.copy()
    EmbedMaxDct(BITS, wmLen=48).encode_frame(car, 36)
    # 自研编码改过的 LL：复刻 encode_sdxl 的块内写入
    ll, _ch, _cv, _cd = wm._dwt2(y[:H, :W, 1])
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
    srt = np.sort(np.abs(wm._max_coef(ll)[2][..., 1:]), axis=-1)
    ties = set(zip(*[x.tolist() for x in np.nonzero(np.abs(srt[..., -1] - srt[..., -2]) < 1e-2)]))
    nontie += len(bad - ties)
n_refok_photo = sum(int(ref_decode(wm.encode_sdxl(im)) == BITS) for im in imgs[12:])
check("自研编码与参照编码的差异只在并列最大系数的块（18 图）", nontie == 0, f"非并列差异块 {nontie}")
check("参照解码器把自研编码读成载荷（照片类 6 图）", n_refok_photo == 6, f"{n_refok_photo}/6")
check("本模块解码自研编码误码 ≤1（18 图）", n_mineok == 18, f"{n_mineok}/18")

# 3. 有损压缩
S444, S420 = cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_420
for label, fn in (("JPEG q90 4:4:4", lambda e: jpeg(e, 90, S444)), ("JPEG q75 4:4:4", lambda e: jpeg(e, 75, S444)),
                  ("JPEG q50 4:4:4", lambda e: jpeg(e, 50, S444)), ("JPEG q95 4:2:0", lambda e: jpeg(e, 95, S420))):
    bers = [wm.decode_plain(fn(e), BITS)["ber"] for e in encs]
    print(f"  {label}: 误码均值 {np.mean(bers):.1f} 最大 {max(bers)}（≤6 判命中）")

# 4. 裁剪 + deep 搜索
big = ref_encode(texture(1600, 1600, 7))
cases = {
    "右下裁 (0,0,1066,1066)": big[0:1066, 0:1066],
    "8 倍数偏移 (64,64,1200,1200)": big[64:1264, 64:1264],
    "8 倍数偏移 (256,128,900,900)": big[128:1028, 256:1156],
    "偶数偏移 (100,66,1000,1000)": big[66:1066, 100:1100],
    "偶数偏移 (2,4,700,700)": big[4:704, 2:702],
    "奇数偏移 (101,67,1000,1000)": big[67:1067, 101:1101],
    "中心裁 (256,256,512,512)": big[256:768, 256:768],
}
for name, c in cases.items():
    t0 = time.perf_counter()
    plain = wm.decode_plain(c, BITS)["ber"]
    hit = wm.detect_watermarks(c, deep=True)
    print(f"  {name}: plain_ber={plain} deep={None if hit is None else (hit['ber'], hit['confidence'], hit['detail'].split('（')[-1])} "
          f"[{time.perf_counter() - t0:.2f}s]")

# 5. 缩放
for s, it in ((0.5, cv2.INTER_AREA), (2.0, cv2.INTER_NEAREST), (2.0, cv2.INTER_LINEAR), (3.0, cv2.INTER_NEAREST)):
    rs = cv2.resize(big, (int(1600 * s), int(1600 * s)), interpolation=it)
    hit = wm.detect_watermarks(rs, deep=True)
    print(f"  resize x{s} ({'NEAREST' if it == cv2.INTER_NEAREST else 'LINEAR' if it == cv2.INTER_LINEAR else 'AREA'}): "
          f"plain_ber={wm.decode_plain(rs, BITS)['ber']} deep={None if hit is None else (hit['ber'], hit['detail'].split('（')[-1])}")

# 6. 负样本
negs = [(f"tex{i}", im) for i, im in enumerate(imgs)]
for f in sorted(glob.glob(str(ROOT / "_bench" / "subset" / "*.png"))):
    im = cv2.imdecode(np.fromfile(f, np.uint8), cv2.IMREAD_COLOR)
    if im is not None:
        if im.shape[0] * im.shape[1] > 4_000_000:
            im = cv2.resize(im, (im.shape[1] // 4, im.shape[0] // 4), interpolation=cv2.INTER_AREA)
        negs.append((Path(f).name, im))
worst_plain, worst_deep, t0 = 0, 99, time.perf_counter()
tmax = 0.0
for name, im in negs:
    t1 = time.perf_counter()
    pb = wm.decode_plain(im, BITS)["ber"]
    hit = wm.detect_watermarks(im, deep=True)
    tmax = max(tmax, time.perf_counter() - t1)
    db = 99 if hit is None else hit["ber"]
    worst_plain, worst_deep = max(worst_plain, pb), min(worst_deep, db)
print(f"  负样本 {len(negs)} 张：plain 最小误码 {worst_plain}（≤6 判命中），deep 最小误码 {worst_deep}（≤4 判命中）；"
      f"deep 单图最大耗时 {tmax:.2f}s，总 {time.perf_counter() - t0:.1f}s")
check("负样本零误报（plain/deep）", worst_plain > 6 and worst_deep > 4)

# 7. 小图跳过
check("<256px 跳过", wm.detect_watermarks(imgs[0][:200, :200]) is None)

print("\nFAILS:", fails)
