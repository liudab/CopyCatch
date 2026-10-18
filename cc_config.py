#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 配置外置（ARCHITECTURE.md §7，迁移阶段 2）
====================================================
全部阈值离开代码：内置默认 ← TOML 配置文件 ← CLI/GUI 运行时覆盖。
- 读取：Python ≥3.11 标准库 tomllib（只读；写模板走 write_template）。
- 默认值 = 当前实测调优值（ALGORITHM.md §4 / §11），保证"无配置文件 =
  历史行为逐位一致"。
- 每次运行的生效值整体写入 results.json 的 config_snapshot（可复现）；
  原始分数永远保留，阈值只影响 verdict 判定。
GUI 的 NCC 阈值 / 最小内点控件以 CLI 覆盖形式注入（优先级最高），
与单批/库检索同源（阶段 1 已贯通）。
"""
from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path

# 默认值与 copycatch_db / copycatch_engine 的历史常量一一对应，勿随手改：
# 每个值背后有 ALGORITHM.md 的实测基线（改动前先读其 §5 陷阱清单）。
DEFAULTS = {
    "verify": {
        "ncc_thr": 0.8,          # 检出筛选门槛（三路径同源，GUI 可调）
        "rank_offset": 0.05,     # 秩相关通道相对 ncc_thr 的偏移
        "min_inliers": 16,       # 几何簇最小内点数
    },
    "features": {
        # 图间比对前置门 SIFT（sd.sift_match 内部自含检测与镜像调度）
        "sift_pair_nfeatures": 20000,
        "sift_pair_contrast": 0.012,
        "sift_pair_edge": 12,
        "min_pair_kp": 16,       # 少于此点数的图不参与图间验证
        # 入库/查询侧局部特征（掩膜过滤 + 按响应截断）
        "sift_index_nfeatures": 8000,
        "sift_index_contrast": 0.012,
        "sift_index_edge": 12,
        "min_index_kp": 4,       # 单通道少于此点不入库
        "index_channels": ["B", "G", "R"],
        "min_channel_std": 5.0,  # 方差过低的通道不参与
        "max_per_channel": 3000,  # 每图每通道入库描述子上限
    },
    "candidates": {
        "dhash_thr": 24,         # dHash 海明距预筛阈
        "full_pair_cap": 60,     # 超过则启用 dHash 预筛（暴力候选策略）
        "top_k": 8,              # 库检索 top-K
    },
    "db": {
        "cos_thr": 0.90,         # ANN 命中判为同一局部特征的余弦阈值
        "min_votes": 8,          # 低于此票数不进终验
        "ann_k": 24,             # 每分片 ANN 取近邻数
        "shard_max": 2_000_000,  # 每分片向量上限，超限自动开新分片
    },
    "mask": {
        # 掩膜扩展（迁移阶段 3）。分类语义：中性（底色/透明/平坦——不参与
        # 匹配但不算覆盖物）与覆盖物（文字/图表类）分开计量；
        # content_ratio = 自然/(自然+覆盖物)，防黑底荧光图误判低信息。
        "low_info_thr": 0.15,    # content_ratio 低于此 → 低信息图（只保留哈希/全局）
        "min_strong_px": 8000,   # 且强结构像素（|Laplacian|>strong_thr ∧ keep）低于此
        "strong_thr": 8.0,       # 强结构像素的 Laplacian 阈值
        "min_content_px": 10000,  # 内容区绝对像素下限（<此值同样判低信息）
        "flat_block": 16,        # 平坦块网格边长（下采样分析图上）
        "flat_std_thr": 2.0,     # 块内灰度标准差低于此 = 平坦（真平坦区
                                 # std≈0-1；3.0 会误吃弱纹理信号区，图片1
                                 # 曾因此丢一个 16 内点边缘簇）
        "line_min_frac": 0.25,   # 长直线：长度 ≥ 此比例 × 最大边
        "line_min_px": 120,      # 长直线绝对长度下限（原图坐标系）
        "line_band_px": 7,       # 直线排除带厚度（原图坐标系）
        "line_max_skew": 0.2,    # 只排除近水平/垂直线（|短边|/|长边| ≤ 此值，
                                 # tan≈11°）。斜向"长线"多为显微斑驳背景的
                                 # 边缘链被 Hough 缝合（图片5：斜线占线长 85%，
                                 # 误吃 44% 画面致重复区验证饿死）；发表图的
                                 # 轴线/表格线/面板框必轴对齐。旋转图的斜线
                                 # 由基础掩膜"孤立细条"组件规则兜底。
    },
    "perf": {
        # 性能与并行（2026-09-29）。GPU 铁律：torch CUDA 只在主引擎进程
        # 使用（单持有者 + 串行锁 + 显存自适应分块），进程池负载一律 CPU
        # ——多进程并发 CUDA 曾打爆显存拖崩 WDDM 驱动（重启级故障）。
        "workers": 0,           # RANSAC 进程池数；0=auto（min(12, cpu/2)）
        "threads": 0,           # 掩膜/抽图/取证/图间编排线程数；0=auto（min(8, cpu/2)）
        "device": "auto",       # KNN 设备 auto/cpu/cuda；CLI --device 优先于此
        "pixel_cache_mb": 2048,  # 像素 LRU（同图多次解码消除）
        "feat_cache_mb": 4096,   # 图间 SIFT 特征缓存（per-image，替代 per-pair 重复检测）
        "feat_disk_cache": True,  # 掩膜/SIFT 磁盘缓存（调参重跑秒级；键=媒体文件字节 sha×参数摘要）
        "disk_cache_mb": 8192,  # 磁盘缓存预算（LRU 淘汰）
        "cache_dir": "",        # 磁盘缓存目录；空 = ~/.copycatch/featcache
    },
}

_FLAT_ALIASES = ("ncc_thr", "min_inliers")   # 快照顶层别名（GUI 兼容）


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path=None, overrides: dict | None = None) -> dict:
    """默认值 ← 配置文件 ← overrides（CLI/GUI 显式值）。
    path 为 dict 时视为已加载的覆盖层（内部复用）。文件不存在/解析失败
    时报错退出——配置是用户明确指定的，静默回退会掩盖拼写错误。"""
    merged = copy.deepcopy(DEFAULTS)
    if isinstance(path, dict):
        merged = _deep_merge(merged, path)
    elif path:
        p = Path(path)
        if not p.is_file():
            raise SystemExit(f"配置文件不存在: {p}")
        try:
            with open(p, "rb") as f:
                user = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"配置文件解析失败 {p}: {e}")
        unknown = {k for k in user if k not in DEFAULTS}
        if unknown:
            raise SystemExit(f"配置文件含未知节 {sorted(unknown)}；"
                             f"可用节：{sorted(DEFAULTS)}（可用 --write-config 生成模板）")
        merged = _deep_merge(merged, user)
    return _deep_merge(merged, overrides or {})


def snapshot(cfg: dict, config_file=None) -> dict:
    """生效配置快照（JSON 安全）。顶层保留 ncc_thr / min_inliers 别名——
    GUI 的 rejected 提示直接读这两个键（schema v2 兼容）。"""
    snap = copy.deepcopy(cfg)
    snap["config_file"] = str(config_file) if config_file else "(内置默认)"
    for key in _FLAT_ALIASES:
        snap[key] = snap["verify"][key]
    return snap


def write_template(path) -> Path:
    """生成带注释的配置模板（只含标量/列表节，手工序列化足够）。"""
    def fmt(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, str):
            return json.dumps(v, ensure_ascii=False)
        if isinstance(v, list):
            return "[" + ", ".join(fmt(x) for x in v) + "]"
        return repr(v)

    comments = {
        "verify": "终验闸（三路径同源；GUI 控件以此处的值为默认并可运行时覆盖）",
        "features": "分层特征参数（局部特征强制吃自然图像掩膜）",
        "candidates": "候选生成（哈希/全局层只产候选，不做结论）",
        "db": "特征库（分片向量检索）",
        "mask": "自然图像掩膜与低信息图判定（中性背景与覆盖物分开计量）",
        "perf": "性能与并行（GPU 只在主进程使用；0=auto）",
    }
    key_comments = {
        "ncc_thr": "检出筛选门槛：Pearson ≥ 此值、或 rank ≥ 此值+rank_offset 且 Pearson ≥ 0.5",
        "rank_offset": "秩相关通道相对偏移（单调色调差免疫）",
        "min_inliers": "几何簇最小内点数；降低 = 更灵敏（噪声风险增加）",
        "max_per_channel": "每图每通道入库描述子上限（按响应排序截断）",
        "cos_thr": "ANN 余弦 ≥ 此值计为同一局部特征命中",
        "min_votes": "票数低于此值不进终验",
        "shard_max": "分片向量上限，超限自动开新分片（容量只受磁盘限制）",
        "dhash_thr": "全对超过 full_pair_cap 时，dHash 海明距 ≤ 此值才入候选池",
        "full_pair_cap": "候选对数超过此值才启用 dHash 预筛（小批量全对枚举更快）",
        "top_k": "库检索终验并报告的 top-K",
        "low_info_thr": "content_ratio=自然/(自然+覆盖物) 低于此值判低信息图（黑底荧光图不误判）",
        "min_content_px": "内容区绝对像素下限，低于此值同样判低信息",
        "line_min_frac": "规则长直线：长度 ≥ 此比例 × 最大边才排除（坐标轴/表格线/图框）",
        "workers": "RANSAC 进程池数（0=auto；GPU 永不进池子——多进程 CUDA 会打爆显存）",
        "threads": "掩膜/抽图/取证/图间编排线程数（0=auto）",
        "device": "KNN 设备 auto/cpu/cuda（CLI --device 优先）",
        "pixel_cache_mb": "像素缓存预算：同图在掩膜/特征/图间终验间复用解码结果",
        "feat_cache_mb": "图间 SIFT 特征缓存预算：同一张图参与多对终验只检测一次",
        "feat_disk_cache": "掩膜/SIFT 磁盘缓存：调参重跑直接命中（键=文件字节 sha×参数摘要）",
        "disk_cache_mb": "磁盘缓存预算（超限按最旧淘汰）",
        "cache_dir": "磁盘缓存目录（空=用户主目录 .copycatch/featcache）",
    }
    lines = ["# CopyCatch 配置模板（TOML）。删除不想覆盖的行 = 使用内置默认。"]
    for sec, keys in DEFAULTS.items():
        lines.append("")
        lines.append(f"[{sec}]  # {comments[sec]}")
        for k, v in keys.items():
            if k in key_comments:
                lines.append(f"# {key_comments[k]}")
            lines.append(f"{k} = {fmt(v)}")
    p = Path(path)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p
