#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 分层特征（ARCHITECTURE.md §2.2 FeatureSet，迁移阶段 2/3）
====================================================================
特征四层中本模块负责后三层的统一提取（内容哈希在资产记录层，已是
像素 SHA-256）：
  global —— dHash 粗筛（只产候选，永不做结论）
  local  —— 掩膜过滤的按通道 SIFT（入库/查询侧；图间比对前置门）
  embedding —— 可选语义嵌入，接口留空

两模式共享点：入库（copycatch_db.add_image_record）与查询
（_query_features）的局部特征走同一实现；图间比对（引擎 simil）的
前置门与掩膜统计也出自这里。

掩膜（阶段 3 扩展，ARCHITECTURE §5）：三类分开计量——
  中性  底色/透明/内部平坦区：不参与匹配（无关键点、NCC 不采样），
        但不计入低信息判定——黑底荧光图的黑色是真实图像的正常结构；
  覆盖物  文字（sd 三规则）+ 规则长直线 + 图表类块：不参与匹配且计入
        低信息判定（content_ratio 分母）；
  自然  其余区域。
低信息图：content_ratio = 自然/(自然+覆盖物) < low_info_thr，或内容区
绝对像素 < min_content_px → 局部层整层不提（规格：只保留全局特征）。
"""
from __future__ import annotations

import math
import sys
import threading
from collections import OrderedDict
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import selfdup_detect as sd  # noqa: E402  算法内核（掩膜/通道选择/IO 契约）
import cc_config as ccc      # noqa: E402


# ---------------------------------------------------------------- 掩膜

def _canvas_neutral(img_bgr: np.ndarray,
                    alpha: np.ndarray | None) -> np.ndarray:
    """结构性背景（中性）：画布底色 ±10（与 sd.exclusion_mask 同阈值，
    保持分类一致）∪ 透明区。用于把基础掩膜的排除拆成"中性"与"文字覆盖"。"""
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 \
        else img_bgr
    strip = np.concatenate([gray[:5].ravel(), gray[-5:].ravel(),
                            gray[:, :5].ravel(), gray[:, -5:].ravel()])
    bg = float(np.median(strip))
    neutral = np.abs(gray.astype(np.float32) - bg) <= 10.0
    if alpha is not None:
        neutral = neutral | (alpha <= 8)
    return neutral


def _upsample(mask_small: np.ndarray, h: int, w: int) -> np.ndarray:
    if mask_small.shape == (h, w):
        return mask_small
    return cv2.resize(mask_small.astype(np.uint8), (w, h),
                      interpolation=cv2.INTER_NEAREST).astype(bool)


def _block_stats(grid: np.ndarray, block: int) -> tuple[np.ndarray, ...]:
    """块网格统计：返回 (块均值数组们…)。grid 裁到 block 整数倍后 reshape。"""
    hb, wb = grid.shape[0] // block, grid.shape[1] // block
    return grid[:hb * block, :wb * block].reshape(hb, block, wb, block), hb, wb


def natural_mask(img_bgr: np.ndarray, alpha: np.ndarray | None = None,
                 cfg: dict | None = None) -> dict:
    """扩展自然图像掩膜（ARCHITECTURE §5，阶段 3）。
    返回 dict(keep, overlay, flat, low_info, ratios)。新类别检测全部在
    ≤2048 边的缩图上做块级/线级分析（向量化；32MP 实测 <2s），
    掩膜输出上采样回全分辨率。"""
    m = (cfg or ccc.DEFAULTS)["mask"]
    H, W = img_bgr.shape[:2]

    # ① 基础掩膜（底色/透明/文字——sd 现有实现，全分辨率向量化）
    keep_base = sd.exclusion_mask(img_bgr, alpha)
    overlay = ~keep_base & ~_canvas_neutral(img_bgr, alpha)   # 文字类覆盖

    # ② 缩图分析网格
    s = max(1, math.ceil(max(H, W) / 2048))
    if s > 1:
        small = cv2.resize(img_bgr, (W // s, H // s),
                           interpolation=cv2.INTER_AREA)
    else:
        small = img_bgr
    gs = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    hs, ws = gs.shape

    # ③ 内部平坦区（中性）：块内灰度 std < 阈值 → 2×2 块开运算（保护
    # ≤2 块（~2×flat_block px）的小平滑物体——荧光小亮斑等真实信号回归
    # 自然区，防误杀；实测教训①：高斯平滑的合成亮斑曾被整块判平坦，关键点
    # 保留率掉到 52%。实测教训②：平坦区膨胀 1 块吸收边界假框会误杀黑底
    # 旁的真实信号（图片1 18→14 簇、图片3 整图误判低信息）——膨胀只用于
    # 记账（thick 计算时扣除边界假框），绝不进 keep）
    B = int(m["flat_block"])
    blocks, hb, wb = _block_stats(gs.astype(np.float32), B)
    flat_small = np.zeros((hs, ws), bool)
    flat_pad_small = np.zeros((hs, ws), bool)   # 仅记账用（膨胀 1 块）
    if hb and wb:
        flat_blk = blocks.std(axis=(1, 3)) < m["flat_std_thr"]
        k2 = np.ones((2, 2), np.uint8)
        k3 = np.ones((3, 3), np.uint8)
        flat_blk = cv2.erode(flat_blk.astype(np.uint8), k2).astype(bool)
        fm = np.kron(flat_blk, np.ones((B, B), bool))
        flat_small[:fm.shape[0], :fm.shape[1]] = fm
        fp = np.kron(cv2.dilate(flat_blk.astype(np.uint8), k3).astype(bool),
                     np.ones((B, B), bool))
        flat_pad_small[:fp.shape[0], :fp.shape[1]] = fp

    # ④ 规则长直线（覆盖物）：Canny+Hough，长度 ≥ max(比例×最大边, 绝对值)
    edges = cv2.Canny(gs, 50, 150)
    min_len = max(int(m["line_min_frac"] * max(hs, ws)),
                  max(4, int(float(m["line_min_px"]) / s)))
    lines_small = np.zeros((hs, ws), bool)
    segs = cv2.HoughLinesP(edges, 1, np.pi / 180,
                           threshold=max(40, min_len // 3),
                           minLineLength=min_len, maxLineGap=8)
    if segs is not None:
        thick = max(2, int(float(m["line_band_px"]) / s))
        canvas = np.zeros((hs, ws), np.uint8)
        skew = float(m.get("line_max_skew", 0.2))
        for x1, y1, x2, y2 in np.asarray(segs).reshape(-1, 4):
            # 只取近水平/垂直段：斜向长线多为自然纹理边缘链（显微斑驳背景
            # 被 Canny+Hough(maxLineGap) 缝合），不是图件 chrome；发表图的
            # 轴线/表格线/面板框轴对齐。旋转图的斜线由基础掩膜细条规则兜底。
            dx, dy = abs(x2 - x1), abs(y2 - y1)
            if min(dx, dy) > skew * max(dx, dy):
                continue
            cv2.line(canvas, (int(x1), int(y1)), (int(x2), int(y2)),
                     255, thick)
        lines_small = canvas > 0
        lines_small = cv2.dilate(lines_small.astype(np.uint8),
                                 np.ones((3, 3), np.uint8)).astype(bool)

    # ⑤ 图表类块规则（已删除，2026-09-27）：实测校准显示其在合成图表上
    # 从不触发（柱条被平坦规则挡、边界块 |Laplacian| 超阈），却在荧光图上
    # 边缘误触发（axis 定向占比 0.56 vs 阈 0.55）并连带 64px 膨胀误吃信号
    # （图片1 曾因此 18→17 簇）。合成图表的掩膜由 平坦+长直线+文字 三条
    # 规则已完整覆盖（cc_masktest 实证）；曲线细笔画是已知保守局限。

    overlay_extra = _upsample(lines_small, H, W)
    flat_full = _upsample(flat_small, H, W)

    keep = keep_base & ~flat_full & ~overlay_extra
    overlay = overlay | overlay_extra
    # 低信息判定（双条件，实测分离度：图表/UI 强结构 0-3k px，
    # 自然/荧光 22k-4M px；图片3 稀疏点状荧光 content_ratio 低但强结构
    # 23k px——单看占比会误杀）：
    #   ① content_ratio = 厚实自然区/(厚实自然区+覆盖物)。厚实区=对
    #     (keep − 平坦区膨胀 1 块的记账带) 腐蚀 4px——细笔画、抗锯齿与
    #     块网格边界假框消失，成片信号区存活；只影响判定，不改 keep；
    #   ② 强结构像素（keep 内 |Laplacian|>strong_thr）≥ min_strong_px。
    gray_full = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 \
        else img_bgr
    accounting = keep & ~_upsample(flat_pad_small, H, W)
    thick = cv2.erode(accounting.astype(np.uint8),
                      np.ones((9, 9), np.uint8)).astype(bool)
    thick_px = int(thick.sum())
    overlay_px = int(overlay.sum())
    denom = thick_px + overlay_px
    content_ratio = 1.0 if denom == 0 else thick_px / denom
    # 内容区绝对下限按图幅自适应（T27）：min_content_px=10000 是整图的标定值，
    # 对小图/裁剪片段等比收紧会整层误杀（130×110 组织裁剪与 300×500 稀疏
    # 点状荧光裁剪的 denom 5-9k 都曾被判低信息——查询侧特征归零、"以图
    # 查重"失明，入库侧同样存不进特征）。≥0.25MP 图不变（0.04·面积 >
    # 10000），小图按 4% 面积、下限 1500px；图表/UI 仍由双条件分支拦
    # （实测 content_ratio≤0.13 且 strong≤5.4k，与绝对分支无关）。
    min_content = min(float(m["min_content_px"]),
                      max(1500.0, 0.04 * H * W))
    lap_full = np.abs(cv2.Laplacian(gray_full.astype(np.float32),
                                    cv2.CV_32F, ksize=3))
    strong_px = int(((lap_full > m["strong_thr"]) & keep).sum())
    low_info = ((content_ratio < m["low_info_thr"]
                 and strong_px < m["min_strong_px"])
                or denom < min_content)
    return dict(keep=keep, overlay=overlay, flat=flat_full, low_info=bool(low_info),
                ratios=dict(natural_ratio=round(int(keep.sum()) / (H * W), 4),
                            content_ratio=round(content_ratio, 4),
                            overlay_ratio=round(overlay_px / (H * W), 4),
                            flat_ratio=round(int(flat_full.sum()) / (H * W), 4),
                            strong_px=strong_px))


def dhash(img_bgr: np.ndarray) -> int:
    """全局粗筛哈希（自引擎移入；算法逐位保持一致——等价性基线依赖）。
    63 位防 SQLite INTEGER 溢出。"""
    g = cv2.cvtColor(cv2.resize(img_bgr, (9, 8)), cv2.COLOR_BGR2GRAY) > 128
    bits = g[:, 1:] ^ g[:, :-1]
    v = 0
    for row in bits.ravel():
        v = ((v << 1) | int(row)) & 0x7FFFFFFFFFFFFFFF
    return v


def _norm(desc: np.ndarray) -> np.ndarray:
    d = desc.astype(np.float32).copy()
    n = np.linalg.norm(d, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return d / n


def _mask_filter(kp, keep: np.ndarray):
    sel = [i for i, k in enumerate(kp)
           if keep[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
    return sel


def local_for_pair(img_bgr: np.ndarray, cfg: dict,
                   mi: dict | None = None):
    """图间比对前置门：best_channel + 扩展掩膜，返回 (ch, mask_u8)。
    掩膜同时传给 sd.sift_match（关键点级过滤）与 structure_correlations
    （exclude）——图间路径自此与图内同吃掩膜（规格硬约束）。
    掩膜后关键点 < features.min_pair_kp 视为无可验特征 → None。"""
    f = cfg["features"]
    if mi is None:
        mi = natural_mask(img_bgr, None, cfg)
    if mi["low_info"]:
        return None
    sift = cv2.SIFT_create(nfeatures=f["sift_pair_nfeatures"],
                           contrastThreshold=f["sift_pair_contrast"],
                           edgeThreshold=f["sift_pair_edge"])
    ch = sd.best_channel(img_bgr)
    mask_u8 = np.where(mi["keep"], np.uint8(255), np.uint8(0))
    kp, _de = sift.detectAndCompute(ch, mask_u8)
    if kp is None or len(kp) < f["min_pair_kp"]:
        return None
    return ch, mask_u8


def local_for_index(img_bgr: np.ndarray, alpha: np.ndarray | None,
                    cfg: dict, mirror: bool = False, mi: dict | None = None):
    """入库/查询侧局部特征：通道 × {direct[, mirror]} 掩膜过滤 + 按响应截断
    + L2 归一化。返回 [(标签, kps_meta[(x,y,size,resp)], desc)]；
    标签 = 变体+通道（如 "dB"/"mG"）。镜像召回靠查询侧翻转重提取
    （关键点无镜像对称性，翻转图必须原生检测——ALGORITHM.md T3）。
    低信息图（mi.low_info）返回 []——只保留哈希/全局层（规格硬约束）。"""
    f = cfg["features"]
    if mi is None:
        mi = natural_mask(img_bgr, alpha, cfg)
    if mi["low_info"]:
        return []
    keep = mi["keep"]
    sift = cv2.SIFT_create(nfeatures=f["sift_index_nfeatures"],
                           contrastThreshold=f["sift_index_contrast"],
                           edgeThreshold=f["sift_index_edge"])
    variants = (("d", img_bgr, keep),) if not mirror else \
        (("d", img_bgr, keep), ("m", cv2.flip(img_bgr, 1), cv2.flip(keep, 1)))
    out = []
    for tag, im, km in variants:
        for cname in f["index_channels"]:
            ch = im[:, :, "BGR".index(cname)]
            if ch.std() < f["min_channel_std"]:
                continue
            kp, de = sift.detectAndCompute(ch, None)
            if de is None or len(kp) < f["min_index_kp"]:
                continue
            sel = _mask_filter(kp, km)
            if len(sel) < f["min_index_kp"]:
                continue
            sel.sort(key=lambda i: -kp[i].response)
            sel = sel[:f["max_per_channel"]]
            out.append((tag + cname,
                        [(kp[i].pt[0], kp[i].pt[1], kp[i].size, kp[i].response)
                         for i in sel],
                        _norm(de[sel])))
    return out


# ---------------------------------------------------------------- 图间特征缓存

def cache_ns(cfg: dict) -> str:
    """磁盘特征缓存的参数摘要（版本 + 掩膜/SIFT 参数）——改参数即整体
    失效，绝不串味。cv2/numpy 版本入键：不同版本的 SIFT/浮点行为不同。"""
    import hashlib
    import cv2 as _cv2
    f = cfg["features"]
    blob = dict(ver="cc_diskcache.CACHE_VER+" + _cv2.__version__ + "+np"
                + np.__version__,
                mask=cfg["mask"],
                sift_whole=[40000, 0.008, 12],
                sift_pair=[0, f["sift_pair_contrast"], f["sift_pair_edge"]])
    return hashlib.sha256(repr(sorted(blob.items())).encode()).hexdigest()[:16]


class _PairBundle:
    """单图 × 升采样倍率的图间终验特征束：{通道: {变体: (pts, desc)}}，
    通道惰性检测（similar_pair_multi 的通道早停让多数图只碰 gray 就够）。
    检测参数与 sd.pair_clusters 现场检测完全同参（nfeatures=0/0.012/12，
    掩膜 uint8），结果与现场逐位一致——缓存只是把"每对终验都重检测"变为
    "每图每通道每变体只检测一次"。pts/desc 在变体坐标系内（镜像帧）。"""

    def __init__(self, cache: "PairFeatureCache", img_bgr: np.ndarray,
                 mask_u8: np.ndarray | None, up: int, fkey: str | None):
        self._cache = cache
        self._fkey = fkey
        self._up = up
        self._lock = threading.Lock()
        self._chans: dict[str, dict] = {}
        self.nbytes = 0
        h, w = img_bgr.shape[:2]
        if up > 1:
            # 与 similar_pair_multi 的升采样同法（INTER_CUBIC / INTER_NEAREST）
            img_up = cv2.resize(img_bgr, (w * up, h * up),
                                interpolation=cv2.INTER_CUBIC)
            mask_up = (cv2.resize(mask_u8, (w * up, h * up),
                                  interpolation=cv2.INTER_NEAREST)
                       if mask_u8 is not None else None)
        else:
            img_up, mask_up = img_bgr, mask_u8
        gray = (cv2.cvtColor(img_up, cv2.COLOR_BGR2GRAY)
                if img_up.ndim == 3 else img_up)
        self._chs = {"gray": gray, "B": img_up[:, :, 0],
                     "G": img_up[:, :, 1], "R": img_up[:, :, 2]}
        self._mask = mask_up

    def channel(self, name: str) -> dict:
        with self._lock:
            if name in self._chans:
                return self._chans[name]
        # 磁盘层（同输入必同输出的确定性产物；调参重跑秒级的关键）
        disk, ns = self._cache.disk, self._cache.ns
        if disk is not None and self._fkey and ns:
            d = disk.load(self._fkey, "pairch", f"{ns}|up{self._up}|{name}")
            if d is not None:
                feats = {v: (d[f"pts|{v}"], d[f"desc|{v}"])
                         for v in ("direct", "mirror_h", "mirror_v")}
                with self._lock:
                    if name not in self._chans:
                        self._chans[name] = feats
                        self._cache._account(self, feats)
                return self._chans[name]
        feats = sd.pair_detect(self._chs[name], self._mask)
        if disk is not None and self._fkey and ns:
            disk.save(self._fkey, "pairch", f"{ns}|up{self._up}|{name}",
                      **{f"pts|{v}": feats[v][0] for v in feats},
                      **{f"desc|{v}": feats[v][1] for v in feats})
        with self._lock:
            if name not in self._chans:
                self._chans[name] = feats
                self._cache._account(self, feats)
        return self._chans[name]


class PairFeatureCache:
    """图间终验的 per-image SIFT 缓存（键=媒体路径）。字节预算 LRU；
    超预算淘汰最久未用的整束（在途引用不受影响，只是下次重算）。
    disk/ns：可选磁盘层（cc_diskcache），fkey=媒体文件字节 sha。"""

    def __init__(self, budget_bytes: int, disk=None, ns: str = ""):
        self.budget = max(0, int(budget_bytes))
        self.disk = disk
        self.ns = ns
        self._lock = threading.Lock()
        self._d: "OrderedDict[str, _PairBundle]" = OrderedDict()
        self._nbytes = 0

    def bundle(self, key: str, img_bgr: np.ndarray,
               mask_u8: np.ndarray | None, up: int = 1,
               fkey: str | None = None) -> _PairBundle:
        with self._lock:
            hit = self._d.get(key)
            if hit is not None:
                self._d.move_to_end(key)
                return hit
        b = _PairBundle(self, img_bgr, mask_u8, up, fkey)
        with self._lock:
            self._d[key] = b
            self._evict()
        return b

    def _account(self, bundle: _PairBundle, feats: dict) -> None:
        n = sum(p.nbytes + d.nbytes
                for p, d in feats.values())
        with self._lock:
            bundle.nbytes += n
            self._nbytes += n
            self._evict()

    def _evict(self) -> None:
        while self._nbytes > self.budget and len(self._d) > 1:
            _, old = self._d.popitem(last=False)
            self._nbytes -= old.nbytes

    def stats(self) -> dict:
        with self._lock:
            return dict(bundles=len(self._d), mb=round(self._nbytes / 1e6, 1))


def pair_gate(img_bgr: np.ndarray, cfg: dict, mi: dict | None = None,
              pair_cache: "PairFeatureCache | None" = None,
              key: str | None = None,
              fkey: str | None = None) -> tuple | None:
    """图间比对前置门（local_for_pair 的缓存版）：best_channel + 扩展掩膜，
    关键点数下限用缓存（pair_detect，nfeatures=0）判定——与旧门
    （nfeatures=20000 截断）等价：min_pair_kp ≪ 截断上限，截断不改变
    "≥16 点"的判定。返回 (ch, mask_u8)；同时把 best 通道预热进缓存。"""
    f = cfg["features"]
    if mi is None:
        mi = natural_mask(img_bgr, None, cfg)
    if mi["low_info"]:
        return None
    bname, ch = sd.best_channels(img_bgr, top=1)[0]
    mask_u8 = np.where(mi["keep"], np.uint8(255), np.uint8(0))
    if pair_cache is not None and key is not None:
        feats = pair_cache.bundle(key, img_bgr, mask_u8, 1,
                                  fkey=fkey).channel(bname)
        if len(feats["direct"][0]) < f["min_pair_kp"]:
            return None
    return ch, mask_u8
