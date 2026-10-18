#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图内重复（拼图面板重复视野）检测
================================

技术路线（对任意"多面板拼图/疑似同源裁剪"图片通用）：

  0. 整图模式    （默认，--mode whole）不做面板分割：整图 SIFT 自匹配（A=B=同一
                张图），排除画布底色（白/黑边带中位数±10）、透明像素（alpha≤8）、
                文字/小标记区块（非背景小元件+暗底白色水印，膨胀成块）后，
                Lowe 比值阶梯（排除自身与近距点）召回，迭代 RANSAC 抽取多个
                几何簇（每簇=一对重复区域），镜像变体在翻转坐标系内匹配后折叠
                回原图，平凡自映射簇（恒等/近恒等变换）剔除，最后结构像素 NCC
                确认。免分割对任意排版通用，面板不再需要可分。
  1. 面板分割    （--mode panels）程序化检测内容面板边界（背景色估计 + 结构密度
                图 + 连通域），避免手工猜面板坐标；失败时可 --panels 手工指定
                或自动按留白切分。
  2. 特征召回    每个面板自动选信息量最大的通道（荧光图灰度会稀释蓝通道，
                故在 gray/R/G/B 中按拉普拉斯方差选通道），SIFT 低对比阈值提点，
                FLANN KNN + Lowe 比值检验，比值阈值按 [0.75,0.80,0.85,0.90]
                阶梯自动放宽直至召回达标（灵敏度优先）。
  3. 几何验证    单应/部分仿射两种模型都跑 RANSAC(MAGSAC)，取内点多者；
                内点空间展布检查（防"同一坐标退化簇"误报）。B 侧另尝试
                水平/垂直镜像坐标系——SIFT 描述子无镜像不变性，镜像复制
                必须在翻转坐标下匹配、再把对应点映射回原图做几何验证。
  4. 重叠计算    用验证过的变换把 A 面板四角映射进 B 面板矩形，
                Sutherland–Hodgman 多边形裁剪得到重叠区，双向各算一份。
  5. 像素确认    只在重叠多边形内的"结构像素"（拉普拉斯响应显著处，即核点/边缘，
                排除荧光图大片黑底）上算 NCC，≥0.8 才判 verified。
                —— 黑底上直接 NCC/模板匹配会虚高，这是荧光图的已知陷阱。
  6. 可视化      (a) 整图：面板框 + 每对特征点独立色相的半透明连线
                    （同对同色、邻对色相拉开，一一对应可逐对追认）
                (b) 重叠区域高亮图（半透明红填充，两个面板各标一份）
                另输出 JSON 报告。

用法：
  python selfdup_detect.py <图片路径> [--mode whole|panels] [--outdir 目录]
                           [--panels "x,y,w,h;x,y,w,h"] [--min-inliers 16]
                           [--no-verify] [--selftest]
  默认 --mode whole：整图自匹配免分割；--panels 会强制走面板模式。

依赖：numpy、opencv-python（>=4.5）。
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import cv2
import numpy as np

# Windows 中文路径：OpenCV imwrite/imread 会静默失败，必须走字节编解码
sys.stdout.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------- 并行/设备配置
# 性能铁律（2026-09-29 显卡驱动崩溃教训）：GPU（torch CUDA）只允许主引擎
# 进程持有——池子子进程各自建 CUDA 上下文并发跑 cdist 会打爆显存把 WDDM
# 驱动整个拖崩（重启级故障）。所有池子负载一律 CPU；主进程 GPU 调用经
# _GPU_LOCK 串行。线程池只承载无 RNG 的计算（检测/掩膜/NCC/渲染）；一切
# RANSAC 要么在主线程串行，要么在带逐作业种子复位的进程池内核里。

