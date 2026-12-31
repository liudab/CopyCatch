#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
隐形水印检测（取证层 · 完全离线，无第三方依赖）
================================================
主流文生图出图时常带"隐形水印"。本模块只做**已知固定载荷的检测**：把图像
解到水印所在域，与已知载荷逐位比对，按误码率给结论。不嵌入、不去除。

**SDXL 系（diffusers / Stability generative-models 默认水印）**
`invisible-watermark` 包的 dwtDct 方法（0.2.0 为纯 Python 实现；本模块逐位
复刻其编解码语义，不依赖 PyWavelets）：
  - 只动 U（Cb）色度平面：BGR→YUV（uint8），取一层 Haar 小波的低频子带 LL；
  - LL 按 4×4 分块（= 原图 8×8 像素），每块内除 (0,0) 外幅值最大的系数被
    量化到步长 36 的格点：落在格点的 1/4 处 = 0，3/4 处 = 1；
  - 块按行主序编号，第 num 块承载第 (num mod 48) 位；载荷为 diffusers /
    Stability 共用的固定 48 位 0b101100111110110010010000011110111011000110011110
    （huggingface/diffusers pipelines/stable_diffusion_xl/watermark.py）。
  解码 = 对每位做多数表决。48 位随机错 ≤4 位的概率 ≈7.6e-10，可作确定性
  结论；diffusers 对 <256px 的图不嵌水印，同尺寸下直接跳过。

**抗裁剪（代数搜索）**：裁剪后块网格相对原图平移、列数也变了，但第 (i,j)
块的真实位号 = (i·N + j + c) mod 48（N=原图 LL 列块数，c=(a·N+b) mod 48 为
裁剪起点折算的块偏移）。未知量只有 N mod 48 与 c；固定 N 时 c 只是循环
移位——"48 个 N × 48 个 c"退化为一次分箱统计 + 一次移位比较。
  - 裁剪起点 mod 8 像素共 64 种偏移：偶数像素的 16 种是 LL 网格平移；奇数像素
    要把 Haar 配对从奇数位开始（否则配对错位、系数混叠）——再加 4 种像素奇偶。
    缩放后缩回（2×/3× 整数倍放大）可试；任意比例缩放/旋转、JPEG 4:2:0 色度
    抽样会把水印抹掉（色度 DCT 量化步长 > 判决余量），这是能力边界；
  - watermark_deep=True 时：4 种像素奇偶 × 16 种亚块网格偏移 × 48 个 N × 48 个
    c × 放大 1×/2×/3×，约 4.4e5 个假设；单个假设随机错 ≤4 位的概率 ≈7.6e-10，
    合计 ≈3e-4，故搜索模式只接受误码 ≤4（原图网格模式放宽到 ≤6）。实测负样本
    最小误码 19，离阈值很远。
