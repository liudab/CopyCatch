#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 磁盘特征缓存（调参重跑秒级，2026-09-30 T31）
======================================================
内容寻址的 npz 缓存：键 = 媒体文件字节 sha256 × 类别 × 参数摘要。
文件字节由引擎在 PNG 编码时顺手计算（cv2 编码确定性 → 重跑生成的媒体
副本逐字节相同 → 跨会话命中）；文件字节天然携带 alpha，像素哈希做不到。

语义红线：只缓存"同输入必同输出"的确定性产物（自然掩膜 / SIFT 检测）；
阈值判定、RANSAC、NCC 验证永不缓存。参数摘要包含 [mask]/SIFT 参数与
CACHE_VER——改参数即整体失效，不会串味。

工程细节：npz 原子写（临时文件 + os.replace）；预算超限时按 mtime 淘汰
最旧的缓存文件；所有缓存文件名由 sha256 派生且强制位于 root 之内。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from pathlib import Path

import numpy as np

# 缓存格式版本：掩膜/SIFT 语义变化时递增（旧文件全部失效）
CACHE_VER = "2026-09-30.1"

_HEX = set("0123456789abcdef")


def file_sha256(path) -> str:
    """文件字节 sha256（库侧导入/查询时一次性计算）。"""
    h = hashlib.sha256()
    with open(str(path), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class DiskFeatCache:
    """纯键值 npz 存取：fkey(64 位十六进制) × kind × ns → root 下的文件。"""

    def __init__(self, root, budget_bytes: int):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.budget = max(0, int(budget_bytes))
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @classmethod
    def open_default(cls, enabled: bool, budget_mb: int = 8192,
                     override_dir: str = "") -> "DiskFeatCache | None":
        if not enabled:
            return None
        root = (Path(override_dir) if override_dir
                else Path.home() / ".copycatch" / "featcache")
        return cls(root, int(budget_mb) * 1_000_000)

    def _target(self, fkey: str, kind: str, ns: str) -> Path | None:
        """键合法性（纯十六进制 64 位）+ 文件名派生 + root 包含性守卫。"""
        if len(fkey) != 64 or not set(fkey) <= _HEX:
            return None
        d = hashlib.sha256(f"{fkey}|{kind}|{ns}".encode(),
                           usedforsecurity=False).hexdigest()
        p = self.root / d[:2] / (d + ".npz")
        try:
            p.resolve().relative_to(self.root)
        except ValueError:
            return None
        return p

    def load(self, fkey: str, kind: str, ns: str) -> dict | None:
        p = self._target(fkey, kind, ns)
        if p is None or not p.is_file():
            self.misses += 1
            return None
        try:
            with np.load(p, allow_pickle=False) as z:
                data = {k: z[k] for k in z.files}
        except Exception:                       # noqa: BLE001  损坏即当 miss
            self.misses += 1
            return None
        self.hits += 1
        try:
            os.utime(p)                        # LRU 触碰（mtime）
        except OSError:
            pass
        return data

    def save(self, fkey: str, kind: str, ns: str, **arrays) -> None:
        if not arrays:
            return
        p = self._target(fkey, kind, ns)
        if p is None:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmpname = tempfile.mkstemp(suffix=".npz", dir=str(p.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                np.savez(fh, **arrays)
            os.replace(tmpname, str(p))
        except OSError:
            try:
                os.unlink(tmpname)
            except OSError:
                pass
            return
        self._evict()

    def _evict(self) -> None:
        """预算超限：按 mtime 淘汰最旧的缓存文件（只动 root 内的 .npz）。"""
        with self._lock:
            entries = []
            total = 0
            for sub in sorted(self.root.iterdir()):
                if not sub.is_dir() or len(sub.name) != 2 \
                        or not set(sub.name) <= _HEX:
                    continue
                for f in sub.iterdir():
                    if f.suffix != ".npz" or not f.is_file():
                        continue
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    entries.append((st.st_mtime, st.st_size, f))
                    total += st.st_size
            if total <= self.budget:
                return
            entries.sort()
            for _mt, sz, f in entries:
                if total <= self.budget:
                    break
                try:
                    f.unlink()
                    total -= sz
                except OSError:
                    pass

    def stats(self) -> dict:
        return dict(hits=self.hits, misses=self.misses)