_GPU_LOCK = threading.Lock()
_GPU_OK = True        # 显存不足/驱动异常后粘性回退 CPU（同次运行内设备一致）
_POOL_WORKERS = max(1, min(12, (os.cpu_count() or 4) // 2))
_SIFT_THREADS = max(1, min(8, (os.cpu_count() or 4) // 2))
_VERIFY_THREADS = max(1, min(8, (os.cpu_count() or 4) // 2))


def set_parallel(sift_threads: int | None = None,
                 verify_threads: int | None = None,
                 pool_workers: int | None = None) -> None:
    """引擎侧按配置 [perf] 覆盖并行度（0/None 保持 auto）。
    pool_workers 必须在首次派发作业前设置（池为懒创建单例）。"""
    global _SIFT_THREADS, _VERIFY_THREADS, _POOL_WORKERS
    if sift_threads:
        _SIFT_THREADS = max(1, sift_threads)
    if verify_threads:
        _VERIFY_THREADS = max(1, verify_threads)
    if pool_workers:
        _POOL_WORKERS = max(2, pool_workers)


def _thread_map(fn, items, workers: int):
    """有界并行 map：结果顺序 == 输入顺序（与调度无关）。fn 必须无 RNG。
    workers ≤1 或序列过短时退化为串行——与历史行为逐位一致。"""
    items = list(items)
    if workers <= 1 or len(items) < 2:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


# ---------------------------------------------------------------- IO

def imread_cn(path: str | Path) -> np.ndarray | None:
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def imwrite_cn(path: str | Path, img: np.ndarray) -> bool:
    suffix = Path(path).suffix or ".png"
    ok, buf = cv2.imencode(suffix, img)
    if ok:
        Path(path).write_bytes(buf.tobytes())
    return bool(ok)


# ---------------------------------------------------------------- 面板分割

def segment_panels(bgr: np.ndarray,
                   min_area_frac: float = 0.03,
                   min_dim_frac: float = 0.10) -> list[list[int]]:
    """返回按行优先排序的面板 [x, y, w, h] 列表（程序化，勿手猜）。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    H, W = gray.shape

    # 背景灰度取四周边带中位数（黑底荧光图≈0，白底亮场≈255，通吃）
    band = 5
    border = np.concatenate([gray[:band].ravel(), gray[-band:].ravel(),
                             gray[:, :band].ravel(), gray[:, -band:].ravel()])
    bg = float(np.median(border))

    # 结构 = 亮度异于背景 或 有局部梯度（点/边缘/文字都算）
    diff = (np.abs(gray - bg) > 12).astype(np.float32)
    lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
    grad = (lap > 6).astype(np.float32)
    structure = np.maximum(diff, grad)

    # 密度图：核大小随图幅自适应。核取得偏小以免相邻面板被桥接（如面板旁的
    # 文字标签）；内部稀疏点洞靠形态学闭运算 + 连通域 bbox 天然补齐（空环 bbox 仍=面板矩形）。
    k = int(np.clip(max(W, H) // 200, 5, 13)) | 1
    dens = cv2.GaussianBlur(structure, (k, k), 0)
    m = (dens > 0.04).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE,
                         cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))

    n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    boxes = []
    for i in range(1, n):
        x, y, w, h, a = (int(v) for v in stats[i])
        if a < min_area_frac * W * H:
            continue
        if w < min_dim_frac * W or h < min_dim_frac * H:
            continue
        # 紧致化：密度图经模糊会外扩几像素，若面板框带黑边，重叠多边形会
        # 把"一侧是内容、另一侧是黑底"的过渡带算进结构验证，NCC 被严重稀释——
        # 故 bbox 收紧到该连通域内未模糊的原始结构像素范围。
        ys, xs = np.where((lab == i) & (structure > 0))
        if len(xs) == 0:
            continue
        boxes.append([int(xs.min()), int(ys.min()),
                      int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)])
    boxes.sort(key=lambda b: (b[1] // max(H // 2, 1), b[0]))

    if len(boxes) < 2:
        boxes = _gutter_split_fallback(bgr, boxes)
    return boxes


def _gutter_split_fallback(bgr: np.ndarray, boxes: list[list[int]]) -> list[list[int]]:
    """分割不出 ≥2 面板时：找最大的整列/整行背景留白，沿留白对半切。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    H, W = gray.shape
    band = 5
    border = np.concatenate([gray[:band].ravel(), gray[-band:].ravel(),
                             gray[:, :band].ravel(), gray[:, -band:].ravel()])
    bg = float(np.median(border))
    isbg = (np.abs(gray - bg) < 6)

    col_bg = isbg.mean(axis=0)   # 每列背景占比
    row_bg = isbg.mean(axis=1)
    best = None  # (width, axis, pos)
    for axis, prof, size in (("v", col_bg, W), ("h", row_bg, H)):
        run_start, run_len = 0, 0
        for pos in range(size):
            if prof[pos] > 0.98:
                run_len += 1
            else:
                if run_len > 0:
                    cand = (run_len, axis, run_start + run_len // 2)
                    if best is None or cand[0] > best[0]:
                        best = cand
                run_start, run_len = pos + 1, 0
        if run_len > 0:
            cand = (run_len, axis, run_start + run_len // 2)
            if best is None or cand[0] > best[0]:
                best = cand
    if best is None or best[0] < 0.02 * max(W, H):
        return boxes
    _, axis, pos = best
    if axis == "v":
        return [[0, 0, pos, H], [pos, 0, W - pos, H]]
    return [[0, 0, W, pos], [0, pos, W, H - pos]]


def parse_panels(spec: str) -> list[list[int]]:
    out = []
    for part in spec.split(";"):
        x, y, w, h = (int(v) for v in part.split(","))
        out.append([x, y, w, h])
    return out


# ---------------------------------------------------------------- 特征匹配

def best_channel(bgr: np.ndarray) -> np.ndarray:
    """荧光图走灰度会把蓝信号压到 0.114 倍；在 gray/B/G/R 里选拉普拉斯方差最大者。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    cands = [gray] + [bgr[:, :, i] for i in range(3)]
    scores = [float(cv2.Laplacian(c.astype(np.float32), cv2.CV_32F, ksize=3).std())
              for c in cands]
    return cands[int(np.argmax(scores))]


def _geometry_verify(p1: np.ndarray, p2: np.ndarray, shapeA, shapeB,
                     reproj: float) -> dict | None:
    """单应(MAGSAC)与部分仿射(RANSAC)双模型验证，取内点多者（含展布检查）。"""
    cands = []
    Hm, maskH = cv2.findHomography(p1, p2, cv2.USAC_MAGSAC, reproj,
                                   maxIters=20000, confidence=0.99999)
    if Hm is not None and maskH is not None:
        cands.append(("homography", Hm, maskH.ravel().astype(bool)))
    Am, maskA = cv2.estimateAffinePartial2D(p1, p2, method=cv2.RANSAC,
                                            ransacReprojThreshold=reproj,
                                            maxIters=20000, confidence=0.99999)
    if Am is not None and maskA is not None:
        cands.append(("affine-partial", Am, maskA.ravel().astype(bool)))
    best = None
    for model, M, inlier in cands:
        n_in = int(inlier.sum())
        if n_in < 8:
            continue
        if not _spread_ok(p1[inlier], p2[inlier], shapeA, shapeB)[0]:
            continue
        if best is None or n_in > best["inliers"]:
            best = dict(model=model, M=M, inlier_mask=inlier, inliers=n_in,
                        p1=p1, p2=p2)
    return best


def _sift_variant(imgA: np.ndarray, imgB: np.ndarray, min_inliers: int,
                  reproj: float, variant: str,
                  maskA: np.ndarray | None = None,
                  maskB: np.ndarray | None = None) -> dict | None:
    """单个坐标系变体的召回+验证。Lowe ratio 阶梯达标即停（灵敏度优先）。
    镜像变体在翻转坐标系内做 RANSAC（该坐标系下几何保向，USAC 不会拒绝；
    反射矩阵在验证通过后再折叠进最终变换），最后把 p2 映射回原图坐标。
    maskA/maskB（uint8，255=保留）：自然图像掩膜在图间路径的关键点级过滤
    （2026-09-27 阶段 3；None 时行为与历史逐位一致）。金字塔边界渗漏由
    检测后过滤兜底。"""
    sift = cv2.SIFT_create(nfeatures=0, contrastThreshold=0.012, edgeThreshold=12)
    kpA, deA = sift.detectAndCompute(imgA, maskA)
    kpB, deB = sift.detectAndCompute(imgB, maskB)
    if maskA is not None and kpA:
        selA = [i for i, k in enumerate(kpA)
                if maskA[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
        kpA = [kpA[i] for i in selA]
        deA = deA[selA] if deA is not None else None
    if maskB is not None and kpB:
        selB = [i for i, k in enumerate(kpB)
                if maskB[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
        kpB = [kpB[i] for i in selB]
        deB = deB[selB] if deB is not None else None
    if deA is None or deB is None or len(kpA) < 8 or len(kpB) < 8:
        return None
    flann = cv2.FlannBasedMatcher(dict(algorithm=1, trees=5), dict(checks=64))
    ptsA = np.float32([k.pt for k in kpA])
    ptsB = np.float32([k.pt for k in kpB])
    hB, wB = imgB.shape[:2]
    best = None
    for ratio in (0.75, 0.80, 0.85, 0.90):
        raw = flann.knnMatch(deA, deB, k=2)
        good = [m for m, n in (p for p in raw if len(p) == 2)
                if m.distance < ratio * n.distance]
        if len(good) < 8:
            continue
        p1 = ptsA[[m.queryIdx for m in good]].copy()
        p2 = ptsB[[m.trainIdx for m in good]].copy()
        cand = _geometry_verify(p1, p2, imgA.shape, imgB.shape, reproj)
        if cand is None:
            continue
        if variant == "mirror_h":
            F = np.float32([[-1, 0, wB - 1], [0, 1, 0], [0, 0, 1]])
        elif variant == "mirror_v":
            F = np.float32([[1, 0, 0], [0, -1, hB - 1], [0, 0, 1]])
        else:
            F = None
        if F is not None:
            # 变换矩阵：A -> 翻转B 折叠上翻转 => A -> 原B（含反射）
            if cand["M"].shape == (3, 3):
                cand["M"] = F @ cand["M"]
            else:
                F2, f2 = F[:2, :2], F[:2, 2]
                cand["M"] = np.hstack([F2 @ cand["M"][:, :2],
                                       (F2 @ cand["M"][:, 2] + f2).reshape(2, 1)])
            cand["p2"][:, 0 if variant == "mirror_h" else 1] = \
                (wB - 1 if variant == "mirror_h" else hB - 1) - \
                cand["p2"][:, 0 if variant == "mirror_h" else 1]
        cand.update(ratio=ratio, raw=len(good), variant=variant)
        if best is None or cand["inliers"] > best["inliers"]:
            best = cand
        if best["inliers"] >= min_inliers:
            break
    return best


def sift_match(imgA: np.ndarray, imgB: np.ndarray, min_inliers: int,
               reproj: float = 3.0, maskA: np.ndarray | None = None,
               maskB: np.ndarray | None = None) -> dict | None:
    """SIFT + Lowe ratio 阶梯召回 + 双模型几何验证。
    正向匹配不达标时依次尝试 B 的水平/垂直镜像（SIFT 无镜像不变性，
    镜像复制只能先在翻转坐标系下匹配，再映射回原图验证）。
    maskA/maskB：自然图像掩膜（uint8 255=保留）；镜像变体的翻转坐标系
    内掩膜同步翻转，过滤语义在翻转系内一致。"""
    best = _sift_variant(imgA, imgB, min_inliers, reproj, "direct",
                         maskA, maskB)
    if best and best["inliers"] >= min_inliers:
        return best
    for variant, flipcode in (("mirror_h", 1), ("mirror_v", 0)):
        flipped = cv2.flip(imgB, flipcode)
        fmask = cv2.flip(maskB, flipcode) if maskB is not None else None
        cand = _sift_variant(imgA, flipped, min_inliers, reproj, variant,
                             maskA, fmask)
        if cand and (best is None or cand["inliers"] > best["inliers"]):
            best = cand
        if best and best["inliers"] >= min_inliers:
            break
    return best


def pair_detect(ch: np.ndarray, mask: np.ndarray | None = None,
                variants=("direct", "mirror_h", "mirror_v")) -> dict:
    """单图逐变体原生 SIFT 检测 + 掩膜过滤（pair_clusters 的检测段拆出，
    供图间终验的 per-image 缓存复用——同一张图参与多对终验只检测一次）。
    mask：uint8（255=保留），与 pair_clusters 现场检测同参
    （nfeatures=0/contrast=0.012/edge=12），检出结果与现场逐位一致。
    镜像变体在翻转图上原生检测（T3），返回 pts/desc 均在变体坐标系内。"""
    flips = {"direct": None, "mirror_h": 1, "mirror_v": 0}
    out = {}
    for variant in variants:
        flipcode = flips[variant]
        img = ch if flipcode is None else cv2.flip(ch, flipcode)
        m = mask if flipcode is None or mask is None else cv2.flip(mask, flipcode)
        sift = cv2.SIFT_create(nfeatures=0, contrastThreshold=0.012,
                               edgeThreshold=12)
        kp, de = sift.detectAndCompute(img, m)
        if de is None or len(kp) == 0:
            out[variant] = (np.zeros((0, 2), np.float32),
                            np.zeros((0, 128), np.float32))
            continue
        if m is not None:
            sel = [i for i, k in enumerate(kp)
                   if m[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
            out[variant] = (np.float32([kp[i].pt for i in sel]), de[sel])
        else:
            out[variant] = (np.float32([k.pt for k in kp]), de)
    return out


def pair_matches(deA: np.ndarray, deB: np.ndarray,
                 use_cuda: bool = False):
    """pair_clusters 的匹配段：精确 KNN(k=2) + 有效性过滤。
    返回 (ia, ib, rt)——rt = d0/d1 供比值阶梯在重启内核里反复使用。"""
    idx, dist = _knn(deA, deB, 2, use_cuda)
    valid = np.isfinite(dist[:, 0]) & (dist[:, 1] > 1e-6)
    ia = np.where(valid)[0]
    return ia, idx[ia, 0], dist[ia, 0] / dist[ia, 1]


# 大对 KNN 池化阈值：|A|·|B| ≥ 4e8（≈20k×20k）才值得进池——KNN 是内存
# 带宽型计算，主进程单算一个大对要分钟级；池化后多 worker 并行吃满带宽
# （30MP×30MP 对的 12 次 KNN 实测主进程串行 20min+ 仍未完成）。
_POOL_MATCH_MIN = 400_000_000


def _pair_match_kernel(payload):
    """图间大对的单变体 KNN 内核（可在子进程运行，纯 CPU）：每个变体
    一个作业、多 worker 并行（一个作业装全部变体会退化成单 worker 串行）。
    精确 KNN 纯函数——结果只依赖输入与 BLAS 线程布局，池内布局固定
    故可复现。payload=(deA, variant, deB)，返回 (variant, ia, ib, rt)。"""
    (deA, variant, deB) = payload
    return variant, *pair_matches(deA, deB, False)


def _pair_restart_kernel(payload):
    """pair_clusters 单次重启的进程池内核：种子复位 + 3 变体 × 阶梯迭代
    RANSAC。检测与 KNN 已在调用方完成（载荷 = 每变体匹配三元组 + 点集，
    MB 级）。变体间经 max_clusters 上限与 RNG 消耗序列耦合——必须以整次
    重启为作业单元（拆到变体级会改变 RNG 消耗顺序，结果不可复现）。"""
    (restart, mdata, ptsA, ptsBv, shapeA, shapeB, min_inliers,
     reproj, max_clusters, ladder, seed0) = payload
    cv2.setRNGSeed(seed0 + restart)
    out: list[dict] = []
    hB2, wB2 = shapeB[:2]
    for variant in ("direct", "mirror_h", "mirror_v"):
        if len(out) >= max_clusters:
            break
        md = mdata.get(variant)
        if md is None:
            continue
        ia, ib, rt = md
        ptsB = ptsBv[variant]
        alive = np.ones(len(ia), bool)
        for t in ladder:
            while len(out) < max_clusters:
                cand = np.where(alive & (rt < t))[0]
                if len(cand) < min_inliers:
                    break
                best = _geometry_verify(ptsA[ia[cand]], ptsB[ib[cand]],
                                        shapeA, shapeB, reproj)
                if best is None or best["inliers"] < min_inliers:
                    break
                inl = best["inlier_mask"]
                sub = cand[inl]
                p1o = best["p1"][inl]
                p2o = best["p2"][inl]
                M = best["M"]
                if variant != "direct":
                    M, p2o = _fold_mirror(M, p2o, variant, wB2, hB2)
                out.append(dict(model=best["model"], M=M,
                                inliers=int(best["inliers"]),
                                p1=p1o, p2=p2o, variant=variant,
                                ratio_thr=float(t)))
                alive[sub] = False
    return out


def pair_clusters(chA: np.ndarray, chB: np.ndarray, min_inliers: int = 16,
                  maskA: np.ndarray | None = None,
                  maskB: np.ndarray | None = None, reproj: float = 3.0,
                  max_clusters: int = 6,
                  ladder=(0.75, 0.80, 0.85, 0.90, 0.92, 0.94),
                  restarts: int = 3, featsA: dict | None = None,
                  featsB: dict | None = None, use_cuda: bool = False,
                  runner=None) -> list[dict]:
    """两图迭代多簇抽取（图间局部相似，T28）。

    图内路径的多簇杠杆（比值阶梯 × 迭代 RANSAC、抽出即移除内点继续）此前
    没有图间版本——sift_match 只取单簇，高自相似点云（DAPI 核群）会把唯一
    一次 RANSAC 锁到错误全局共识上、吸收真子区匹配（T16：错误共识 121 内点
    NCC 0.047，真子区匹配不可见）。本函数对 direct + 两个镜像变体各抽簇：
    每变体按阶梯由紧到松，每级迭代验证——簇 ≥min_inliers 即记录并移除其
    内点继续，直到无簇或达上限。KNN 用 _knn 精确路径（GEMM，确定性）。
    镜像簇在翻转坐标系内验证后折叠回原坐标。
    restarts（T28b）：MAGSAC 在高自相似点云上"哪个共识胜出"随机（图片3↔
    图片1 实测：一次运行抽到 159 内点真簇、另一次锁 64 内点噪声共识且吸收
    真匹配后再无可抽簇）——固定种子集独立重启，合并按内点包围盒 IoU 去重，
    真簇至少在一个重启里胜出。
    性能形态（2026-09-29）：检测与 KNN 只做一次（旧版在 restarts×变体循环
    内重复检测 B 侧 9 次、KNN 3 次——结果确定性不变，纯浪费）；featsA/
    featsB 传入 pair_detect 缓存结果时完全跳过现场检测，与现场逐位一致；
    runner 把每次重启派发到进程池（种子在内核内复位）。
    返回按内点数降序的簇列表，每簇 dict(model, M, inliers, p1, p2,
    variant, ratio_thr)，M/p2 均为 B 图原坐标系。"""
    if featsA is None:
        featsA = pair_detect(chA, maskA, variants=("direct",))
    if featsB is None:
        featsB = pair_detect(chB, maskB)
    ptsA, deA = featsA["direct"]
    if deA is None or len(ptsA) < 8:
        return []
    mdata: dict[str, tuple] = {}
    ptsBv: dict[str, np.ndarray] = {}
    for variant, (ptsB, deB) in featsB.items():
        ptsBv[variant] = ptsB
    cands = [(v, featsB[v][1]) for v in featsB
             if featsB[v][1] is not None and len(ptsA) >= 8
             and len(featsB[v][0]) >= 8]
    # 大对 KNN 池化（无 GPU 路径的短板）：超过阈值时每变体一个池作业
    # （多 worker 并行吃满内存带宽）；阈值内仍在主进程算（小 KNN 池化
    # 反被 IPC 支配）。确定性：KNN 纯函数，池内 BLAS 线程布局固定 →
    # 同输入同输出。
    big = (not use_cuda and cands
           and max(len(ptsA) * len(featsB[v][0]) for v, _ in cands)
           >= _POOL_MATCH_MIN)
    if big:
        deA_c = np.ascontiguousarray(deA)
        jobs = [(deA_c, v, deB) for v, deB in cands]
        for v, ia, ib, rt in _pool_submit(jobs, _pair_match_kernel,
                                          force=True):
            mdata[v] = (ia, ib, rt)
    else:
        for v, deB in cands:
            mdata[v] = pair_matches(deA, deB, use_cuda)
    seed0 = 20260928
    payloads = [(restart, mdata, ptsA, ptsBv, chA.shape, chB.shape,
                 min_inliers, reproj, max_clusters, ladder, seed0)
                for restart in range(max(1, restarts))]
    if runner is not None:
        all_out: list[dict] = [c for res in runner(payloads) for c in res]
    else:
        all_out = [c for p in payloads for c in _pair_restart_kernel(p)]
    # 重启间去重：同变体、双侧内点包围盒 IoU>0.5 视为同一簇（取内点多者，
    # 列表已按内点数降序，先到先得）
    def _biou(p, q):
        a = (p[:, 0].min(), p[:, 1].min(), p[:, 0].max(), p[:, 1].max())
        b2 = (q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max())
        ix = max(0.0, min(a[2], b2[2]) - max(a[0], b2[0])) * \
            max(0.0, min(a[3], b2[3]) - max(a[1], b2[1]))
        ua = (a[2] - a[0]) * (a[3] - a[1]) + (b2[2] - b2[0]) * (b2[3] - b2[1]) - ix
        return ix / ua if ua > 0 else 0.0
    all_out.sort(key=lambda c: -c["inliers"])
    kept: list[dict] = []
    for c in all_out:
        if not any(k["variant"] == c["variant"]
                   and _biou(c["p1"], k["p1"]) > 0.5
                   and _biou(c["p2"], k["p2"]) > 0.5 for k in kept):
            kept.append(c)
    return kept


def _spread_ok(p1: np.ndarray, p2: np.ndarray, shapeA, shapeB) -> tuple[bool, float]:
    """内点空间展布检查：全挤在一条线/一个点的"一致簇"是退化匹配（旧版踩过）。"""
    hA, wA = shapeA[:2]
    hB, wB = shapeB[:2]
    for p, (h, w) in ((p1, (hA, wA)), (p2, (hB, wB))):
        ext = max(p[:, 0].max() - p[:, 0].min(), p[:, 1].max() - p[:, 1].min())
        if ext < 0.02 * max(w, h):
            return False, float(ext)
    return True, float(max(np.ptp(p1[:, 0]), np.ptp(p1[:, 1])))


# ---------------------------------------------------------------- 几何工具

def transform_points(M: np.ndarray, pts: np.ndarray) -> np.ndarray:
    if M.shape == (3, 3):
        ph = np.hstack([pts, np.ones((len(pts), 1))]) @ M.T
        return ph[:, :2] / ph[:, 2:3]
    Am = M[:, :2]
    return pts @ Am.T + M[:, 2]


def invert_model(M: np.ndarray) -> np.ndarray | None:
    try:
        if M.shape == (3, 3):
            return np.linalg.inv(M)
        return cv2.invertAffineTransform(M)
    except (cv2.error, np.linalg.LinAlgError):
        return None


def clip_poly_rect(poly: np.ndarray, w: float, h: float) -> np.ndarray | None:
    """Sutherland–Hodgman：把多边形裁剪到矩形 [0,w]x[0,h]。"""
    def clip_edge(pts, inside, intersect):
        out = []
        n = len(pts)
        for i in range(n):
            cur, prv = pts[i], pts[i - 1]
            ci, pi = inside(cur), inside(prv)
            if ci:
                if not pi:
                    out.append(intersect(prv, cur))
                out.append(cur)
            elif pi:
                out.append(intersect(prv, cur))
        return out

    pts = [tuple(map(float, p)) for p in poly]
    for (inside, intersect) in (
        (lambda p: p[0] >= 0, lambda a, b: (0.0, a[1] + (b[1] - a[1]) * (0 - a[0]) / (b[0] - a[0] + 1e-12))),
        (lambda p: p[0] <= w, lambda a, b: (float(w), a[1] + (b[1] - a[1]) * (w - a[0]) / (b[0] - a[0] + 1e-12))),
        (lambda p: p[1] >= 0, lambda a, b: (a[0] + (b[0] - a[0]) * (0 - a[1]) / (b[1] - a[1] + 1e-12), 0.0)),
        (lambda p: p[1] <= h, lambda a, b: (a[0] + (b[0] - a[0]) * (h - a[1]) / (b[1] - a[1] + 1e-12), float(h))),
    ):
        pts = clip_edge(pts, inside, intersect)
        if not pts:
            return None
    return np.array(pts, dtype=np.float32)


def poly_area(poly: np.ndarray) -> float:
    x, y = poly[:, 0], poly[:, 1]
    return abs(float(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1)))) / 2.0


# ---------------------------------------------------------------- 像素级确认

def structure_correlations(chA: np.ndarray, chB: np.ndarray, M: np.ndarray,
                           polyB: np.ndarray,
                           exclude: np.ndarray | None = None,
                           min_px: int | None = None) -> tuple[float | None, float | None]:
    """在重叠多边形内的结构像素上同时算 Pearson NCC 与 Spearman 秩相关。
    只认核点/边缘，黑底不参与——荧光图 TM/NCC 虚高陷阱的防护层。
    两侧先做 σ=1 轻度高斯模糊：抵消变换重采样的亚像素抖动与量化噪声
    （真副本相关性几乎不受影响，假阳性内容依旧不相关），结构像素取重叠区
    内 |Laplacian| 最强的前 10%。exclude：True=禁止采样的像素（底色/文字/
    透明区），同时不参与分位数统计。
    Pearson 对线性亮度/对比度差免疫但怕非线性色调差（gamma、局部增益）；
    Spearman 对任意单调色调变换免疫——两者联用把"亮度/色调不同"的副本
    验证补齐。返回 (pearson, spearman)。
    邻域裁剪（2026-09-29）：warp/模糊/拉普拉斯只算多边形 bbox + 16px 边距
    ——全帧 32MP warp 每簇每通道组合一次是图内验证的主成本，而典型簇只占
    图幅 3-20%。裁剪栅格上的扫描序与全帧一致（行列保序），掩膜/分位数/
    相关逐位等价；唯一差异是 warp 插值的浮点平移复合（~1e-7，第 4 位
    小数不受影响）。掩膜先取整再减整数偏移（round(a-b) 在 .5 边界会翻转）。"""
    hB, wB = chB.shape[:2]
    px = np.round(polyB).astype(np.int32)
    _m = 16  # 边距 ≥ 模糊核/拉普拉斯/腐蚀半径（σ=1→~4px，Laplacian 1px，erode 2px）
    x0 = max(0, int(px[:, 0].min()) - _m)
    x1 = min(wB, int(px[:, 0].max()) + 1 + _m)
    y0 = max(0, int(px[:, 1].min()) - _m)
    y1 = min(hB, int(px[:, 1].max()) + 1 + _m)
    if x1 <= x0 or y1 <= y0:
        return None, None
    rw, rh = x1 - x0, y1 - y0
    # 输出平移 T 复合进 M：采样格点与全帧一一对应（整数偏移）
    T = np.float64([[1, 0, -x0], [0, 1, -y0], [0, 0, 1]])
    M64 = np.asarray(M, np.float64)
    if M64.shape == (3, 3):
        warpA = cv2.warpPerspective(chA, (T @ M64), (rw, rh),
                                    flags=cv2.INTER_LINEAR)
    else:
        Ml = T @ np.vstack([M64, [0, 0, 1]])
        warpA = cv2.warpAffine(chA, Ml[:2], (rw, rh), flags=cv2.INTER_LINEAR)
    mask = np.zeros((rh, rw), np.uint8)
    cv2.fillPoly(mask, [(px - np.int32([x0, y0]))], 255)
    # 内缩 2px：多边形边界处存在重采样/裁边过渡像素，不参与验证
    mask = cv2.erode(mask, np.ones((5, 5), np.uint8))
    forb = (np.zeros((rh, rw), bool) if exclude is None
            else exclude[y0:y1, x0:x1].astype(bool))
    # 像素证据下限按图幅分档：300px 是多 MP 大图的标定值，对 <0.4MP 的小图
    # 相当于把证据要求按占比收紧约 6 倍——同物理内容的小图重复区会被卡死
    # （图片5 红框凸包 in_ov≈3000 恰好差一步到 P90 结构像素 300）。
    # min_px：显式覆盖（T26 升采样路径传 120——升采样后图幅超 0.4MP 会
    # 误跳回 300 档，而小凸包的真实证据仍按小图计）。
    floor = min_px if min_px is not None else (300 if hB * wB >= 400_000 else 120)
    if int(mask.sum()) // 255 < floor:
        return None, None
    warpA = cv2.GaussianBlur(warpA, (0, 0), 1.0)
    chBs = cv2.GaussianBlur(chB[y0:y1, x0:x1], (0, 0), 1.0)
    lapB = np.abs(cv2.Laplacian(chBs, cv2.CV_32F, ksize=3))
    in_ov = lapB[(mask > 0) & ~forb]
    if in_ov.size < floor:
        return None, None
    tau = max(3.0, float(np.percentile(in_ov, 90)))
    struct = (lapB > tau) & (mask > 0) & ~forb
    if struct.sum() < floor:
        return None, None
    a = warpA[struct].astype(np.float32)
    b = chBs[struct].astype(np.float32)
    a -= a.mean()
    b -= b.mean()
    denom = float(np.sqrt((a * a).sum() * (b * b).sum()))
    pear = None if denom < 1e-6 else float((a * b).sum() / denom)
    # Spearman：秩上的 Pearson，对任意单调色调映射免疫
    ra = np.argsort(np.argsort(a)).astype(np.float64)
    rb = np.argsort(np.argsort(b)).astype(np.float64)
    ra -= ra.mean()
    rb -= rb.mean()
    denom_r = float(np.sqrt((ra * ra).sum() * (rb * rb).sum()))
    spear = None if denom_r < 1e-6 else float((ra * rb).sum() / denom_r)
    return pear, spear


def structure_ncc(chA: np.ndarray, chB: np.ndarray, M: np.ndarray,
                  polyB: np.ndarray, exclude: np.ndarray | None = None) -> float | None:
    """兼容旧接口：只返回 Pearson NCC（防护层同 structure_correlations）。"""
    return structure_correlations(chA, chB, M, polyB, exclude)[0]


def grow_region(chA: np.ndarray, chB: np.ndarray, M: np.ndarray,
                seed_poly: np.ndarray, keep: np.ndarray | None = None,
                corr_thr: float = 0.75) -> np.ndarray | None:
    """把已验证的重复区域从特征点凸包增长到真实边界。
    凸包只覆盖有特征点的地方（平坦/弱纹理区无关键点），系统性低估复制范围。
    做法：以已验证的 M 把源通道 warp 到目标帧（双侧 σ=1 模糊同 §3.7），
    在种子凸包外扩 60% 的窗口内按块（~min(h,w)/24，40-160px）与目标算相关：
    结构块 Pearson≥corr_thr 或 Spearman≥0.85 才接受；只保留与种子连通的
    连通域（防远处巧合相似块）；轮廓内部平坦/无像素块填洞计入（复制视野
    的黑底也是复制内容）。种子凸包压住的块无条件接受——增长结果面积
    单调不减（恒 ⊇ 原凸包）。失败返回 None（调用方回退凸包）。"""
    hB, wB = chB.shape[:2]
    blk = int(np.clip(min(hB, wB) // 24, 40, 160))
    xs, ys = seed_poly[:, 0], seed_poly[:, 1]
    wx0 = max(0, int(xs.min() - 0.6 * (xs.max() - xs.min()) - blk))
    wx1 = min(wB, int(xs.max() + 0.6 * (xs.max() - xs.min()) + blk))
    wy0 = max(0, int(ys.min() - 0.6 * (ys.max() - ys.min()) - blk))
    wy1 = min(hB, int(ys.max() + 0.6 * (ys.max() - ys.min()) + blk))
    nbx, nby = (wx1 - wx0) // blk, (wy1 - wy0) // blk
    if nbx < 1 or nby < 1:
        return None
    if nbx * nby > 6000:  # 防御超大窗口：放粗块
        blk = int(np.clip(max(wx1 - wx0, wy1 - wy0) // 80, blk, 480))
        nbx, nby = (wx1 - wx0) // blk, (wy1 - wy0) // blk
    # 窗口邻域裁剪（同 structure_correlations）：warp/模糊只算增长窗口
    # +16px 边距，块循环坐标平移进裁剪栅格；末段全帧画布保持原坐标。
    _m = 16
    cx0, cx1 = max(0, wx0 - _m), min(wB, wx1 + _m)
    cy0, cy1 = max(0, wy0 - _m), min(hB, wy1 + _m)
    T = np.float64([[1, 0, -cx0], [0, 1, -cy0], [0, 0, 1]])
    M64 = np.asarray(M, np.float64)
    if M64.shape == (3, 3):
        warpA = cv2.warpPerspective(chA, (T @ M64), (cx1 - cx0, cy1 - cy0),
                                    flags=cv2.INTER_LINEAR)
    else:
        Ml = T @ np.vstack([M64, [0, 0, 1]])
        warpA = cv2.warpAffine(chA, Ml[:2], (cx1 - cx0, cy1 - cy0),
                               flags=cv2.INTER_LINEAR)
    warpA = cv2.GaussianBlur(warpA, (0, 0), 1.0)
    chBs = cv2.GaussianBlur(chB[cy0:cy1, cx0:cx1], (0, 0), 1.0)
    valid = (np.ones((cy1 - cy0, cx1 - cx0), bool) if keep is None
             else (keep > 0)[cy0:cy1, cx0:cx1])
    seed_img = np.zeros((cy1 - cy0, cx1 - cx0), np.uint8)
    cv2.fillPoly(seed_img, [(np.round(seed_poly).astype(np.int32)
                             - np.int32([cx0, cy0]))], 1)
    acc = np.zeros((nby, nbx), bool)
    for bj in range(nby):
        y0 = wy0 + bj * blk - cy0
        for bi in range(nbx):
            x0 = wx0 + bi * blk - cx0
            if seed_img[y0:y0 + blk, x0:x0 + blk].any():
                acc[bj, bi] = True      # 种子块无条件接受
                continue
            m = valid[y0:y0 + blk, x0:x0 + blk]
            if int(m.sum()) < 0.25 * blk * blk:
                continue
            a = warpA[y0:y0 + blk, x0:x0 + blk][m].astype(np.float32)
            b = chBs[y0:y0 + blk, x0:x0 + blk][m].astype(np.float32)
            if a.std() < 4 or b.std() < 4:
                continue                 # 平坦块留给填洞
            a0, b0 = a - a.mean(), b - b.mean()
            d = float(np.sqrt((a0 * a0).sum() * (b0 * b0).sum()))
            pear = float((a0 * b0).sum() / d) if d > 1e-6 else 0.0
            if pear >= corr_thr:
                acc[bj, bi] = True
                continue
            ra = np.argsort(np.argsort(a)).astype(np.float64)
            rb = np.argsort(np.argsort(b)).astype(np.float64)
            ra -= ra.mean()
            rb -= rb.mean()
            dr = float(np.sqrt((ra * ra).sum() * (rb * rb).sum()))
            if dr > 1e-6 and float((ra * rb).sum() / dr) >= 0.85:
                acc[bj, bi] = True
    # 只留与种子连通的域
    n_lab, lab = cv2.connectedComponents(acc.astype(np.uint8), 8)
    keep_labs = set()
    for bj in range(nby):
        for bi in range(nbx):
            if acc[bj, bi] and lab[bj, bi] > 0:
                keep_labs.add(int(lab[bj, bi]))
    comp = np.isin(lab, list(keep_labs)).astype(np.uint8) if keep_labs \
        else acc.astype(np.uint8)
    # 填洞：内部平坦/无像素块计入（复制视野的黑底也是复制内容）
    padded = np.zeros((nby + 2, nbx + 2), np.uint8)
    padded[1:-1, 1:-1] = comp
    inv = (1 - padded).astype(np.uint8)
    ffmask = np.zeros((nby + 4, nbx + 4), np.uint8)
    cv2.floodFill(inv, ffmask, (0, 0), 0)
    filled = comp | (inv[1:-1, 1:-1] > 0)
    if not filled.any():
        return None
    up = cv2.resize(filled.astype(np.float32), (nbx * blk, nby * blk),
                    interpolation=cv2.INTER_NEAREST)
    canvas = np.zeros((hB, wB), np.uint8)
    canvas[wy0:wy0 + nby * blk, wx0:wx0 + nbx * blk] = (up * 255).astype(np.uint8)
    cnts, _ = cv2.findContours(canvas, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    cnt = max(cnts, key=cv2.contourArea).reshape(-1, 2).astype(np.float32)
    if len(cnt) < 3:
        return None
    cnt = cv2.approxPolyDP(cnt, 0.008 * cv2.arcLength(cnt, True), True).reshape(-1, 2)
    if len(cnt) < 3 or poly_area(cnt) < poly_area(seed_poly):
        return None
    return cnt


# ---------------------------------------------------------------- 整图自匹配（免分割模式）

def _imread_with_alpha(path: str | Path) -> tuple[np.ndarray | None, np.ndarray | None]:
    """读图并保留 alpha（透明区排除用）。返回 (BGR, alpha|None)。"""
    data = np.fromfile(str(path), dtype=np.uint8)
    return _imread_with_alpha_bytes(data)


def _imread_with_alpha_bytes(data: np.ndarray | bytes) -> tuple[np.ndarray | None, np.ndarray | None]:
    if isinstance(data, (bytes, bytearray)):
        data = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_UNCHANGED) if data.size else None
    if img is None:
        return None, None
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.dtype == np.uint16:
        img = (img >> 8).astype(np.uint8)
    if img.ndim == 3 and img.shape[2] == 4:
        return img[:, :, :3].copy(), img[:, :, 3]
    return img, None


def exclusion_mask(bgr: np.ndarray, alpha: np.ndarray | None = None) -> np.ndarray:
    """返回 keep 掩码（1=可参与匹配与验证）。排除三类区域：
    ① 画布底色（边带中位数 ±10，白底/黑底通吃）；② 透明像素（alpha≤8）；
    ③ 文字/小标记区块——非背景里的"小且薄"连通元件（字符/刻度/图例/短线条，
    面积小或填充率不高且外形尺寸小者），以及暗底上的近白中性色小字（水印/标尺），
    统一膨胀成块。大块内容（显微面板等填充率高的整块）不受影响。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    H, W = gray.shape
    valid = np.ones((H, W), bool) if alpha is None else (alpha > 8)
    band = 5
    bp = np.concatenate([gray[:band].ravel(), gray[-band:].ravel(),
                         gray[:, :band].ravel(), gray[:, -band:].ravel()])
    if alpha is not None:
        bv = np.concatenate([valid[:band].ravel(), valid[-band:].ravel(),
                             valid[:, :band].ravel(), valid[:, -band:].ravel()])
        bp = bp[bv] if bv.any() else bp
    bg = float(np.median(bp)) if bp.size else 128.0
    g32 = gray.astype(np.float32)
    nearbg = (np.abs(g32 - bg) <= 10) & valid
    nonbg = (valid & ~nearbg).astype(np.uint8)

    mH, mW = H, W
    a_thr = max(60.0, 0.0008 * W * H)
    d_thr = 0.05 * max(W, H)
    # 组件级规则全部向量化：逐组件 `lab==i` 的全图布尔比较是 O(组件数×像素数)，
    # 千级组件的千万像素图上要跑十几分钟；改为 stats 数组算条件 + LUT 一次 gather。
    # "max(dt)<8" 的逐组件距离变换最大值 → 只统计 dt≥8 的像素按标签计数（bincount），
    # 计数为 0 即该组件最大内切半径 < 8，与逐像素 max 判定完全等价。
    n, lab, stats, _ = cv2.connectedComponentsWithStats(nonbg, 8)
    x, y, w, h, a = (stats[1:, i].astype(np.float64) for i in range(5))
    fill = a / np.maximum(w * h, 1.0)
    long_side = np.maximum(w, h)
    cond_smallthin = (long_side < d_thr) & ((a < a_thr) | (fill < 0.5))
    # 中尺寸组件的笔画宽度判别：粗体大字（词级粘连、填充率高）逃得掉"小且薄"
    # 规则，但其笔画内切半径仍只有几个像素；同等外形尺寸的真实图像块（小插图/
    # 色块/凝胶条带）内切半径大得多。孤立细条（柱状图、刻度线）也在此被排除。
    s_thr = 0.25 * max(W, H)
    dt = cv2.distanceTransform(nonbg, cv2.DIST_L2, 5)
    big_cnt = np.bincount(lab.ravel()[dt.ravel() >= 8.0], minlength=n)
    cond_stroke = (long_side < s_thr) & (big_cnt[1:] == 0)
    lut = np.zeros(n, np.uint8)
    lut[1:][cond_smallthin | cond_stroke] = 1
    text = lut[lab]
    # 暗底白色水印/标尺文字：近白中性色的小元件
    b_, g_, r_ = (bgr[:, :, i].astype(np.int16) for i in range(3))
    mx = np.maximum(np.maximum(b_, g_), r_)
    mn = np.minimum(np.minimum(b_, g_), r_)
    whiteish = ((b_ > 180) & (g_ > 180) & (r_ > 180)
                & (mx - mn < 40) & valid).astype(np.uint8)
    n2, lab2, stats2, _ = cv2.connectedComponentsWithStats(whiteish, 8)
    w_thr = 0.0004 * W * H
    x2, y2, w2, h2, a2 = (stats2[1:, i].astype(np.float64) for i in range(5))
    fill2 = a2 / np.maximum(w2 * h2, 1.0)
    long2 = np.maximum(w2, h2)
    cond2_small = (long2 < 0.06 * max(W, H)) & ((a2 < w_thr) | (fill2 < 0.5))
    dt2 = cv2.distanceTransform(whiteish, cv2.DIST_L2, 5)
    big2 = np.bincount(lab2.ravel()[dt2.ravel() >= 8.0], minlength=n2)
    cond2_stroke = (long2 < s_thr) & (big2[1:] == 0)
    # 上下文豁免：水印/标尺文字浮在画布上（组件环带=膨胀15px 内多为底色）；
    # 亮场显微图里被密集暗斑切碎的亮组织小片（2-8px，图片5 红框区 96% 被
    # 误杀）环带内全是暗斑/组织内容、没有底色。候选组件环带底色占比 <0.5
    # → 不是浮在画布上的文字，豁免。暗底荧光的白色水印环带≈黑底 → 仍排除。
    cand2 = cond2_small | cond2_stroke
    if cand2.any():
        # 画布=与图像边缘连通的连片底色（参数无关）。视野内部 ≥245 的散点
        # 高光也是 nearbg，但从不贴边；按像素膨胀做环带会被散点涂满整区
        # （图片5 红框区 dilate 覆盖率 1.0 而真实 nearbg 仅 2%）。
        cn, clab = cv2.connectedComponents(nearbg.astype(np.uint8), 8)[:2]
        border_labels = set(np.unique(np.concatenate([
            clab[0, :], clab[-1, :], clab[:, 0], clab[:, -1]]))) - {0}
        canvas = np.isin(clab, list(border_labels)) if border_labels \
            else np.zeros_like(nearbg, bool)
        ring_near = cv2.dilate(canvas.astype(np.uint8),
                               cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (31, 31)))
        cnt2 = np.bincount(lab2.ravel(), minlength=n2)
        share = (np.bincount(lab2.ravel(), weights=ring_near.ravel(), minlength=n2)
                 / np.maximum(cnt2, 1))
        # 邻域对比条件（15px 窗 std，组件均值）：文字笔画切碎的白片
        # （黑字 vs 白底）邻域对比极高（合成 UI 实测 ~79）；亮场组织碎片
        # 的斑驳/斑点邻域对比中等（图片5 实测 ~34）。
        g15 = cv2.blur(g32, (15, 15))
        g15sq = cv2.blur(g32 * g32, (15, 15))
        lstd = np.sqrt(np.maximum(g15sq - g15 * g15, 0)).ravel()
        lmean = (np.bincount(lab2.ravel(), weights=lstd, minlength=n2)
                 / np.maximum(cnt2, 1))
        cand2 = cand2 & ((share[1:] >= 0.5) | (lmean[1:] >= 60.0))
    lut2 = np.zeros(n2, np.uint8)
    lut2[1:][cand2] = 1
    text |= lut2[lab2]
    text = cv2.dilate(text, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
    return ((valid & ~nearbg & (text == 0)).astype(np.uint8))


def best_channels(bgr: np.ndarray, top: int = 3) -> list[tuple[str, np.ndarray]]:
    """整图模式通道选择：gray/B/G/R 按拉普拉斯方差取前 top 个
    （跨通道配对可召回换色复制的副本，见 detect_whole）。
    top≥3：按方差取前 2 会整通道漏检信号所在通道——图片1 里 NeuN 绿信号
    被漏掉正是只取了 R、B；通道覆盖必须是 3。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    cands = [('gray', gray)] + [(c, bgr[:, :, i]) for i, c in enumerate('BGR')]
    scored = sorted(cands,
                    key=lambda t: -float(cv2.Laplacian(t[1].astype(np.float32),
                                                       cv2.CV_32F, ksize=3).std()))
    return scored[:top]


def _knn(deA: np.ndarray, deB: np.ndarray, k: int, use_cuda: bool):
    """A 每行在 B 中的前 k 近邻（L2² 距离升序）。返回 (idx[M,k], dist[M,k])。
    两条路径都是【精确 KNN】，输入相同则结果逐位确定：
    CUDA：torch 分块 cdist + topk；CPU：numpy 分块 GEMM (|a|²+|b|²−2ab) +
    argpartition + 稳定排序。此前 CPU 走 FLANN 近似 KD-tree——随机化构建 +
    checks=64 截断使召回逐次波动，DAPI 这类小真簇在高自相似点云里时隐时现
    （其真匹配被错误共识簇吸收），已废弃。
    CUDA 只在主进程使用（单持有者 + _GPU_LOCK 串行）；分块步长按空闲显存
    自适应，异常/不足时粘性回退 CPU——同一次运行内设备保持一致（确定性），
    且绝不把 CUDA 异常抛给调用方。"""
    global _GPU_OK
    k = min(k, len(deB))
    if use_cuda and _GPU_OK:
        try:
            import torch
            with _GPU_LOCK:
                a = torch.as_tensor(np.ascontiguousarray(deA), dtype=torch.float32,
                                    device='cuda')
                b = torch.as_tensor(np.ascontiguousarray(deB), dtype=torch.float32,
                                    device='cuda')
                M, N = a.shape[0], b.shape[0]
                idx = torch.empty(M, k, dtype=torch.long, device='cuda')
                dst = torch.empty(M, k, dtype=torch.float32, device='cuda')
                free, _total = torch.cuda.mem_get_info()
                # 每块距离矩阵 step×N×4B，cdist 工作区再算一份；只用空闲的 1/3
                step = int(free / 3.0 / max(N * 4 * 2, 1))
                if step < 128:
                    raise MemoryError(f"空闲显存不足以分块 ({free/1e9:.1f}GB, N={N})")
                step = min(4096, step)
                for s in range(0, M, step):
                    d = torch.cdist(a[s:s + step], b)
                    v, i = torch.topk(d, k, dim=1, largest=False)
                    idx[s:s + step] = i
                    dst[s:s + step] = v
                return idx.cpu().numpy(), dst.cpu().numpy()
        except Exception as e:  # noqa: BLE001  显存不足/驱动抖动：粘性回退
            _GPU_OK = False
            print(f"[设备] GPU KNN 不可用，本进程粘性回退 CPU（{type(e).__name__}）",
                  flush=True)
    a = np.ascontiguousarray(deA, dtype=np.float32)
    b = np.ascontiguousarray(deB, dtype=np.float32)
    b2 = (b * b).sum(axis=1)[np.newaxis, :]
    M = a.shape[0]
    idx = np.empty((M, k), np.int64)
    dst = np.empty((M, k), np.float32)
    step = 2048
    for s in range(0, M, step):
        ac = a[s:s + step]
        d2 = (ac * ac).sum(axis=1)[:, np.newaxis] + b2 - 2.0 * (ac @ b.T)
        np.maximum(d2, 0.0, out=d2)
        part = np.argpartition(d2, k - 1, axis=1)[:, :k]
        vals = np.take_along_axis(d2, part, axis=1)
        order = np.argsort(vals, axis=1, kind="stable")
        idx[s:s + step] = np.take_along_axis(part, order, axis=1)
        dst[s:s + step] = np.sqrt(np.take_along_axis(vals, order, axis=1))
    return idx, dst


def _cross_self_match(deA: np.ndarray, ptsA: np.ndarray,
                      deB: np.ndarray, ptsB: np.ndarray,
                      min_dist: float, topk: int = 3,
                      use_cuda: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A↔B 描述子互匹配。排除自身/近距候选（镜像变体里即"本位镜像孪生点"），
    每个查询点发射前 topk 个远距候选，各与下一候选做 Lowe 比值，最后做互惠
    校验（j 的远距 topk 候选里也要有 i）。
    - 排除必须在比值检验之前：孪生点距离≈0 且描述子相同，不先剔除会把真副本
      匹配的比值全部挤爆。
    - 发射 topk>1：高自相似整图（如大量相似核点的拼图）里真副本常排远距第 2
      位，只取第 1 会因"更相似的干扰点"而漏掉；两个候选近平手时发射第 2 名
      恰能救回真对（其与第 3 候选的比值小，而第 1/2 名互比≈1 被滤）。
    - 互惠校验：自相似点云（DAPI 核群）会批量产生"核 i↔邻近核 j'"的单向错配，
      它们几何上能凑出内点不少的错误单应簇、把真簇的匹配吞掉；错配几乎不会
      互惠，真副本双向互为最相似。返回 (ia, ib, ratio)。
    向量化（2026-09-29，与逐行版逐位一致——32MP 图 18 作业省 ~14s）：
    - 距离比较先升 float64（逐行版 float(np.hypot(f32)) 的比较语义）；
    - 比值 d0/max(d1,1e-6) 在 f64 域算、最终落 f32（同 Python float 路径）；
    - 输出按 (行, 候选位) 字典序——RANSAC 对点序敏感，lexsort 复原逐行序。"""
    kk = 4 + 2 * topk
    M, N = len(ptsA), len(ptsB)
    if M == 0 or N == 0:
        z2, zi = np.zeros(0, np.float32), np.zeros(0, np.int64)
        return zi, zi.copy(), z2
    idx_f, dst_f = _knn(deA, deB, kk, use_cuda)
    idx_r, dst_r = _knn(deB, deA, kk, use_cuda)
    # 正向：每行 min_dist 过滤后按列序取前 topk 个候选（cumsum 计位，
    # 与逐行版"过滤后子序列"等价）
    d_f = np.hypot(ptsB[idx_f][:, :, 0] - ptsA[:, None, 0],
                   ptsB[idx_f][:, :, 1] - ptsA[:, None, 1]).astype(np.float64)
    ok_f = d_f >= min_dist
    cnt_f = np.cumsum(ok_f, axis=1)
    col_f = {}
    for m in range(1, topk + 2):
        hit = ok_f & (cnt_f == m)
        col_f[m] = np.where(hit.any(axis=1), hit.argmax(axis=1), -1)
    # 反向：互惠集合矩阵 REV[j, t] = 反向行 j 的第 t+1 个过滤候选的 i 值
    d_r = np.hypot(ptsA[idx_r][:, :, 0] - ptsB[:, None, 0],
                   ptsA[idx_r][:, :, 1] - ptsB[:, None, 1]).astype(np.float64)
    ok_r = d_r >= min_dist
    cnt_r = np.cumsum(ok_r, axis=1)
    REV = np.full((N, topk), -1, np.int64)
    for m in range(1, topk + 1):
        hit = ok_r & (cnt_r == m)
        col = np.where(hit.any(axis=1), hit.argmax(axis=1), -1)
        valid = col >= 0
        REV[valid, m - 1] = idx_r[valid, col[valid]]
    # 逐 t 收集，再按 (行, t) 字典序复原逐行版输出顺序
    rows = np.arange(M)
    ia_l, ib_l, rt_l, tk_l = [], [], [], []
    for t in range(topk):
        c0, c1 = col_f[t + 1], col_f[t + 2]
        sel = rows[(c0 >= 0) & (c1 >= 0)]
        if sel.size == 0:
            continue
        cb = idx_f[sel, c0[sel]]
        member = (REV[cb] == sel[:, None]).any(axis=1)
        if not member.any():
            continue
        s = sel[member]
        d0 = dst_f[s, c0[s]].astype(np.float64)
        d1 = dst_f[s, c1[s]].astype(np.float64)
        ia_l.append(s)
        ib_l.append(cb[member])
        rt_l.append(d0 / np.maximum(d1, 1e-6))
        tk_l.append(np.full(s.size, t, np.int64))
    if not ia_l:
        z2, zi = np.zeros(0, np.float32), np.zeros(0, np.int64)
        return zi, zi.copy(), z2
    ia = np.concatenate(ia_l)
    ib = np.concatenate(ib_l)
    rt64 = np.concatenate(rt_l)
    tk = np.concatenate(tk_l)
    order = np.lexsort((tk, ia))
    return (ia[order].astype(np.int64), ib[order].astype(np.int64),
            rt64[order].astype(np.float32))


def _unscale_matrix(M: np.ndarray, k: float) -> np.ndarray:
    """把升采样坐标系下的变换折回原坐标（k=1/放大倍数，均匀缩放）：
    单应 = diag(k,k,1)·M·diag(1/k,1/k,1)；仿射线性部不变（S=sI 与任意
    线性部可交换）、平移分量 ×k。"""
    if M.shape == (3, 3):
        return np.diag([k, k, 1.0]) @ M @ np.diag([1.0 / k, 1.0 / k, 1.0])
    out = M.astype(np.float64).copy()
    out[:, 2] *= k
    return out


def _fold_mirror(M: np.ndarray, p2: np.ndarray, variant: str, W: int, H: int):
    """把翻转坐标系下的变换/点折叠回原图坐标（含反射）。"""
    if variant == 'mirror_h':
        F = np.float32([[-1, 0, W - 1], [0, 1, 0], [0, 0, 1]])
        p2 = p2.copy()
        p2[:, 0] = (W - 1) - p2[:, 0]
    else:
        F = np.float32([[1, 0, 0], [0, -1, H - 1], [0, 0, 1]])
        p2 = p2.copy()
        p2[:, 1] = (H - 1) - p2[:, 1]
    if M.shape == (3, 3):
        M = F @ M
    else:
        F2, f2 = F[:2, :2], F[:2, 2]
        M = np.hstack([F2 @ M[:, :2], (F2 @ M[:, 2] + f2).reshape(2, 1)])
    return M, p2


def _is_trivial(M: np.ndarray, p1: np.ndarray, p2: np.ndarray, diag: float) -> bool:
    """平凡自映射簇：近恒等变换（scale≈1、旋转≈0）且内点位移中位数很小——
    镜像变体里"整图与自己的镜像重合"的孪生簇会折叠成这种变换，非重复。"""
    lin = M[:2, :2]
    u, sv, vt = np.linalg.svd(lin)
    scale = float(np.sqrt(max(sv[0] * sv[1], 1e-12)))
    R = u @ vt
    rot = float(abs(np.arctan2(R[1, 0], R[0, 0])))
    disp = float(np.median(np.hypot(p2[:, 0] - p1[:, 0], p2[:, 1] - p1[:, 1])))
    return 0.96 < scale < 1.04 and rot < np.deg2rad(3.0) and disp < 0.015 * diag


def _extract_clusters(ia: np.ndarray, ib: np.ndarray, rt: np.ndarray,
                      ptsA: np.ndarray, ptsB: np.ndarray, shape: tuple,
                      W: int, H: int, variant: str, diag: float,
                      min_inliers: int, reproj: float = 3.0,
                      ladder=(0.75, 0.80, 0.85, 0.90, 0.92, 0.94),
                      max_clusters: int = 24) -> list[dict]:
    """比值阶梯由紧到松逐级召回（已过检验的簇内点不回收）；每级内迭代
    双模型 RANSAC 抽取多个几何簇，每簇=一对疑似重复区域。
    镜像变体在翻转坐标系内做 RANSAC（该坐标系下几何保向），簇验证通过后
    折叠回原图坐标再做平凡自映射检查。"""
    alive = np.ones(len(ia), bool)
    out = []
    for t in ladder:
        while len(out) < max_clusters:
            cand = np.where(alive & (rt < t))[0]
            if len(cand) < min_inliers:
                break
            best = _geometry_verify(ptsA[ia[cand]], ptsB[ib[cand]], shape, shape, reproj)
            if best is None or best['inliers'] < min_inliers:
                break
            inl = best['inlier_mask']
            sub = cand[inl]
            p1o = best['p1'][inl]
            p2o = best['p2'][inl]
            M = best['M']
            if variant != 'direct':
                M, p2o = _fold_mirror(M, p2o, variant, W, H)
            if _is_trivial(M, p1o, p2o, diag):
                alive[sub] = False     # 孪生簇：只清除，不记录
                continue
            out.append(dict(model=best['model'], M=M, p1=p1o, p2=p2o,
                            inliers=int(inl.sum()), ratio_thr=float(t),
                            ia=ia[sub].copy(), ib=ib[sub].copy()))
            alive[sub] = False
        if len(out) >= max_clusters:
            break
    return out


def _bbox_of(pts: np.ndarray) -> tuple[float, float, float, float]:
    return (float(pts[:, 0].min()), float(pts[:, 1].min()),
            float(pts[:, 0].max()), float(pts[:, 1].max()))


def _dedupe_clusters(clusters: list[dict], reproj: float = 3.0) -> list[dict]:
    """跨通道/跨比值级重复发现的同一对区域去重：内外点包围盒双向重叠
    （按较小者计）>0.6 **且变换一致**（一簇的内点对用另一簇的模型重投影，
    中位残差 < 2×reproj；互逆方向用逆变换）才算同一发现，保留内点多者。
    只查包围盒会把"同区域但不同几何假设"的簇合并掉——高自相似点云上
    错误单应与真单应常各有一票内点、覆盖同样两个区域，合并会把真簇
    连带吃掉（蓝框对案例），必须让 NCC 去裁决。"""
    def iou(a, b):
        x0, y0 = max(a[0], b[0]), max(a[1], b[1])
        x1, y1 = min(a[2], b[2]), min(a[3], b[3])
        if x1 <= x0 or y1 <= y0:
            return 0.0
        inter = (x1 - x0) * (y1 - y0)
        return inter / min((a[2] - a[0]) * (a[3] - a[1]),
                           (b[2] - b[0]) * (b[3] - b[1]))

    def median_res(M, p1, p2):
        return float(np.median(np.linalg.norm(transform_points(M, p1) - p2, axis=1)))

    kept = []
    for c in sorted(clusters, key=lambda c: -c['inliers']):
        ba, bb = _bbox_of(c['p1']), _bbox_of(c['p2'])
        Minv_c = invert_model(c['M'])
        dup = False
        for k in kept:
            ka, kb = _bbox_of(k['p1']), _bbox_of(k['p2'])
            if not ((iou(ba, ka) > 0.6 and iou(bb, kb) > 0.6)
                    or (iou(ba, kb) > 0.6 and iou(bb, ka) > 0.6)):
                continue
            r_same = median_res(k['M'], c['p1'], c['p2'])
            r_inv = (median_res(invert_model(k['M']), c['p1'], c['p2'])
                     if invert_model(k['M']) is not None else 1e9)
            if min(r_same, r_inv) < 2 * reproj:
                dup = True
                break
        if not dup:
            kept.append(c)
    return kept


def render_cross_overview(bgr: np.ndarray, results: list[dict], outdir: Path,
                          max_dim: int = 3000, max_lines: int = 160) -> list[dict]:
    """交叉重复总览图：所有 verified 簇画在同一张画布——每簇独立色相的
    源区/重复区多边形（半透明填充+描边+质心 Ck 标签）与抽样匹配连线；
    同一区域被 ≥2 个簇共享（空间重叠）处打白框 ×k 徽标，左上角给图例。
    返回交叉分组（写入 report.json 的 cross_reuse；bbox 为原图坐标）。"""
    verified = [p for p in results if p.get('verified')]
    if not verified:
        return []
    H, W = bgr.shape[:2]
    scale = min(1.0, float(max_dim) / max(H, W))
    canvas = (cv2.resize(bgr, (int(round(W * scale)), int(round(H * scale))),
                         interpolation=cv2.INTER_AREA) if scale < 1 else bgr.copy())

    def sp(poly):
        return (np.asarray(poly, np.float32) * scale).astype(np.int32)

    cols = [_hue_color(h) for h in np.linspace(0.0, 179.0, len(verified), endpoint=False)]
    boxes = []  # (簇号=report.json 原始 cluster 编号, [x0,y0,x1,y1] 缩放坐标)
    for p, c in zip(verified, cols):
        k = p['cluster']
        polyA, polyB = sp(p['dup_polygon_mapped_back']), sp(p['dup_polygon_in_image'])
        ov = canvas.copy()
        cv2.fillPoly(ov, [polyA], c)
        cv2.fillPoly(ov, [polyB], c)
        canvas = cv2.addWeighted(canvas, 0.75, ov, 0.25, 0)
        cv2.polylines(canvas, [polyA], True, c, 2, cv2.LINE_AA)
        cv2.polylines(canvas, [polyB], True, c, 2, cv2.LINE_AA)
        for poly in (polyA, polyB):
            x0, y0 = poly.reshape(-1, 2).min(axis=0)
            x1, y1 = poly.reshape(-1, 2).max(axis=0)
            boxes.append((k, [float(x0), float(y0), float(x1), float(y1)]))
        cx, cy = polyB.reshape(-1, 2).mean(axis=0)
        put_label(canvas, f"C{k}", (cx - 14, cy + 6), (255, 255, 255), 0.9)
        ms = p.get('matches_sample') or []
        if ms:
            step = max(1, len(ms) // max_lines)

            def _lines(ovl, _ms=ms[::step]):
                for m4 in _ms:
                    cv2.line(ovl, (int(m4[0] * scale), int(m4[1] * scale)),
                             (int(m4[2] * scale), int(m4[3] * scale)), c, 1, cv2.LINE_AA)
            canvas = blend_draw(canvas, _lines, 0.35)

    def iou_min(a, b):
        x0, y0 = max(a[0], b[0]), max(a[1], b[1])
        x1, y1 = min(a[2], b[2]), min(a[3], b[3])
        if x1 <= x0 or y1 <= y0:
            return 0.0
        return (x1 - x0) * (y1 - y0) / min((a[2] - a[0]) * (a[3] - a[1]),
                                           (b[2] - b[0]) * (b[3] - b[1]))

    # 共享区域：与 ≥2 个簇的区域空间重叠（链式归组）→ 白框徽标
    n = len(boxes)
    overlapped = [sorted({boxes[j][0] for j in range(n)
                          if boxes[j][0] != boxes[i][0] and iou_min(boxes[i][1], boxes[j][1]) > 0.3})
                  for i in range(n)]
    for i, cl in enumerate(overlapped):
        if not cl:
            continue
        x0, y0, x1, y1 = boxes[i][1]
        cv2.rectangle(canvas, (int(x0) - 4, int(y0) - 4), (int(x1) + 4, int(y1) + 4),
                      (255, 255, 255), 2, cv2.LINE_AA)
        put_label(canvas, f"x{len(cl) + 1}", (int(x0) - 4, int(y0) - 10), (0, 255, 255), 0.8)
    # 交叉分组（链式连通）
    groups, used = [], [False] * n
    for i in range(n):
        if used[i] or not overlapped[i]:
            continue
        grp, queue = [i], [i]
        used[i] = True
        while queue:
            t = queue.pop()
            for j in range(n):
                if not used[j] and iou_min(boxes[t][1], boxes[j][1]) > 0.3:
                    used[j] = True
                    grp.append(j)
                    queue.append(j)
        cl = sorted({boxes[t][0] for t in grp})
        if len(cl) >= 2:
            groups.append(dict(
                clusters=cl, n_regions=len(grp),
                bbox=[round(min(boxes[t][1][0] for t in grp) / scale, 1),
                      round(min(boxes[t][1][1] for t in grp) / scale, 1),
                      round(max(boxes[t][1][2] for t in grp) / scale, 1),
                      round(max(boxes[t][1][3] for t in grp) / scale, 1)]))
    # 图例
    y0 = 26
    for p, c in zip(verified, cols):
        k = p['cluster']
        cv2.rectangle(canvas, (10, y0 - 12), (26, y0 + 2), c, -1)
        put_label(canvas, f"C{k}: inliers={p['inliers']} NCC={p['structure_ncc']} "
                          f"{p['channel']}/{p['variant']}", (32, y0), (255, 255, 255), 0.65)
        y0 += 24
    imwrite_cn(outdir / "整图交叉重复总览.png", canvas)
    return groups


_JOB_SEED = 20260927
_POOL = None


def _match_kernel(payload):
    """图内自匹配的 CPU 路径内核（可在子进程运行）：匹配 + 迭代 RANSAC
    一体。KNN 是内存带宽型计算，单进程跑不满——纯 CPU 设备下整段进池
    并行（等价旧 _job_kernel 形态，确定性同源）；池内永不触碰 CUDA。
    GPU 设备走 _ransac_kernel（KNN 在主进程单持有者完成）。"""
    cv2.setRNGSeed(_JOB_SEED)
    (deA, ptsA, deB, ptsB, variant, shape, W_, H_, diag,
     min_dist, min_inliers) = payload
    ia, ib, rt = _cross_self_match(deA, ptsA, deB, ptsB, min_dist,
                                   use_cuda=False)
    return _extract_clusters(ia, ib, rt, ptsA, ptsB, shape, W_, H_,
                             variant, diag, min_inliers)


def _ransac_kernel(payload):
    """图内自匹配作业内核（可在子进程运行）：迭代 RANSAC 抽簇。
    KNN 已在主进程完成（GPU 单持有者——2026-09-29 教训：池子子进程各自
    建 CUDA 上下文并发 cdist 会打爆显存拖崩 WDDM 驱动；且描述子载荷
    数十 MB/作业，匹配三元组只有 MB 级）。开头重置 RNG 种子——作业结果
    只依赖输入与种子，与调度/进程无关，与原先"子进程内先 KNN 后抽簇"
    逐位等价。"""
    cv2.setRNGSeed(_JOB_SEED)
    (ia, ib, rt, ptsA, ptsB, variant, shape, W_, H_, diag,
     min_inliers) = payload
    return _extract_clusters(ia, ib, rt, ptsA, ptsB, shape, W_, H_,
                             variant, diag, min_inliers)


def _pool_init():
    # 子进程：限制 BLAS 线程避免 W×T 超订（子进程 import numpy 前由父进程
    # 设好的环境变量继承生效）；OpenCV 内部线程压 1（本进程只跑 RANSAC，
    # 永不触碰 CUDA——GPU 单持有者在主进程）
    cv2.setNumThreads(1)


def _pool_submit(payloads, kernel, force: bool = False):
    """把不变载荷作业交给模块级进程池（map 保序，线程安全）；小批量/失败
    回退串行（force=True 时单作业也进池——大对 KNN 这类分钟级作业串行
    等于白等）。池为模块级单例（引擎目录模式多次调用复用，免重复 spawn）。"""
    if (len(payloads) < 2 and not force) or _POOL_WORKERS < 2:
        return [kernel(p) for p in payloads]
    global _POOL
    if _POOL is None:
        # 子进程 numpy 线程数在 import 时由环境变量决定——此刻设置即可
        # （spawn 的子进程继承父进程当前环境）
        for var in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS',
                    'MKL_NUM_THREADS'):
            os.environ[var] = str(max(1, (os.cpu_count() or 4) // _POOL_WORKERS))
        ctx = multiprocessing.get_context('spawn')
        _POOL = ProcessPoolExecutor(max_workers=_POOL_WORKERS,
                                    mp_context=ctx, initializer=_pool_init)
    try:
        return list(_POOL.map(kernel, payloads))
    except (OSError, BrokenProcessPool, PermissionError) as e:
        print(f"[并行] 进程池不可用（{e}），回退串行")
        _POOL = None
        return [kernel(p) for p in payloads]


def dispatch_intra(payloads):
    """图内自匹配作业（_ransac_kernel）调度入口，供引擎调用。"""
    return _pool_submit(payloads, _ransac_kernel)


def dispatch_pair_restart(payloads):
    """图间 pair_clusters 重启作业（_pair_restart_kernel）调度入口。"""
    return _pool_submit(payloads, _pair_restart_kernel)


def detect_whole(image_path: Path, outdir: Path, min_inliers: int = 16,
                 verify: bool = True, make_views: bool = True,
                 device: str = 'auto', ncc_thr: float = 0.8,
                 mask: np.ndarray | None = None,
                 preloaded: tuple | None = None,
                 progress=None, disk_cache=None, cache_ns: str = "",
                 fkey: str | None = None) -> dict:
    """整图免分割检测：SIFT 自匹配 + 迭代 RANSAC 多簇抽取 + 结构像素 NCC。
    底色/透明/文字区块在特征提取与像素验证两层都被排除。
    mask：外部注入的扩展自然图像掩膜（bool，True=保留；阶段 3——引擎
    侧 cc_features.natural_mask 计算后传入，图表类/平坦区类别在此同样
    生效）；None 时内部计算基础掩膜（行为与历史一致）。
    device：'auto'（torch+CUDA 可用则 GPU 精确 KNN，否则 CPU numpy 精确 KNN）
    /'cpu'/'cuda'。GPU 只在本进程使用（单持有者）。
    preloaded：(bgr, alpha|None)——引擎侧像素缓存的解码结果，免去本函数
    再读一次盘（32MP PNG 解码一次 ~1-2s）；None 时自行读取。"""
    if preloaded is not None and preloaded[0] is not None:
        bgr, alpha = preloaded[0], preloaded[1]
    else:
        bgr, alpha = _imread_with_alpha(image_path)
    if bgr is None:
        raise SystemExit(f"无法读取图片: {image_path}")
    use_cuda = (device == 'cuda')
    if device == 'auto':
        try:
            import torch
            use_cuda = torch.cuda.is_available()
        except ImportError:
            use_cuda = False
    print(f"[设备] KNN 匹配: {'CUDA(torch cdist+topk, 精确 KNN, 主进程单持有)' if use_cuda else 'CPU(numpy GEMM, 精确 KNN)'}")
    H0, W0 = bgr.shape[:2]
    # 小图 2× 升采样（T26）：低分辨率图（<0.4MP，与 T25 证据下限同档边界）
    # 的小结构关键点不足——图片5 黄对（30×119px 窄条）孤立可匹配仅 10 内点、
    # 全局 <0.80 档 8 个；2× 后各对关键点 3-5×（85→431）。检测/验证全程在
    # 升采样坐标系进行，记录与可视化前统一折回原坐标（见 _unscale_matrix）。
    # ≥0.4MP 不变——既有基线资产全部在此之上，零回归。
    up = 2 if H0 * W0 < 400_000 else 1
    bgr0 = bgr.copy() if up > 1 else bgr
    if up > 1:
        bgr = cv2.resize(bgr, (W0 * up, H0 * up), interpolation=cv2.INTER_CUBIC)
        if alpha is not None:
            alpha = cv2.resize(alpha, (W0 * up, H0 * up),
                               interpolation=cv2.INTER_NEAREST)
        if mask is not None:
            mask = cv2.resize(mask.astype(np.uint8), (W0 * up, H0 * up),
                              interpolation=cv2.INTER_NEAREST)
    H, W = bgr.shape[:2]
    outdir.mkdir(parents=True, exist_ok=True)
    keep = exclusion_mask(bgr, alpha) if mask is None else mask.astype(bool)
    diag = float(np.hypot(W, H))
    min_dist = max(12.0, 0.010 * diag)
    print(f"[排除区] 底色/透明/文字区块已排除，可匹配像素占比 "
          f"{keep.mean() * 100:.1f}%（图幅 {W}x{H}）")
    if progress:
        progress(0.05, f"掩膜完成（可匹配 {keep.mean()*100:.0f}%）")

    chans = best_channels(bgr, top=3)

    # 9 连发检测并行（3 通道 × 3 变体）：detectAndCompute 释放 GIL 且互相
    # 独立（SIFT 无 RNG），线程结果与串行逐位一致。镜像变体必须原生检测
    # （T3）：OpenCV 金字塔下采样核非对称（半像素平移），翻转图 DoG 极值
    # ≠ 直检点的精确镜像——曾实测重映射方案位置重合仅 29%、方向角系统
    # 偏差 90°，镜像簇全部丢失。
    def _detect_variant(job):
        name, ch, variant, flipcode = job
        img = ch if flipcode is None else cv2.flip(ch, flipcode)
        km = keep if flipcode is None else cv2.flip(keep, flipcode)
        sift = cv2.SIFT_create(nfeatures=40000, contrastThreshold=0.008,
                               edgeThreshold=12)
        kp, de = sift.detectAndCompute(img, None)
        if de is None or len(kp) == 0:
            return name, variant, (np.zeros((0, 2), np.float32),
                                   np.zeros((0, 128), np.float32))
        sel = [i for i, k in enumerate(kp)
               if km[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
        return name, variant, (np.float32([kp[i].pt for i in sel]), de[sel])

    det_jobs = [(name, ch, variant, flip)
                for name, ch in chans
                for variant, flip in (('direct', None), ('mirror_h', 1),
                                      ('mirror_v', 0))]
    feats = None
    if disk_cache is not None and cache_ns and fkey:
        # 磁盘层（调参重跑秒级）：9 连发检测是确定性产物（同输入同输出，
        # 参数摘要含掩膜/SIFT/cv2 版本），与现场计算逐位一致
        d = disk_cache.load(fkey, "sift9", cache_ns)
        if d is not None:
            feats = {name: {v: (d[f"pts|{name}|{v}"], d[f"desc|{name}|{v}"])
                            for v in ("direct", "mirror_h", "mirror_v")}
                     for name, _ in chans}
    if feats is not None:
        print("[特征] 磁盘缓存命中（调参重跑免检测）")
    else:
        feats = {}
        for name, variant, pair in _thread_map(_detect_variant, det_jobs,
                                               _SIFT_THREADS):
            feats.setdefault(name, {})[variant] = pair
        if disk_cache is not None and cache_ns and fkey:
            arrays = {}
            for name in feats:
                for v, (p_, d_) in feats[name].items():
                    arrays[f"pts|{name}|{v}"] = p_
                    arrays[f"desc|{name}|{v}"] = d_
            disk_cache.save(fkey, "sift9", cache_ns, **arrays)
    for name, _ in chans:
        d = feats[name]
        print(f"[特征] 通道 {name}: direct={len(d['direct'][0])} "
              f"mirror_h={len(d['mirror_h'][0])} mirror_v={len(d['mirror_v'][0])} 点")
    if progress:
        nk = sum(len(feats[n][v][0]) for n in feats for v in feats[n])
        progress(0.30, f"SIFT 完成（{nk} 关键点）")

    shape = (H, W)
    names = list(feats)
    jobs = []          # (na, nb, variant) —— 每作业 = 双向精确 KNN + 迭代 RANSAC
    for i, na in enumerate(names):
        for nb in names[i:]:
            for variant in ('direct', 'mirror_h', 'mirror_v'):
                if len(feats[na]['direct'][0]) >= 16 and len(feats[nb][variant][0]) >= 16:
                    jobs.append((na, nb, variant))

    # KNN/RANSAC 双路径（确定性都有逐作业种子复位保证）：
    #   GPU —— KNN 在主进程完成（单持有者：池子子进程并发 CUDA 会打爆
    #     显存拖崩驱动，2026-09-29 教训），载荷从描述子（数十 MB/作业）
    #     瘦身为匹配三元组（MB 级），池只跑 CPU 的 _ransac_kernel；
    #   CPU —— KNN 是内存带宽型计算，单进程串行跑不满（32MP 图 18 作业
    #     实测 313s）；匹配+抽簇整段进池（_match_kernel，等价旧形态，
    #     池内永不触碰 CUDA），多进程并行吃满带宽。
    if use_cuda:
        match_results = []
        for na, nb, variant in jobs:
            ptsA, deA = feats[na]['direct']
            ptsB, deB = feats[nb][variant]
            match_results.append(_cross_self_match(deA, ptsA, deB, ptsB,
                                                   min_dist, use_cuda=True))
        payloads = [(ia, ib, rt, feats[j[0]]['direct'][0],
                     feats[j[1]][j[2]][0], j[2], shape, W, H, diag,
                     min_inliers)
                    for j, (ia, ib, rt) in zip(jobs, match_results)]
        # 进程池并行 + 每作业固定 RNG 种子：确定性靠"每个作业开头重置种子"
        # 保证——作业结果只依赖自身输入与种子，与调度/进程无关（此前线程池
        # 不可行：OpenCV RANSAC 用线程局部 RNG）。池为模块级单例（引擎目录
        # 模式多次 detect_whole 复用，免重复 spawn）。
        job_results = _pool_submit(payloads, _ransac_kernel)
    else:
        payloads = [(feats[j[0]]['direct'][1], feats[j[0]]['direct'][0],
                     feats[j[1]][j[2]][1], feats[j[1]][j[2]][0],
                     j[2], shape, W, H, diag, min_dist, min_inliers)
                    for j in jobs]
        job_results = _pool_submit(payloads, _match_kernel)
    if progress:
        progress(0.60, f"几何抽取完成（{sum(len(c) for c in job_results)} 簇）")
    raw = []
    for (na, nb, variant), cls in zip(jobs, job_results):
        for c in cls:
            c['channel'] = f'{na}->{nb}'
            c['variant'] = variant
        if cls:
            print(f"[匹配] {na}->{nb} / {variant}: "
                  + ', '.join(f"内点{c['inliers']}(ratio≤{c['ratio_thr']:.2f})" for c in cls))
        raw.extend(cls)
    clusters = _dedupe_clusters(raw)
    chan_img = dict(chans)
    results = []

    def verify_and_record(cid, c, keep_unverified=True):
        """单簇验证（多边形映射 + Pearson/Spearman 双闸）+ 记录与可视化。
        返回 (verified, record|None)——record 由调用方按簇序聚合（T32 验证
        并行化后线程内 append 会乱序，簇号即报告次序）。"""
        Minv = invert_model(c['M'])
        if Minv is None:
            return False, None
        hullA = cv2.convexHull(c['p1'].astype(np.float32)).reshape(-1, 2)
        hullB = cv2.convexHull(c['p2'].astype(np.float32)).reshape(-1, 2)
        polyB = clip_poly_rect(transform_points(c['M'], hullA), W, H)
        polyA = clip_poly_rect(transform_points(Minv, hullB), W, H)
        if polyA is None or polyB is None:
            return False, None
        na, nb = c['channel'].split('->')
        ncc = rank_ncc = None
        _mpx = 120 if up > 1 else None
        if verify:
            ncc, rank_ncc = structure_correlations(
                chan_img[na], chan_img[nb], c['M'], polyB, exclude=(keep == 0),
                min_px=_mpx)
        # 双闸：Pearson≥0.8（线性亮度/对比度差免疫）；Spearman≥0.85 且
        # Pearson≥0.5（任意单调色调差免疫，Pearson 下限防纯秩巧合）
        verified = ((ncc is not None and ncc >= ncc_thr)
                    or (rank_ncc is not None and rank_ncc >= ncc_thr + 0.05
                        and ncc is not None and ncc >= 0.5)
                    or (not verify))
        # 多通道复验（灵敏度增强）：几何簇在 A 通道找到，但该区域的实际
        # 荧光信号未必在原通道最强（如绿色染料的面板在 R 通道偶然匹配）。
        # 用同一变换 M 在三个同通道组合上重验、取最优——验证不应锁定在
        # "发现几何的通道"，且 NCC 评估成本极低。
        # 并行化：各组合的 structure_correlations 互相独立（无 RNG），
        # 并行计算后按原顺序串行择优——择优语义与串行版逐位一致
        # （better 判定依赖随更新演进的 ncc/rank_ncc，必须保序）。
        if verify and not verified:
            combos = [(cn, cm) for cn in ('B', 'G', 'R') for cm in ('B', 'G', 'R')
                      if cn in chan_img and cm in chan_img
                      and (cn, cm) != (na, nb)]
            combo_res = _thread_map(
                lambda cc: structure_correlations(
                    chan_img[cc[0]], chan_img[cc[1]], c['M'], polyB,
                    exclude=(keep == 0), min_px=_mpx),
                combos, _VERIFY_THREADS)
            for (cn, cm), (ncc2, rank2) in zip(combos, combo_res):
                if (ncc2 is None):
                    continue
                better = ((ncc is None)
                          or (ncc2 > (ncc or -1) + 0.02)
                          or (rank2 is not None and rank_ncc is not None
                              and rank2 > rank_ncc + 0.02))
                if better:
                    ncc, rank_ncc = ncc2, rank2
                    c['channel'] = f'{cn}->{cm}'
                    na, nb = cn, cm
            verified = ((ncc is not None and ncc >= ncc_thr)
                        or (rank_ncc is not None and rank_ncc >= ncc_thr + 0.05
                            and ncc is not None and ncc >= 0.5))
        if verified:
            # 区域增长：凸包 → 真实复制边界（面积单调不减，失败回退凸包）。
            # 双向 grow 互相独立（无 RNG），并行计算
            polyB_g, polyA_g = _thread_map(
                lambda t: grow_region(t[0], t[1], t[2], t[3], t[4]),
                [(chan_img[na], chan_img[nb], c['M'], polyB, keep),
                 (chan_img[nb], chan_img[na], Minv, polyA, keep)], 2)
            grown = polyB_g is not None or polyA_g is not None
            if polyB_g is not None:
                polyB = polyB_g
            if polyA_g is not None:
                polyA = polyA_g
        else:
            grown = False
        frac = poly_area(polyB) / (W * H)
        # T26：记录/可视化前折回原坐标（frac/内点数与坐标系无关）
        if up > 1:
            _k = 1.0 / up
            Mout = _unscale_matrix(np.asarray(c['M']), _k)
            polyA_out, polyB_out = polyA * _k, polyB * _k
            p1_out, p2_out = c['p1'] * _k, c['p2'] * _k
        else:
            Mout, polyA_out, polyB_out = c['M'], polyA, polyB
            p1_out, p2_out = c['p1'], c['p2']
        print(f"[簇{cid}] {c['channel']}/{c['variant']} 模型={c['model']} "
              f"内点={c['inliers']} ratio≤{c['ratio_thr']:.2f} "
              f"重复区={frac * 100:.1f}%图幅 "
              f"NCC={ncc if ncc is None else round(ncc, 3)}"
              f" rank={rank_ncc if rank_ncc is None else round(rank_ncc, 3)} verified={verified}")

        rec = None
        if keep_unverified or verified:
            rec = dict(
                cluster=cid, channel=c['channel'], variant=c['variant'], model=c['model'],
                matrix=np.asarray(Mout).tolist(), inliers=c['inliers'],
                ratio_threshold=c['ratio_thr'],
                dup_polygon_in_image=[[float(v) for v in p] for p in polyB_out],
                dup_polygon_mapped_back=[[float(v) for v in p] for p in polyA_out],
                dup_area_frac_of_image=round(frac, 4),
                region_grown=bool(grown),
                structure_ncc=None if ncc is None else round(ncc, 4),
                structure_rank_ncc=None if rank_ncc is None else round(rank_ncc, 4),
                verified=bool(verified))
            # 抽样内点对存档：交叉总览重绘连线、报告可复现
            _step = max(1, c['inliers'] // 300)
            rec['matches_sample'] = [
                [float(a[0]), float(a[1]), float(b[0]), float(b[1])]
                for a, b in zip(p1_out[::_step], p2_out[::_step])][:300]

        if make_views and verified:
            vis = bgr0.copy()
            vis = draw_matches(vis, p1_out, p2_out, (0, 0), (0, 0))
            put_label(vis, f"cluster{cid}  {c['channel']}/{c['variant']}  "
                           f"inliers={c['inliers']}"
                           + (f"  NCC={ncc:.3f}" if ncc is not None else ""), (10, 26))
            imwrite_cn(outdir / f"整图连线_簇{cid}.png", vis)

            reg = bgr0.copy()
            reg = draw_poly_filled(reg, polyA_out, (0, 0), (255, 0, 0), 0.18)
            reg = draw_poly_filled(reg, polyB_out, (0, 0), (0, 0, 255), 0.22)
            put_label(reg, f"dup region #{cid}  {frac * 100:.1f}% of image", (10, 26))
            imwrite_cn(outdir / f"整图重复区域_簇{cid}.png", reg)
        return verified, rec

    # 验证两阶段（T32）：阶段一按簇并行——验证段全程无 RNG（NCC/多通道
    # 复验/区域增长/渲染），簇间互不依赖，结果与串行逐位一致；阶段二的
    # "拒绝簇分裂复验"是验证流程中唯一消耗主线程 RNG 的环节（其 RANSAC
    # 无种子复位、依赖此前消耗序）——必须串行且按簇序执行，RNG 序列与
    # 旧版完全一致。记录按簇序聚合（主簇在前、分裂子簇随其父之后集中，
    # 与旧版的逐簇交错排列不同但内容一致）。
    done_v = [0]
    lock_v = threading.Lock()

    def _phase1(kc):
        k, c = kc
        out = verify_and_record(k, c)
        with lock_v:
            done_v[0] += 1
            if progress and len(clusters):
                progress(0.60 + 0.36 * done_v[0] / len(clusters),
                         f"簇验证 {done_v[0]}/{len(clusters)}")
        return out

    phase1 = _thread_map(_phase1, list(enumerate(clusters, 1)), _VERIFY_THREADS)
    for _ok, rec in phase1:
        if rec is not None:
            results.append(rec)

    next_id = len(clusters) + 1
    for k, (c, (ok, _rec)) in enumerate(zip(clusters, phase1), 1):
        if ok:
            continue
        if progress and len(clusters):
            progress(0.96 + 0.02 * k / len(clusters), f"分裂复验 {k}/{len(clusters)}")
        # 拒绝簇再分裂复验：一个簇可能把多行/多块的重复捆进同一个全局变换
        #——各行裁剪偏移的差异小于 RANSAC 容差（几何上仍是好内点），
        # 但足以把像素级相关拖下阈值。对内点沿主轴对半分、各自重拟合模型
        # 后复验（仅一层；镜像变体折叠后含反射、USAC 拒绝反射模型，跳过）。
        # 重跑 RANSAC 无效：父簇共识就是其匹配集的最大一致集，只会原样重现。
        if not verify or c['variant'] != 'direct' or c['inliers'] < 2 * min_inliers:
            continue
        p1s = c['p1'] - c['p1'].mean(axis=0)
        _, _, vt = np.linalg.svd(p1s, full_matrices=False)
        proj = p1s @ vt[0]
        order = np.argsort(proj)
        for half in (order[:len(order) // 2], order[len(order) // 2:]):
            if len(half) < min_inliers:
                continue
            best = _geometry_verify(c['p1'][half], c['p2'][half],
                                    (H, W), (H, W), 3.0)
            if best is None or best['inliers'] < min_inliers:
                continue
            m_ = best['inlier_mask']
            sc = dict(model=best['model'], M=best['M'],
                      p1=best['p1'][m_], p2=best['p2'][m_],
                      inliers=best['inliers'], ratio_thr=c['ratio_thr'])
            sc['channel'] = c['channel']
            sc['variant'] = c['variant']
            # 分裂子簇只记录通过验证的（避免报告里堆满父簇的翻版）
            _v, sub_rec = verify_and_record(next_id, sc, keep_unverified=False)
            if sub_rec is not None:
                results.append(sub_rec)
            next_id += 1

    cross = render_cross_overview(bgr0, results, outdir) if make_views else []
    for g in cross:
        print(f"[交叉] 区域组: 簇{g['clusters']} 共享 {g['n_regions']} 个区域 "
              f"bbox={g['bbox']}")

    report = dict(source=str(image_path), mode='whole-image self-match (no segmentation)',
                  image_size=[W0, H0],
                  exclusion='canvas background(white/black) + transparent(alpha) + text/small-mark blocks',
                  kept_px_frac=round(float(keep.mean()), 4),
                  channels=[n for n, _ in chans],
                  min_keypoint_distance=round(min_dist, 1),
                  pairs=results,
                  cross_reuse=cross,
                  method='SIFT self-match(excl. background/text/transparent)'
                         '+Lowe ratio ladder+iterative MAGSAC(homography/affine) clusters'
                         '+mirror variants+trivial-self rejection+spread check'
                         + ('+structure-pixel NCC verify' if verify else ''))
    (outdir / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                        encoding='utf-8')
    print(f"[输出] {outdir}")
    return report




def blend_draw(canvas: np.ndarray, draw_fn, alpha: float) -> np.ndarray:
    overlay = canvas.copy()
    draw_fn(overlay)
    return cv2.addWeighted(canvas, 1.0, overlay, alpha, 0.0)


def _hue_color(h: float) -> tuple[int, int, int]:
    bgr = cv2.cvtColor(np.array([[[float(h), 255, 255]]], np.uint8), cv2.COLOR_HSV2BGR)[0, 0]
    return int(bgr[0]), int(bgr[1]), int(bgr[2])


def draw_matches(canvas: np.ndarray, ptsA: np.ndarray, ptsB: np.ndarray,
                 offA: tuple[int, int], offB: tuple[int, int],
                 max_lines: int = 1200, line_alpha: float = 0.40) -> np.ndarray:
    """每对内点一个独立色相：点与线同色（同对同色才好逐对追认），
    邻近对的色相经随机置换拉开；线为半透明，点为高不透明度。"""
    ax, ay = offA
    bx, by = offB
    n = len(ptsA)
    step = max(1, int(np.ceil(n / max_lines)))
    idx = list(range(0, n, step))
    hues = np.linspace(0.0, 179.0, len(idx), endpoint=False)
    perm = np.random.default_rng(7).permutation(len(idx))
    cols = [_hue_color(h) for h in hues[perm]]

    def _lines(ov):
        for c, i in zip(cols, idx):
            p = (int(ax + ptsA[i][0]), int(ay + ptsA[i][1]))
            q = (int(bx + ptsB[i][0]), int(by + ptsB[i][1]))
            cv2.line(ov, p, q, c, 1, cv2.LINE_AA)
    out = blend_draw(canvas, _lines, line_alpha)

    def _points(ov):
        for c, i in zip(cols, idx):
            cv2.circle(ov, (int(ax + ptsA[i][0]), int(ay + ptsA[i][1])), 3, c, -1, cv2.LINE_AA)
            cv2.circle(ov, (int(bx + ptsB[i][0]), int(by + ptsB[i][1])), 3, c, -1, cv2.LINE_AA)
    return blend_draw(out, _points, 0.85)


def draw_poly_filled(canvas: np.ndarray, poly: np.ndarray, off: tuple[int, int],
                     color=(0, 0, 255), alpha=0.25):
    ox, oy = off
    shifted = (poly + np.array([ox, oy], np.float32)).astype(np.int32)

    def _draw(ov):
        cv2.fillPoly(ov, [shifted], color)
    out = blend_draw(canvas, _draw, alpha)
    cv2.polylines(out, [shifted], True, color, 2, cv2.LINE_AA)
    return out


def put_label(img: np.ndarray, text: str, org, color=(255, 255, 255), scale=0.7):
    # 注意：cv2 5.0 中 putText 的字距随 thickness 变化，描边层与填充层若用不同
    # thickness 会叠影错位——必须全部用同一 thickness，描边靠 ±1px 偏移实现。
    x, y = int(org[0]), int(org[1])
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        cv2.putText(img, text, (x + dx, y + dy), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (0, 0, 0), 1, cv2.LINE_AA)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)


# ---------------------------------------------------------------- 主流程

def detect_file(image_path: Path, outdir: Path, panels_override: list | None,
                min_inliers: int, verify: bool = True,
                make_views: bool = True, ncc_thr: float = 0.8) -> dict:
    bgr = imread_cn(image_path)
    if bgr is None:
        raise SystemExit(f"无法读取图片: {image_path}")
    H, W = bgr.shape[:2]
    outdir.mkdir(parents=True, exist_ok=True)

    panels = panels_override if panels_override else segment_panels(bgr)
    if len(panels) < 2:
        raise SystemExit("未分割出 ≥2 个面板；请用 --panels \"x,y,w,h;x,y,w,h\" 手工指定。")
    print(f"[面板分割] 检测到 {len(panels)} 个面板: {panels}")

    # 面板内部也可能叠加文字标签（如 "GFAP/DAPI"、比例尺），与整图模式共用
    # 同一套排除掩码（底色/透明/文字），否则 NCC 会被面板内文字拖低造成漏判。
    keep_full = exclusion_mask(bgr)

    crops = [bgr[y:y + h, x:x + w].copy() for (x, y, w, h) in panels]
    chans = [best_channel(c) for c in crops]

    results = []
    pair_views = []
    npair_cap = 20
    pairs_done = 0
    for i in range(len(panels)):
        for j in range(i + 1, len(panels)):
            if pairs_done >= npair_cap:
                break
            pairs_done += 1
            m = sift_match(chans[i], chans[j], min_inliers)
            if m is None:
                print(f"[P{i + 1}<->P{j + 1}] 无有效匹配簇")
                continue
            (x1, y1, w1, h1), (x2, y2, w2, h2) = panels[i], panels[j]
            cornersA = np.array([[0, 0], [w1, 0], [w1, h1], [0, h1]], np.float32)
            cornersB = np.array([[0, 0], [w2, 0], [w2, h2], [0, h2]], np.float32)
            mapAtoB = transform_points(m["M"], cornersA)
            Minv = invert_model(m["M"])
            polyB = clip_poly_rect(mapAtoB, w2, h2) if Minv is not None else None
            polyA = clip_poly_rect(transform_points(Minv, cornersB), w1, h1) if Minv is not None else None
            if polyA is None or polyB is None:
                print(f"[P{i + 1}<->P{j + 1}] 变换后无重叠区域，跳过")
                continue

            aA, aB = poly_area(polyA), poly_area(polyB)
            fracA, fracB = aA / (w1 * h1), aB / (w2 * h2)
            x2p, y2p, w2p, h2p = panels[j]
            exclB = (keep_full[y2p:y2p + h2p, x2p:x2p + w2p] == 0)
            ncc = rank_ncc = None
            if verify:
                ncc, rank_ncc = structure_correlations(
                    chans[i], chans[j], m["M"], polyB, exclude=exclB)
            verified = ((ncc is not None and ncc >= ncc_thr)
                        or (rank_ncc is not None and rank_ncc >= ncc_thr + 0.05
                            and ncc is not None and ncc >= 0.5)
                        or (not verify))
            if verified:
                # 区域增长：凸包 → 真实复制边界（限于面板帧内；面积单调不减）
                x1p, y1p, w1p, h1p = panels[i]
                exclA = (keep_full[y1p:y1p + h1p, x1p:x1p + w1p] == 0)
                polyB_g = grow_region(chans[i], chans[j], m["M"], polyB, ~exclB)
                Minv_p = invert_model(m["M"])
                polyA_g = (grow_region(chans[j], chans[i], Minv_p, polyA, ~exclA)
                           if Minv_p is not None else None)
                if polyB_g is not None:
                    polyB = polyB_g
                    aB = poly_area(polyB)
                    fracB = aB / (w2 * h2)
                if polyA_g is not None:
                    polyA = polyA_g
                    aA = poly_area(polyA)
                    fracA = aA / (w1 * h1)

            inl = m["inlier_mask"]
            ptsA = m["p1"][inl]
            ptsB = m["p2"][inl]
            print(f"[P{i + 1}<->P{j + 1}] 模型={m['model']}/{m['variant']} 内点={m['inliers']}/{m['raw']}"
                  f" ratio={m['ratio']:.2f} 重叠={fracA * 100:.1f}%/{fracB * 100:.1f}%"
                  f" NCC={ncc if ncc is None else round(ncc, 3)} verified={verified}")

            res = dict(panel1=i + 1, panel2=j + 1, panel1_box=panels[i], panel2_box=panels[j],
                       model=m["model"], variant=m["variant"], matrix=np.asarray(m["M"]).tolist(),
                       inliers=m["inliers"], raw_matches=m["raw"], ratio=m["ratio"],
                       overlap_polygon_in_panel1=[[float(v) for v in p] for p in polyA],
                       overlap_polygon_in_panel2=[[float(v) for v in p] for p in polyB],
                       overlap_frac_panel1=round(fracA, 4), overlap_frac_panel2=round(fracB, 4),
                       structure_ncc=None if ncc is None else round(ncc, 4),
                       structure_rank_ncc=None if rank_ncc is None else round(rank_ncc, 4),
                       verified=bool(verified))
            results.append(res)

            if make_views and verified:
                vis = bgr.copy()
                for k, (px, py, w_, h_) in enumerate(panels):
                    cv2.rectangle(vis, (px, py), (px + w_, py + h_), (180, 255, 180), 1, cv2.LINE_AA)
                    put_label(vis, f"P{k + 1}", (px + 6, py + 24), (180, 255, 180), 0.7)
                vis = draw_matches(vis, ptsA, ptsB, (x1, y1), (x2, y2))
                tag = f"P{i + 1}<->P{j + 1}  inliers={m['inliers']}"
                put_label(vis, tag, (10, 26))
                imwrite_cn(outdir / f"连线对应全图_P{i + 1}_P{j + 1}.png", vis)

                reg = bgr.copy()
                reg = draw_poly_filled(reg, polyA, (x1, y1), (0, 0, 255))
                reg = draw_poly_filled(reg, polyB, (x2, y2), (0, 0, 255))
                put_label(reg, f"overlap {fracA * 100:.1f}% / {fracB * 100:.1f}%", (10, 26))
                imwrite_cn(outdir / f"重叠区域高亮_P{i + 1}_P{j + 1}.png", reg)
                pair_views.append(res)

    report = dict(source=str(image_path), image_size=[W, H],
                  panels=panels, pairs=results,
                  method="SIFT(contrast=0.012)+Lowe ratio ladder+MAGSAC(affine/homography)"
                         "+mirror variants(h/v)+spread check"
                         + ("+structure-pixel NCC verify" if verify else ""))
    (outdir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    print(f"[输出] {outdir}")
    return report


# ---------------------------------------------------------------- 合成自检

def _make_texture(rng: np.random.Generator, w: int, h: int) -> np.ndarray:
    """平滑随机纹理（多倍频模糊噪声），模拟显微/自然图像的可匹配结构。"""
    acc = np.zeros((h, w), np.float32)
    for scale in (3, 7, 15, 31):
        noise = rng.random((max(4, h // scale), max(4, w // scale))).astype(np.float32)
        img = cv2.resize(noise, (w, h), interpolation=cv2.INTER_CUBIC)
        img = cv2.GaussianBlur(img, (0, 0), scale / 4)
        acc += img * (scale ** 0.5)
    acc -= acc.min()
    acc /= max(acc.max(), 1e-6)
    dots = (rng.random((h, w)) > 0.9995).astype(np.float32)
    dots = cv2.GaussianBlur(dots, (0, 0), 2.5)
    acc = np.clip(acc * 0.75 + dots * 0.6, 0, 1)
    return (acc * 255).astype(np.uint8)


def selftest(outdir: Path) -> bool:
    """五种合成情形都必须检出：平移 / 0.85x 缩放 / 水平镜像 / 变色 / 低对比度。"""
    outdir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(42)
    tex = _make_texture(rng, 900, 700)
    cropA = tex[60:520, 40:600].copy()                       # 460 高 x 560 宽

    def scaled(s: float) -> np.ndarray:
        big = tex[100:100 + int(460 / s) + 40, 60:60 + int(560 / s) + 40]
        rs = cv2.resize(big, (int(big.shape[1] * s), int(big.shape[0] * s)),
                        interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(rs[:460, :560], cv2.COLOR_GRAY2BGR)

    base = cv2.cvtColor(tex[180:640, 220:780], cv2.COLOR_GRAY2BGR).astype(np.float32)  # 与 cropA 约 50% 重叠
    cases = {
        "exact_shift": base.astype(np.uint8),
        "scaled_0.85": scaled(0.85),
        "mirror_h": cv2.flip(base.astype(np.uint8), 1),
        "recolor_blue2green": np.clip(base * np.array([0.25, 1.0, 0.55]), 0, 255).astype(np.uint8),
        "contrast_gain0.5": np.clip((base - 128.0) * 0.5 + 90.0, 0, 255).astype(np.uint8),
        # 非线性色调差：gamma 1.8 + 调暗 30%（Pearson 掉档、Spearman 应保持高位）
        "gamma1.8_dim0.7": np.clip(((base / 255.0) ** 1.8) * 0.7 * 255 + 6,
                                   0, 255).astype(np.uint8),
    }
    ok_all = True
    for name, cropB in cases.items():
        canvas = np.zeros((760, 1240, 3), np.uint8)
        canvas[80:540, 60:620] = cv2.cvtColor(cropA, cv2.COLOR_GRAY2BGR)
        canvas[160:620, 660:1220] = cropB  # 各用例的 cropB 已是 BGR
        cv2.putText(canvas, name, (500, 745), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 1)
        p = outdir / f"selftest_{name}.png"
        imwrite_cn(p, canvas)
        try:
            rep = detect_file(p, outdir / f"selftest_{name}", None, min_inliers=16)
            pair = rep["pairs"][0] if rep["pairs"] else None
            good = bool(pair and pair["verified"] and pair["inliers"] >= 16)
            if good and name == "mirror_h":
                good = pair.get("variant") == "mirror_h"
        except SystemExit as e:
            print(f"[自检] {name}: 失败（{e}）")
            good = False
        detail = f" variant={pair['variant']}" if good and pair else ""
        print(f"[自检-面板] {name}: {'PASS' if good else 'FAIL'}{detail}")
        ok_all &= good

    print("[自检] —— 整图免分割模式 ——")
    for name in cases:
        p = outdir / f"selftest_{name}.png"
        pair = None
        try:
            rep = detect_whole(p, outdir / f"selftest_{name}_whole", min_inliers=16,
                               make_views=False)
            pair = rep["pairs"][0] if rep["pairs"] else None
            good = bool(pair and pair["verified"] and pair["inliers"] >= 16)
            if good and name == "mirror_h":
                good = pair.get("variant") == "mirror_h"
        except SystemExit as e:
            print(f"[自检-whole] {name}: 失败（{e}）")
            good = False
        detail = f" variant={pair['variant']}" if good and pair else ""
        print(f"[自检-whole] {name}: {'PASS' if good else 'FAIL'}{detail}")
        ok_all &= good
    return ok_all


# ---------------------------------------------------------------- CLI

def main():
    multiprocessing.freeze_support()   # PyInstaller 打包下 spawn 子进程必需
    ap = argparse.ArgumentParser(description="图内重复（面板重复视野）检测")
    ap.add_argument("image", nargs="?", help="输入图片路径")
    ap.add_argument("--mode", choices=("whole", "panels"), default="whole",
                    help="whole=整图自匹配免分割（默认，自动避开底色/透明/文字区块）；"
                         "panels=先分割面板再两两比对")
    ap.add_argument("--outdir", default=None, help="输出目录（默认随模式命名）")
    ap.add_argument("--panels", default=None,
                    help='手工指定面板 "x,y,w,h;x,y,w,h"（覆盖自动分割，隐含 --mode panels）')
    ap.add_argument("--min-inliers", type=int, default=16)
    ap.add_argument("--ncc-thr", type=float, default=0.8,
                    help="像素验证 NCC 门槛（检出筛选，人为可调；rank 阈随动 +0.05）")
    ap.add_argument("--no-verify", action="store_true", help="跳过结构像素 NCC 确认")
    ap.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto",
                    help="KNN 匹配设备：auto=有 torch+CUDA 就用 GPU（精确 KNN），"
                         "否则 FLANN；cpu=强制 FLANN；cuda=强制 GPU（无则报错）")
    ap.add_argument("--selftest", action="store_true", help="运行合成图自检")
    ap.add_argument("--viz-only", action="store_true",
                    help="不重新检测：读取已有 report.json 重绘交叉重复总览图")
    args = ap.parse_args()

    if args.selftest:
        out = Path(args.outdir) if args.outdir else Path("selftest_out")
        ok = selftest(out)
        sys.exit(0 if ok else 1)
    if not args.image:
        ap.error("需要图片路径（或 --selftest）")

    image_path = Path(args.image)
    if args.viz_only:
        outdir = (Path(args.outdir) if args.outdir
                  else image_path.parent / f"{image_path.stem}_whole_result")
        report = json.loads((outdir / "report.json").read_text(encoding="utf-8"))
        bgr, _alpha = _imread_with_alpha(image_path)
        if bgr is None:
            raise SystemExit(f"无法读取图片: {image_path}")
        groups = render_cross_overview(bgr, report.get('pairs', []), outdir)
        for g in groups:
            print(f"[交叉] 区域组: 簇{g['clusters']} 共享 {g['n_regions']} 个区域 "
                  f"bbox={g['bbox']}")
        return
    mode = "panels" if args.panels else args.mode
    if mode == "whole":
        outdir = Path(args.outdir) if args.outdir else image_path.parent / f"{image_path.stem}_whole_result"
        if args.device == "cuda":
            try:
                import torch
                assert torch.cuda.is_available()
            except (ImportError, AssertionError):
                raise SystemExit("--device cuda 需要 torch 且 CUDA 可用")
        detect_whole(image_path, outdir, args.min_inliers,
                     verify=not args.no_verify, device=args.device,
                     ncc_thr=args.ncc_thr)
    else:
        outdir = Path(args.outdir) if args.outdir else image_path.parent / f"{image_path.stem}_dup_result"
        panels = parse_panels(args.panels) if args.panels else None
        detect_file(image_path, outdir, panels, args.min_inliers,
                    verify=not args.no_verify, ncc_thr=args.ncc_thr)


if __name__ == "__main__":
    main()