"""
from __future__ import annotations

import cv2
import numpy as np

# ---------------------------------------------------------------- 已知载荷登记表

SDXL_BITS = [int(b) for b in bin(0b101100111110110010010000011110111011000110011110)[2:]]
assert len(SDXL_BITS) == 48

# 名称 → (载荷位, 说明)。可用 models/wm_payloads.json 扩展：{"名称": "0101..."}
PAYLOADS: dict[str, tuple[list[int], str]] = {
    "sdxl": (SDXL_BITS, "Stable Diffusion XL 系（diffusers / Stability 默认隐形水印）"),
}

_SCALE = 36.0          # 量化步长（invisible-watermark EmbedMaxDct 默认 scales=[0,36,36]）
_BLOCK = 4             # LL 域块边长 → 原图 8×8 像素
_MIN_PX = 256 * 256    # diffusers：小于 256×256 的图不嵌水印
_WIN = 512             # 确认窗口（LL 像素 = 128×128 块）
_WIN1 = 256            # 初筛窗口（64×64 块，每位 ~85 票）：64 个偏移假设先在这里比，只有
                       # 最优假设误码 ≤ _THR_STAGE1 才用全窗口确认——负样本代价降 4 倍
_THR_STAGE1 = 6

# 判定阈值（误码位数）。plain=原图网格；deep=裁剪恢复搜索（假设更多，更严）。
_THR_PLAIN = 6
_THR_DEEP = 4
_THR_SKIP = 32         # 可用块数少于此时证据不足


def register_payload(name: str, bits: list[int] | str, desc: str = "") -> None:
    """登记新的固定载荷（位列表或 '0101…' 字符串），供 detect_watermarks 比对。"""
    if isinstance(bits, str):
        bits = [1 if ch == "1" else 0 for ch in bits.strip()]
    if len(bits) < 16 or not set(bits) <= {0, 1}:
        raise ValueError("载荷至少 16 位且只含 0/1")
    PAYLOADS[name] = ([int(b) for b in bits], desc or name)


# ---------------------------------------------------------------- Haar 变换（整数输入下精确）

def _ll_u8(bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """BGR(uint8) → YUV 的 U 平面（uint8）→ 裁到 4 的倍数 → (一层 Haar 低频
    LL float32, 裁剪后的 U)。与 pywt.dwt2(U, 'haar')[0] 在偶数尺寸上一致
    （LL = 四邻和/2）；这里用精确的一半，pywt 用 √½·√½ 带 float64 舍入。"""
    u8 = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV)[:, :, 1]
    r4, c4 = u8.shape[0] // 4 * 4, u8.shape[1] // 4 * 4
    x = u8[:r4, :c4].astype(np.float32)
    ll = x.reshape(r4 // 2, 2, c4 // 2, 2).sum(axis=(1, 3)) * 0.5
    return ll, u8[:r4, :c4]


def _dwt2(img: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """一层 Haar 正变换 → (cA, cH, cV, cD)；偶数尺寸、无填充。四个子带都是
    2×2 邻域组合的一半，uint8 输入下 float32 精确表示。命名与 pywt 一致：
    cH = 行方向高通后列方向低通（'da'），cV = 'ad'。"""
    a = img[0::2, 0::2].astype(np.float32)
    b = img[0::2, 1::2].astype(np.float32)
    c = img[1::2, 0::2].astype(np.float32)
    d = img[1::2, 1::2].astype(np.float32)
    return ((a + b + c + d) * 0.5, (a + b - c - d) * 0.5,
            (a + c - b - d) * 0.5, (a - b - c + d) * 0.5)


def _idwt2(cA, cH, cV, cD) -> np.ndarray:
    """一层 Haar 逆变换（与 pywt.idwt2 同约定：(cA,(cH,cV,cD))），_dwt2 的
    精确逆。"""
    ab, cd = cA + cH, cA - cH          # 偶/奇行上的 (a+b)、(c+d)
    amb, cmd = cV + cD, cV - cD        # (a-b)、(c-d)
    out = np.empty((cA.shape[0] * 2, cA.shape[1] * 2), np.float32)
    out[0::2, 0::2] = (ab + amb) * 0.5
    out[0::2, 1::2] = (ab - amb) * 0.5
    out[1::2, 0::2] = (cd + cmd) * 0.5
    out[1::2, 1::2] = (cd - cmd) * 0.5
    return out


# ---------------------------------------------------------------- 编码（测试夹具 / 交叉验证）

def encode_sdxl(bgr: np.ndarray, bits: list[int] | None = None) -> np.ndarray:
    """invisible-watermark `WatermarkEncoder.encode(bgr, 'dwtDct')` 的语义复刻
    （含其 idwt 时 cH/cV 互换的历史行为），只用于生成测试夹具。与参照库输出
    的差别只有两处、且都同样合法：块内最大系数精确并列时取哪一个（参照库靠
    float64 舍入任意打破并列），以及像素写回 uint8 时的舍入（参照库 float64
    的 127.99999999999999 截断成 127，本模块精确值 128）。参照解码器读本函数
    输出全对（_bench/forensic_ref/xval_wm.py）。"""
    bits = np.asarray(SDXL_BITS if bits is None else bits, np.float32)
    n = len(bits)
    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV)
    r4, c4 = bgr.shape[0] // 4 * 4, bgr.shape[1] // 4 * 4
    ll, ch, cv_, cd = _dwt2(yuv[:r4, :c4, 1])
    I, J = ll.shape[0] // _BLOCK, ll.shape[1] // _BLOCK
    if I == 0 or J == 0:
        return bgr.copy()
    pos, val, blk = _max_coef(ll)
    bit = bits[(np.arange(I)[:, None] * J + np.arange(J)[None, :]) % n]
    new = np.where(val >= 0,
                   (np.floor(val / _SCALE) + 0.25 + 0.5 * bit) * _SCALE,
                   -(np.floor(np.abs(val) / _SCALE) + 0.25 + 0.5 * bit) * _SCALE).astype(np.float32)
    blk[np.arange(I)[:, None], np.arange(J)[None, :], pos] = new
    ll[:I * 4, :J * 4] = blk.reshape(I, J, 4, 4).transpose(0, 2, 1, 3).reshape(I * 4, J * 4)
    # 参照实现：pywt.idwt2((ca1, (v1, h1, d1)))——cH/cV 互换后写回 uint8
    yuv[:r4, :c4, 1] = _idwt2(ll, cv_, ch, cd).astype(np.uint8)
    return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR)


# ---------------------------------------------------------------- 解码

def _max_coef(ll: np.ndarray):
    """LL → 4×4 块内除 (0,0) 外幅值最大的系数：返回 (位置 1..15, 值, 块视图)。"""
    I, J = ll.shape[0] // _BLOCK, ll.shape[1] // _BLOCK
    blk = (ll[:I * 4, :J * 4].reshape(I, 4, J, 4).transpose(0, 2, 1, 3)
           .reshape(I, J, 16).copy())
    pos = np.abs(blk[..., 1:]).argmax(-1) + 1
    val = np.take_along_axis(blk, pos[..., None], axis=-1)[..., 0]
    return pos, val, blk


def block_frac(ll: np.ndarray) -> np.ndarray:
    """LL → 每个 4×4 块"最大非直流系数"在量化格点内的相对位置 ∈ [0,1)。
    水印位 0 ≈ 0.25，位 1 ≈ 0.75。"""
    I, J = ll.shape[0] // _BLOCK, ll.shape[1] // _BLOCK
    if I == 0 or J == 0:
        return np.zeros((0, 0), np.float32)
    _pos, val, _blk = _max_coef(ll)
    return ((np.abs(val) % _SCALE) / _SCALE).astype(np.float32)


def block_score(ll: np.ndarray) -> np.ndarray:
    """块级判决统计量（本模块的改进，不是参照实现的语义）：对最大非直流系数
    的格点相对位置 r，取 s=±1（离 0.75 近为 +1）乘以贴近度平方 g²，
    g = 1 − min(|r−0.25|, |r−0.75|)/0.5。
    参照实现只对 s 做无权多数表决；但编码把最大系数向下量化最多 27，块内次大
    系数若与之接近，量化后"最大系数"就换人、解码读错位——色度平滑的图上参照
    库自己编的水印自己都解不准（实测误码 5–10/48）。贴近度加权把票集中到
    残差仍落在格点附近的可靠块上：18 图误码均值 0.1、最大 1；负样本最小误码
    19（n=34）不变，阈值见 _THR_*。"""
    frac = block_frac(ll)
    d025, d075 = np.abs(frac - 0.25), np.abs(frac - 0.75)
    g = 1.0 - np.minimum(d025, d075) / 0.5
    return (g * g * np.where(d075 < d025, 1.0, -1.0)).astype(np.float32)


def _bit_means(score: np.ndarray, n: int, num: np.ndarray) -> np.ndarray:
    """按位号 num（与 score 同形）分箱求均值 → n 个位的软值；无证据的位记 0。"""
    idx = (num % n).ravel()
    cnt = np.bincount(idx, minlength=n)
    tot = np.bincount(idx, weights=score.ravel().astype(np.float64), minlength=n)
    return np.where(cnt > 0, tot / np.maximum(cnt, 1), 0.0)


def decode_plain(bgr: np.ndarray, payload: list[int] | None = None,
                 reference: bool = False) -> dict:
    """原图网格直接解码（未裁剪假设）。返回 bits / ber / soft / blocks。
    reference=True 为参照库语义（每块硬投票 0/1，位均值×255>127），只用于交叉
    验证；默认用 block_score。"""
    p = np.asarray(SDXL_BITS if payload is None else payload, np.int64)
    n = len(p)
    ll, _u = _ll_u8(bgr)
    I, J = ll.shape[0] // _BLOCK, ll.shape[1] // _BLOCK
    if I * J < _THR_SKIP:
        return dict(bits=np.zeros(n, np.int64), ber=n, soft=np.zeros(n), blocks=I * J)
    num = np.arange(I)[:, None] * J + np.arange(J)[None, :]
    if reference:
        m = _bit_means((block_frac(ll) > 0.5).astype(np.float32), n, num)
        bits = (m * 255 > 127)
    else:
        m = _bit_means(block_score(ll), n, num)
        bits = (m > 0)
    bits = bits.astype(np.int64)
    return dict(bits=bits, ber=int(np.sum(bits != p)), soft=m, blocks=I * J)


def search_grid(score: np.ndarray, payload: list[int]) -> tuple[int, int, int]:
    """裁剪恢复搜索（单个块网格）：枚举原图列块数 N mod n 与块偏移 c，返回
    (最小误码, N, c)。固定 N 时改变 c 只是 n 个位软值的循环移位；全部 N 一次
    分箱（bincount 一次调用），48×48 个假设向量化比较。"""
    p = np.asarray(payload, np.int64)
    n = len(p)
    I, J = score.shape
    if I * J < _THR_SKIP:
        return n, 0, 0
    ii = np.arange(I, dtype=np.int64)[:, None, None]
    jj = np.arange(J, dtype=np.int64)[None, :, None]
    NN = np.arange(n, dtype=np.int64)[None, None, :]
    idx = ((ii * NN + jj) % n) + NN * n                      # (I, J, n)：N*n + 位号
    w = np.broadcast_to(score.astype(np.float64)[..., None], idx.shape)
    cnt = np.bincount(idx.ravel(), minlength=n * n)
    tot = np.bincount(idx.ravel(), weights=w.ravel(), minlength=n * n)
    m = np.divide(tot, cnt, out=np.zeros_like(tot), where=cnt > 0).reshape(n, n)   # m[N, k]
    ar = np.arange(n)
    soft = m[:, (ar[None, :] - ar[:, None]) % n]            # soft[N, c, k] = m[N, (k-c) mod n]
    err = ((soft > 0) != (p[None, None, :] > 0)).sum(axis=2)
    flat = int(err.argmin())
    return int(err.ravel()[flat]), flat // n, flat % n


def _hit(name: str, ber: int, n: int, conf: float, mode: str, blocks: int, how: str) -> dict:
    bits, desc = PAYLOADS[name]
    return dict(payload=name, name=name, desc=desc, ber=ber, nbits=n,
                confidence=conf, mode=mode, blocks=int(blocks),
                detail=f"{desc}：{n} 位载荷匹配，误码 {ber}/{n}{how}")


def detect_watermarks(bgr: np.ndarray, deep: bool = False,
                      window: int = _WIN) -> dict | None:
    """检测已知隐形水印载荷。返回 None（无命中）或 dict(payload, desc, ber,
    nbits, confidence, mode, blocks, detail)。
      plain：原图网格直接解码，误码 ≤6 判命中（0 位 0.99；≤4 位 0.95；5–6 位 0.6）；
      deep：plain 未命中时再做裁剪恢复搜索（见模块说明），误码 ≤4 判命中
      （0 位 0.95；≤2 位 0.9；3–4 位 0.6）。
    全程确定性、无 RNG。有损压缩若带色度抽样（JPEG 4:2:0、多数 WebP）水印
    即被破坏——那是能力边界，不是误判：负样本误码最小 19，离阈值 6 很远。"""
    h, w = bgr.shape[:2]
    if h * w < _MIN_PX or min(h, w) < _BLOCK * 2:
        return None
    for name, (bits, desc) in PAYLOADS.items():
        n = len(bits)
        r = decode_plain(bgr, bits)
        if r["ber"] <= _THR_PLAIN:
            conf = 0.99 if r["ber"] == 0 else 0.95 if r["ber"] <= 4 else 0.6
            return _hit(name, r["ber"], n, conf, "plain", r["blocks"], "（原图网格）")
        if not deep:
            continue
        best = None
        for scale in (1, 2, 3):
            img = (bgr if scale == 1 else
                   cv2.resize(bgr, (w // scale, h // scale), interpolation=cv2.INTER_AREA))
            if min(img.shape[:2]) < _BLOCK * 2:
                break
            # 像素奇偶 (py, px)：裁剪起点为奇数像素时，Haar 配对要从奇数位开始才不混叠；
            # 只有原尺寸下有这一维（整数倍放大后缩回已把奇偶抹掉）
            for py, px in (((0, 0), (0, 1), (1, 0), (1, 1)) if scale == 1 else ((0, 0),)):
                ll, _u = _ll_u8(img[py:, px:])
                ll = ll[:window, :window]
                w1 = min(_WIN1, ll.shape[0], ll.shape[1]) // _BLOCK
                for sy in range(_BLOCK):
                    for sx in range(_BLOCK):
                        score = block_score(ll[sy:, sx:])
                        e, N, c = search_grid(score[:w1, :w1], bits)
                        if best is None or e < best[0]:
                            best = (e, sx, sy, N, c, scale, px, py, score)
            if best is not None and best[0] <= _THR_DEEP:
                break
        if best is not None and best[0] <= _THR_STAGE1:
            # 用全窗口（128×128 块）确认最优假设
            e1, sx, sy, _N, _c, scale, px, py, score = best
            e, N, c = search_grid(score, bits)
            if e <= _THR_DEEP:
                conf = 0.95 if e == 0 else 0.9 if e <= 2 else 0.6
                how = (f"（裁剪恢复：原图块网格相对本图偏移 ({2 * sx + px},{2 * sy + py}) px mod 8，"
                       f"原列块数 N≡{N}，块偏移 c={c}"
                       + (f"，放大 {scale}× 缩回" if scale > 1 else "") + "）")
                return _hit(name, e, n, conf, "deep", int(score.size), how)
    return None

