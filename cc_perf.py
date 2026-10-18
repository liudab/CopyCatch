#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 性能基础设施（多线程 / GPU / 缓存）
================================================
进程内共享的运行时设施，供引擎 / 库 / 算法内核三方使用：

  device   —— 设备解析（auto/cpu/cuda → torch 可用性探测，进程内只探一次）
              + GPU 互斥锁（KNN 等 GPU 调用串行化：显存上限与调度确定性）
              + torch 预热（首次 CUDA 上下文 ~2-4s，一次性付清）
  pixels   —— 像素 LRU 缓存：同一张媒体 PNG 在 掩膜趟 / 特征趟 / 图内检测 /
              图间终验 / 库检索验证 被反复解码（32MP 图一次 ~0.5-1s），
              缓存按字节预算淘汰，命中直接返回 (bgr, alpha)
  map_lim  —— 有界线程映射：保持输入顺序（结果与调度无关），cv2/numpy
              重计算释放 GIL，是掩膜/抽图/取证/特征趟的并行底座

确定性契约（与 ALGORITHM.md 的"两跑一致"验收对应）：
  - 一切 RANSAC 保持两类位置之一：主线程串行（现状不变），或带逐作业
    种子复位的不变载荷进程池作业（sd._ransac_kernel 一族）。本模块的
    线程池只承载无 RNG 的计算（解码/掩膜/SIFT 检测/NCC/渲染）。
  - GPU 路径经 gpu_lock 串行：同一输入同一内核逐次确定（torch GEMM
    默认确定性）；跨设备（cuda vs cpu）不要求逐位一致，与既有约定同。

参数来自配置 [perf] 节（cc_config.DEFAULTS），缺省全 auto。
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np


# ---------------------------------------------------------------- 设备

_device_cache: dict[str, str] = {}
_device_lock = threading.Lock()
gpu_lock = threading.Lock()      # GPU 调用串行化（KNN 并发会叠显存）


def resolve_device(spec: str = "auto") -> str:
    """'auto' → 探测 torch+CUDA（进程内一次）；'cuda' 强制（不可用报错
    由调用方处理，这里回落 cpu 并标记）；'cpu' 恒 cpu。"""
    with _device_lock:
        if spec in _device_cache:
            return _device_cache[spec]
    dev = "cpu"
    if spec == "cuda":
        try:
            import torch
            assert torch.cuda.is_available()
            dev = "cuda"
        except (ImportError, AssertionError):
            dev = "cpu"
    elif spec == "auto":
        try:
            import torch
            if torch.cuda.is_available():
                dev = "cuda"
        except ImportError:
            pass
    with _device_lock:
        _device_cache[spec] = dev
    return dev


def use_cuda(spec: str = "auto") -> bool:
    return resolve_device(spec) == "cuda"


def warmup(spec: str = "auto"):
    """一次性付出 torch import + CUDA 上下文 + 首核编译的代价。"""
    if resolve_device(spec) != "cuda":
        return
    with gpu_lock:
        import torch
        a = torch.zeros(8, 8, device="cuda")
        (a @ a).sum().item()
        del a
        torch.cuda.synchronize()


# ---------------------------------------------------------------- 像素缓存

class PixelCache:
    """路径 → (bgr, alpha|None) 的 LRU，按解码后字节数设预算。
    线程安全。媒体副本是会话内稳定文件（写入后不再改动），缓存无需失效。"""

    def __init__(self, budget_bytes: int):
        self.budget = max(0, int(budget_bytes))
        self._lock = threading.Lock()
        self._d: OrderedDict[str, tuple] = OrderedDict()
        self._nbytes = 0
        self.hits = 0
        self.misses = 0

    def _size(self, item: tuple) -> int:
        bgr, alpha = item
        n = bgr.nbytes
        if alpha is not None:
            n += alpha.nbytes
        return int(n)

    def get(self, path) -> tuple | None:
        key = str(path)
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                self.hits += 1
                return self._d[key]
        self.misses += 1
        return None

    def put(self, path, item: tuple | None):
        if item is None or self.budget == 0:
            return
        key = str(path)
        n = self._size(item)
        if n > self.budget:
            return
        with self._lock:
            if key in self._d:
                self._nbytes -= self._size(self._d[key])
            self._d[key] = item
            self._nbytes += n
            self._d.move_to_end(key)
            while self._nbytes > self.budget and len(self._d) > 1:
                _, ev = self._d.popitem(last=False)
                self._nbytes -= self._size(ev)

    def stats(self) -> dict:
        with self._lock:
            return dict(entries=len(self._d), mb=round(self._nbytes / 1e6, 1),
                        hits=self.hits, misses=self.misses)


_pixels: PixelCache | None = None
_pixels_lock = threading.Lock()


def configure(pixel_cache_mb: int = 2048):
    global _pixels
    with _pixels_lock:
        _pixels = PixelCache(int(pixel_cache_mb) * 1_000_000)


def pixels(path) -> tuple | None:
    """带缓存的读图（保 alpha）。未配置时等价直读。"""
    import selfdup_detect as sd
    if _pixels is None:
        return sd._imread_with_alpha(path)
    hit = _pixels.get(path)
    if hit is not None:
        return hit
    item = sd._imread_with_alpha(path)
    _pixels.put(path, item)
    return item


# ---------------------------------------------------------------- 线程映射

def map_lim(fn, items, workers: int, chunk_hint: int = 1):
    """有界并行 map：结果顺序 == 输入顺序（与调度无关，确定性聚合的
    前提）。workers ≤ 1 或序列过短时退化为串行列表推导。"""
    items = list(items)
    if workers <= 1 or len(items) < 2:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


def auto_threads() -> int:
    """CPU 侧重线程数：物理核减半（超线程/大小核不增益），上限 8。
    SIFT/掩膜等 cv2 重负载在更多线程下互相争抢内存带宽。"""
    return max(1, min(8, (os.cpu_count() or 4) // 2))
