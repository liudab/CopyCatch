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
    "intra": {
        # 图内同迁移簇合并（detect_whole 验证之后，2026-12-28）：已验证簇的
        # 源区↔源区、重复区↔重复区都物理重叠、且迁移一致的，并为一片。
        "merge_overlap": 0.05,   # 重叠判据：两对多边形交集各 ≥ 此比例 × 较小者面积
        "merge_resid_px": 6.0,   # 迁移一致：大簇模型解释小簇匹配点的中位残差上限（检测坐标系 px）
    },
    "features": {
        # 图间比对前置门 SIFT（sd.sift_match 内部自含检测与镜像调度）
        # sift_pair_nfeatures 已随之删除（唯一使用者 local_for_pair 是零引用死代码）
        "sift_pair_contrast": 0.012,
        "sift_pair_edge": 12,
        "min_pair_kp": 16,       # 少于此点数的图不参与图间验证（pair_gate 用）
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
        # 2026-11-24：dhash_thr / full_pair_cap 随 dHash 预筛一起删除（该预筛
        # 以固定 128 二值化，暗底图为全零哈希，实测 153 对里 147 对通过——
        # 既不省时间也不提供保护）。旧配置文件里残留这两个键不影响装载。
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
    "forensic": {
        # 取证：AI 生成证据三层（2026-12-28）。标识层与水印层确定性、离线；
        # 像素层只搭接口，模型放 models/<名>/manifest.json，不内置。
        "credentials": True,     # 标识层：C2PA 凭证验签、国标 AIGC 隐式标识、出图参数块、生成器名
        "watermark": True,       # 水印层：SDXL 系 48 位隐形水印（diffusers/Stability 默认）
        "watermark_deep": True,  # 未命中时做裁剪恢复搜索（偶数像素偏移的裁剪可救回；每图 ≤0.3s）
        "pixel_model": "",       # models/ 下的模型名；空 = 目录里只有一个时自动启用
        "pixel_thr": 0.5,        # 像素模型报告门槛（概率 ≥ 此值出 ai_model 标记；覆盖 manifest threshold）
        "pixel_thr_high": 0.9,   # 概率 ≥ 此值 → likely，否则 suspect（像素模型只作线索）
        "c2pa_trust_pem": "",    # 额外信任根证书（PEM 路径；企业自签 C2PA 用。空 = 只用内置信任锚）
    },
    "excel": {
        # 数据核查（Excel 数值痕迹检测，2026-12-28；设计见 docs/数据核查设计.md）。
        # 口径是"偏移参数"：一组数据在另一组基础上整体加/减固定常数，或沿行/列按
        # 固定步长漂移；不检测数据之间的计算关系（加减派生/仿射/三元组已删除）。
        "enabled": True,
        "formats": ["xlsx", "xlsm"],
        "csv": False,                    # .csv 无公式与格式信息，只跑数值层
        "min_n_relation": 5,             # 关系类最小样本（列对/行对）
        "min_n_stats": 20,               # 统计检验最小样本（末位/随机指纹）
        "min_n_drift": 4,                # 漂移最小点数（≥3 个等差）
        "tol_mode": "display",           # display | stored
        "arith_r2": 0.999,               # 近等差 R² 下限
        "suffix_k": 2,                   # 后缀位数
        "suffix_min_run": 3,             # 连续同后缀最小长度
        "suffix_over_baseline": 3.0,     # 相邻同后缀对数须超均匀基线倍数
        "frac_match_ratio": 0.8,         # 跨列小数尾数一致比例
        "frac_digits": 2,                # 小数尾数比较位数
        "digit_p": 0.001,                # 末位卡方显著性（BH 校正后）
        "digit_peak_ratio": 2.0,         # 主峰占比须 ≥ 期望(10%) × 此值
        "precision_modal_share": 0.95,   # 众数精度占比低于此 → 判列内不一致
        "total_check": True,             # 合计与明细一致性校验（可关）
        "max_findings_per_type": 20,     # 每类输出条数上限
        "fdr": 0.05,                     # BH-FDR（统计类检验用）
        "min_row_cols": 4,               # 行方向检查最少参与列
        "max_group_cols": 60,            # 同量纲组内两两比较的列数上限
        "max_rows": 20000,
        "max_cols": 500,
        # 语义白名单（降级用；多字词避免"率/净/差"单字过匹配）
        "gradient_headers": ["时间", "日期", "周", "天", "小时", "分钟", "浓度", "稀释",
                             "梯度", "剂量", "年龄", "波长", "转速", "体积", "标准", "标曲",
                             "时间点", "time", "date", "week", "day", "dose",
                             "concentration", "dilution", "serial", "gradient",
                             "standard", "volume", "age", "wavelength", "rpm"],
        "derived_headers": ["校正", "换算", "空白", "基线", "差值", "变化量", "变化率",
                            "增长率", "净重", "净值", "合计", "总计", "小计", "平均",
                            "均值", "比率", "比例", "归一化", "标准化", "Δ", "delta",
                            "diff", "baseline", "corrected", "converted", "adjusted",
                            "offset", "total", "sum", "mean", "ratio", "change",
                            "normalized"],
        "simulation_headers": ["模拟", "随机", "抽样", "分组", "蒙特卡洛", "仿真", "示例",
                               "模板", "simulat", "random", "sample", "monte",
                               "bootstrap", "allocat", "template", "demo"],
        # 物理常识精度规则："组1&组2=上限"；组内用 | 分隔备选词，全部组都要命中
        "plausibility_rules": [
            "体重&小鼠|大鼠|动物|活体|mouse|rat=1",
            "体长|身长|长度|height|length=1",
            "计数|数量|只数|count=0",
            "温度|temperature=1",
            "百分比|百分率|percent|%=2",
        ],
    },
    "perf": {
        # 性能与并行（2026-09-29）。GPU 铁律：torch CUDA 只在主引擎进程
        # 使用（单持有者 + 串行锁 + 显存自适应分块），进程池负载一律 CPU
        # ——多进程并发 CUDA 曾打爆显存拖崩 WDDM 驱动（重启级故障）。
        "workers": 0,           # RANSAC 进程池数；0=auto（min(12, cpu/2)）
        "threads": 0,           # SIFT/验证/掩膜等线程数；0=auto（见 mem_profile，high=min(8, cpu/2)）
        "device": "auto",       # KNN 设备 auto/cpu/cuda；CLI --device 优先于此
        "mem_profile": "auto",  # 内存自适应档位 auto/high/mid/low/tiny（按物理/提交内存选线程）
        "cv_threads": 0,        # OpenCV 内部线程数；0=auto（由 mem_profile 决定，high=保持默认）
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
        "intra": "图内复制检测后处理：同迁移簇合并（区域物理重叠且迁移方向/距离一致的已验证簇并为一片）",
        "features": "分层特征参数（局部特征强制吃自然图像掩膜）",
        "candidates": "候选生成（哈希/全局层只产候选，不做结论）",
        "db": "特征库（分片向量检索）",
        "mask": "自然图像掩膜与低信息图判定（中性背景与覆盖物分开计量）",
        "forensic": "取证：AI 生成证据三层（C2PA 凭证 / 国标 AIGC 标识 / SDXL 水印 / 像素模型接口），全程离线",
        "excel": "数据核查：Excel 数值痕迹（随机数/公式套用/偏移参数/末位与精度），口径只查偏移不查数据间计算关系",
        "perf": "性能与并行（GPU 只在主进程使用；0=auto）",
    }
    key_comments = {
        "ncc_thr": "检出筛选门槛：Pearson ≥ 此值、或 rank ≥ 此值+rank_offset 且 Pearson ≥ 0.5",
        "rank_offset": "秩相关通道相对偏移（单调色调差免疫）",
        "min_inliers": "几何簇最小内点数；降低 = 更灵敏（噪声风险增加）",
        "merge_overlap": "合并判据①物理重叠：源↔源、重复↔重复 两对多边形交集各 ≥ 此比例 × 较小者面积（两侧都要满足；≥1 = 关闭合并）",
        "merge_resid_px": "合并判据②迁移一致：内点多的一簇的模型解释另一簇匹配点的中位残差上限（检测坐标系 px，=2×RANSAC 容差；纯平移即方向与距离都一致）",
        "max_per_channel": "每图每通道入库描述子上限（按响应排序截断）",
        "cos_thr": "ANN 余弦 ≥ 此值计为同一局部特征命中",
        "min_votes": "票数低于此值不进终验",
        "shard_max": "分片向量上限，超限自动开新分片（容量只受磁盘限制）",
        "top_k": "库检索终验并报告的 top-K",
        "low_info_thr": "content_ratio=自然/(自然+覆盖物) 低于此值判低信息图（黑底荧光图不误判）",
        "min_content_px": "内容区绝对像素下限，低于此值同样判低信息",
        "line_min_frac": "规则长直线：长度 ≥ 此比例 × 最大边才排除（坐标轴/表格线/图框）",
        "workers": "RANSAC 进程池数（0=auto；GPU 永不进池子——多进程 CUDA 会打爆显存）",
        "threads": "SIFT/验证/掩膜等线程数（0=auto，由 mem_profile 决定；显式值优先）",
        "device": "KNN 设备 auto/cpu/cuda（CLI --device 优先）",
        "mem_profile": "内存自适应档位 auto/high/mid/low/tiny：high=总物理≥48GB且可用提交≥18GB（保持默认线程），其余档位自动降 SIFT/cv2 线程防 OOM",
        "cv_threads": "OpenCV 内部线程数（0=auto，由 mem_profile 决定；high 档保持 OpenCV 默认，即不调用 setNumThreads）",
        "pixel_cache_mb": "像素缓存预算：同图在掩膜/特征/图间终验间复用解码结果",
        "feat_cache_mb": "图间 SIFT 特征缓存预算：同一张图参与多对终验只检测一次",
        "feat_disk_cache": "掩膜/SIFT 磁盘缓存：调参重跑直接命中（键=文件字节 sha×参数摘要）",
        "disk_cache_mb": "磁盘缓存预算（超限按最旧淘汰）",
        "cache_dir": "磁盘缓存目录（空=用户主目录 .copycatch/featcache）",
        "credentials": "标识层：C2PA 凭证验签 + 国标 GB 45438 AIGC 隐式标识 + A1111/ComfyUI 参数块 + 生成器名（元数据类，裁剪重存会丢）",
        "watermark": "水印层：SDXL 系隐形水印检测（像素类，原图/JPEG 可靠，裁剪靠 deep 搜索）",
        "watermark_deep": "水印未命中时做裁剪恢复搜索：16 种亚块偏移 × 48 列块数 × 48 块偏移 × 1/2/3 倍缩放，误码 ≤4 判命中",
        "pixel_model": "像素模型名（models/<名>/manifest.json）；空 = 目录里只有一个时自动用，多个必须指定",
        "pixel_thr": "像素模型报告门槛：概率 ≥ 此值出 ai_model 标记（0–1）",
        "pixel_thr_high": "像素模型概率 ≥ 此值 → likely，否则 suspect（像素模型只作线索，不是结论）",
        "c2pa_trust_pem": "额外 C2PA 信任根证书 PEM 文件路径（企业自签凭证用；空=只用 SDK 内置信任锚）",
        "min_n_relation": "关系类（列对偏移/整行平移/尾数一致）最小样本；低于此不判",
        "min_n_stats": "统计类（末位数字/随机指纹）最小样本；低于此不做检验",
        "min_n_drift": "等差漂移最小点数（≥3 个连续等差）",
        "arith_r2": "近等差线性拟合 R² 下限（配合残差 ≤2×容差）",
        "suffix_k": "后缀位数（2 = 小数点后 2 位或整数末 2 位）",
        "suffix_min_run": "连续同后缀的最小长度",
        "suffix_over_baseline": "相邻同后缀对数须超过均匀基线的倍数（基线=10^-k×相邻对数）",
        "frac_match_ratio": "跨列小数尾数一致的行占比门槛",
        "frac_digits": "小数尾数比较位数",
        "digit_p": "末位数字卡方检验显著性（BH-FDR 校正后）",
        "digit_peak_ratio": "末位主峰占比须 ≥ 期望 10% × 此值",
        "precision_modal_share": "众数小数位占比低于此值 → 判列内精度不一致",
        "total_check": "合计/平均公式与自身引用范围的一致性校验（一致性校验，非派生检测）",
        "max_findings_per_type": "每类结论输出条数上限（按置信排序截断）",
        "min_row_cols": "行方向（整行平移）最少参与列数",
        "max_group_cols": "同量纲组内两两比较的列数上限（多重比较控制）",
        "max_rows": "单表分析行数上限（超出截断并在报告注明）",
        "max_cols": "单表分析列数上限",
        "gradient_headers": "设计梯度类表头（时间/浓度/稀释…）→ 漂移类结论降为 info",
        "derived_headers": "派生/校正类表头（校正/换算/空白/差值/合计…）→ 偏移类结论降为 info",
        "simulation_headers": "模拟/随机/抽样类表头 → 随机函数命中降为 info（按用途记录）",
        "plausibility_rules": "物理常识精度规则：'组1&组2=小数位上限'，组内用 | 分隔备选词，全部组都命中才算",
        "csv": ".csv 开关（无公式与格式信息，只跑数值层）",
        "formats": "参与数据核查的扩展名",
        "enabled": "数据核查总开关",
        "tol_mode": "容差口径：display=按显示小数位半个单位，stored=按底层值小数位",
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
