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
import sys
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


def put_pixels(path, item: tuple | None) -> None:
    """回填像素缓存：item=(bgr, alpha|None)。未 configure 时 no-op。

    供"内存里刚有解码结果/刚生成媒体副本"的调用方使用（P1-B 抽图趟）：
    媒体 PNG 由内存图无损编码而来，直接回填后，掩膜/特征/图内检测/取证
    各趟按同一路径取图时不再重复解码（32MP 媒体副本解码实测 ~0.31s/张）。
    与 pixels() 命中返回的语义一致；调用方不得在回填后原地修改 item。"""
    if _pixels is None or item is None:
        return
    _pixels.put(path, item)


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

# ---------------------------------------------------------------- 内存自适应档位
# 32MP 并发 SIFT 是内存峰值来源（8 线程 × cv2 默认 28 线程实测峰值 33GB，
# 已实测到 OpenCV 分配失败）。按物理/提交内存选档：16–32GB 机器自动降级；
# high 档与改动前完全一致（sift=auto、不调用 cv2.setNumThreads）。
# 档位表 profile -> (sift_threads, cv_threads)：sift None=auto，cv 0=不调用。
_MEM_PROFILES: dict[str, tuple[int | None, int]] = {
    "high": (None, 0),
    "mid": (4, 8),
    "low": (2, 8),
    "tiny": (2, 4),
}
_GB = float(1 << 30)


def _memory_status() -> dict | None:
    """物理/提交内存（GB），供 memory_profile 分档。

    Windows：GlobalMemoryStatusEx（ullTotalPageFile / ullAvailPageFile 即
    系统提交上限/可用提交——物理+页面文件）。
    macOS：sysctl hw.memsize + vm_stat（free/speculative/inactive/purgeable
    加 file-backed 页合计近似"可用"——inactive/file-backed 在压力下均可
    回收，只算 free 会严重低估；无提交上限概念，commit 档位用物理内存近似
    ——macOS 无页面文件，提交承诺与物理内存事实上同义）。
    其余平台 / 调用失败返回 None（由 memory_profile 退化处理）。
    不依赖 psutil（发行包不含第三方依赖）。"""
    if sys.platform == "darwin":
        try:
            import subprocess

            total = int(subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], text=True).strip())
            page = os.sysconf("SC_PAGE_SIZE")
            avail = 0
            for line in subprocess.check_output(
                    ["vm_stat"], text=True).splitlines():
                key, _, val = line.partition(":")
                if key.strip() in ("Pages free", "Pages speculative",
                                   "Pages inactive", "Pages purgeable",
                                   "File-backed pages"):
                    digits = "".join(ch for ch in val if ch.isdigit())
                    avail += int(digits or 0) * page
            return dict(
                total_phys_gb=round(total / _GB, 2),
                avail_phys_gb=round(avail / _GB, 2),
                total_commit_gb=round(total / _GB, 2),
                avail_commit_gb=round(avail / _GB, 2))
        except Exception:  # noqa: BLE001  sysctl/vm_stat 不可用时退化
            return None
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = _MemoryStatusEx()
        st.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None
        return dict(
            total_phys_gb=round(st.ullTotalPhys / _GB, 2),
            avail_phys_gb=round(st.ullAvailPhys / _GB, 2),
            total_commit_gb=round(st.ullTotalPageFile / _GB, 2),
            avail_commit_gb=round(st.ullAvailPageFile / _GB, 2))
    except Exception:  # noqa: BLE001  ctypes/API 不可用时退化
        return None


def _env_int(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


def memory_profile(profile: str = "auto") -> dict:
    """选择 SIFT/cv2 内存档位（P0：32MP 并发 SIFT 峰值 33GB 的自适应保护）。

    优先级：CC_MEM_PROFILE 环境变量 > profile 参数（=配置 perf.mem_profile）
    > 按内存自动判定。档位：
      high —— 总物理 ≥48GB 且可用提交 ≥18GB：sift=auto、cv2 默认（=改动前行为）
      mid  —— 可用提交 ≥22GB 或总物理 ≥32GB：sift=4、cv2=8
      low  —— 可用提交 ≥10GB：sift=2、cv2=8
      tiny —— 其余：sift=2、cv2=4
    测试覆盖：CC_SIFT_THREADS / CC_CV_THREADS 直接指定线程数（优先于档位表；
    high 档下 cv=0 表示不调用 setNumThreads，保持 OpenCV 默认）。
    返回 JSON 安全 dict，供 results.stats.mem_profile 记录与启动日志 emit。"""
    auto_sift = auto_threads()
    st = _memory_status()
    total_phys = st["total_phys_gb"] if st else None
    avail_phys = st["avail_phys_gb"] if st else None
    avail_commit = st["avail_commit_gb"] if st else None

    env_profile = (os.environ.get("CC_MEM_PROFILE") or "").strip().lower()
    cfg_profile = str(profile or "auto").strip().lower()
    if env_profile in _MEM_PROFILES:
        name, source = env_profile, "env"
        reason = f"环境变量 CC_MEM_PROFILE={env_profile} 强制"
    elif cfg_profile in _MEM_PROFILES:
        name, source = cfg_profile, "config"
        reason = f"配置 perf.mem_profile={cfg_profile} 强制"
    elif st is None:
        name, source = "high", "fallback"
        reason = "内存状态不可用，保持默认线程（high）"
    else:
        source = "auto"
        if total_phys >= 48 and avail_commit >= 18:
            name = "high"
            reason = f"总物理 {total_phys}GB≥48 且可用提交 {avail_commit}GB≥18"
        elif avail_commit >= 22 or total_phys >= 32:
            name = "mid"
            reason = f"可用提交 {avail_commit}GB≥22 或总物理 {total_phys}GB≥32"
        elif avail_commit >= 10:
            name = "low"
            reason = f"可用提交 {avail_commit}GB≥10"
        else:
            name = "tiny"
            reason = f"可用提交 {avail_commit}GB<10（极低内存）"

    sift_hint, cv_hint = _MEM_PROFILES[name]
    sift = auto_sift if sift_hint is None else sift_hint
    cv = cv_hint
    env_sift = _env_int("CC_SIFT_THREADS")
    if env_sift is not None:
        sift = max(1, env_sift)
        reason += f"；CC_SIFT_THREADS={sift}"
    env_cv = _env_int("CC_CV_THREADS")
    if env_cv is not None:
        cv = max(0, env_cv)
        reason += f"；CC_CV_THREADS={cv}"
    return dict(
        name=name, profile=name,
        sift_threads=int(sift), cv_threads=int(cv),
        auto_sift_threads=int(auto_sift),
        total_phys_gb=total_phys, avail_phys_gb=avail_phys,
        avail_commit_gb=avail_commit,
        source=source, reason=reason)
