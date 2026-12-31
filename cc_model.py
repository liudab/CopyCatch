#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 统一数据模型（ARCHITECTURE.md §2，results schema v2）
================================================================
单批分析（session）与库检索（library）共用唯一的判定结构 MatchResult 与
资产结构；本模块只做纯数据 + 组装/序列化，不依赖 cv2/numpy，任何模块可
安全导入（selfdup_detect 算法内核除外——它保持自包含，不反向依赖这里）。

硬规则（ARCHITECTURE.md §0 三铁律的落点）：
- verdict.level 三态 verified | candidate | rejected。verified 只能出自
  局部特征 + 几何一致性的像素双闸（dual_gate，本模块唯一实现），或内容
  哈希逐字节身份（transform_type=identity，那是"身份"不是"相似性结论"）。
- 原始分数（ncc / rank_ncc / votes / global_score / inliers）一律保留
  原值；阈值只参与 verdict 判定，不得改写分数。
- 追溯：SideView.locator 必须能回答"这一侧来自哪个来源的哪个文件的哪个
  位置"；采集不到的字段为 None，不猜测。
"""
from __future__ import annotations

import time

SCHEMA_VERSION = "2.0"

VERIFIED = "verified"
CANDIDATE = "candidate"
REJECTED = "rejected"

# 双闸里 rank 通道的 Pearson 下限：防纯秩巧合（ALGORITHM.md §3.8-⑧）
_RANK_PEARSON_FLOOR = 0.5


# ---------------------------------------------------------------- 判定闸（唯一实现）

def dual_gate(ncc, rank_ncc, ncc_thr, rank_offset=0.05):
    """像素级双闸：Pearson ≥ ncc_thr，或 rank ≥ ncc_thr+rank_offset 且
    Pearson ≥ 0.5。返回 (level, reason)。三态（T28b）：
    verified —— 双闸通过；
    candidate —— 未过双闸但几何一致且像素相关中等（Pearson≥0.45 或
      rank≥0.5）：重渲染/重采样/缩放过的真实副本常落在此区间（图片3↔
      图片1 首次终验 0.51 即真实截取，对齐后 0.9998），埋掉会漏检——
      以"候选同源"呈现供人工复核，不冒充像素级结论；
    rejected —— 相关不足或结构像素不足。
    cross / library 路径的终验判定必须经此函数，与 selfdup_detect 图内闸
    语义一致（同阈值同结论）。"""
    if ncc is None:
        return REJECTED, ("结构像素不足（证据下限按图幅分档：≥0.4MP 为 300px，"
                          "小图 120px），几何一致但纹理不足，不给像素级结论")
    if ncc >= ncc_thr:
        return VERIFIED, f"Pearson NCC {ncc:.3f} ≥ {ncc_thr:.2f}（双闸通过）"
    if rank_ncc is not None and rank_ncc >= ncc_thr + rank_offset \
            and ncc >= _RANK_PEARSON_FLOOR:
        return VERIFIED, (f"秩相关 {rank_ncc:.3f} ≥ {ncc_thr + rank_offset:.2f}"
                          f"（单调色调差通道）且 Pearson {ncc:.3f} ≥ "
                          f"{_RANK_PEARSON_FLOOR}（双闸通过）")
    rank_txt = "None" if rank_ncc is None else f"{rank_ncc:.3f}"
    if ncc >= 0.45 or (rank_ncc is not None and rank_ncc >= 0.5):
        return CANDIDATE, (f"几何一致、像素相关中等（Pearson {ncc:.3f}，rank "
                           f"{rank_txt} < {ncc_thr + rank_offset:.2f}）——可能是"
                           f"重渲染/缩放/通道差异的副本，供人工复核")
    return REJECTED, (f"Pearson NCC {ncc:.3f} < {ncc_thr:.2f}，"
                      f"rank {rank_txt} < {ncc_thr + rank_offset:.2f}（双闸未过）")


def transform_type_of(model, variant):
    """(model, variant) → 统一变换类型。镜像折叠后的最终类型；md5=身份。"""
    if model in ("md5", "sha256", "identity"):
        return "identity"
    if variant == "mirror_h":
        return "mirror_h"
    if variant == "mirror_v":
        return "mirror_v"
    return "homography" if model == "homography" else "similarity"


# ---------------------------------------------------------------- 追溯与资产

def make_locator(file_path, file_kind, page=None, page_bbox=None,
                 media_name=None, byte_span=None, citation=None):
    """文档内位置（ProbeLocator）。字段采集不到即为 None——绝不猜。"""
    return dict(source_unit_id=None, file_path=str(file_path),
                file_kind=file_kind, page=page, page_bbox=page_bbox,
                media_name=media_name, byte_span=byte_span, citation=citation)


def asset_json(rec):
    """引擎抽图记录 → v2 资产条目。rec['md5'] 实为像素 SHA-256（历史键名）。"""
    a = dict(asset_id=rec["id"], name=rec["name"], path=rec["path"],
             width=rec["width"], height=rec["height"], sha256=rec.get("md5"),
             low_info=rec.get("low_info"), natural_ratio=rec.get("natural_ratio"),
             content_ratio=rec.get("content_ratio"),
             locator=rec.get("locator")
             or make_locator(rec.get("src_file", ""), rec.get("src_kind", "")))
    if rec.get("path_display_original"):
        a["path_original"] = rec["path_display_original"]
    # 兼容便捷字段（GUI 分组用；locator.* 为规范来源）
    a["src_file"] = a["locator"]["file_path"]
    a["src_kind"] = a["locator"]["file_kind"]
    return a


def make_side(asset_id=None, asset=None):
    """SideView：asset_id 指向本报告 assets[]（会话侧）；库内资产无会话
    asset_id，直接内联 asset 摘要（GUI 两种取法见 sideAsset()）。"""
    return dict(asset_id=asset_id, asset=asset)


# ---------------------------------------------------------------- MatchResult

def make_match(kind, side_a, side_b, *, model, variant, matrix, inliers,
               ncc=None, rank_ncc=None, votes=None, global_score=None,
               poly_a=None, poly_b=None, overlap_frac_a=None,
               overlap_frac_b=None, region_grown=None, matches_sample=None,
               same_file=None, self_hit=False, extra=None, result_id=None,
               ncc_thr=None, rank_offset=0.05,
               force_level=None, reason=None):
    """组装统一 MatchResult。verdict 由 dual_gate 计算（阈值已知时）或由
    调用方给定（图内路径沿用算法内部的判定，但 reason 仍按同一闸复算，
    保证阈值语义一致）。force_level/reason：调用方的非闸判定覆盖（如库
    检索的粗扫候选层——证据形态不在双闸覆盖内，显式降格为 candidate）。
    extra 存各 kind 的原始调试字段（cluster/channel
    等）——原始值一律保留。"""
    ttype = transform_type_of(model, variant)
    if force_level is not None:
        level = force_level
    elif ttype == "identity":
        level, reason = VERIFIED, "内容哈希逐字节相同（SHA-256 身份，非相似性推断）"
    elif ncc_thr is not None:
        level, reason = dual_gate(ncc, rank_ncc, ncc_thr, rank_offset)
    else:
        level, reason = None, None      # 调用方自给（图内算法路径）
    m = dict(result_id=result_id, kind=kind, side_a=side_a, side_b=side_b,
             same_file=same_file, self_hit=self_hit,
             geometry=dict(transform_type=ttype, model=model, variant=variant,
                           matrix=matrix, inliers=inliers, spread_ok=None),
             similarity=dict(ncc=ncc, rank_ncc=rank_ncc, votes=votes,
                             global_score=global_score),
             regions=dict(poly_a=poly_a, poly_b=poly_b,
                          overlap_frac_a=overlap_frac_a,
                          overlap_frac_b=overlap_frac_b,
                          region_grown=region_grown),
             verdict=dict(level=level, reason=reason),
             evidence=dict(matches_sample=matches_sample or [],
                           view_paths={}))
    if extra:
        m.update(extra)
    return m


def set_verdict(match, level, reason):
    match["verdict"] = dict(level=level, reason=reason)


def make_exact_match(kind, side_a, side_b, width_a, height_a,
                     width_b, height_b, same_file=None, self_hit=False,
                     result_id=None):
    """逐字节相同（内容哈希身份）：identity 变换、双侧整图区域框。
    这是身份判定，不受"全局特征不得单独作结论"约束（ARCHITECTURE §2.1）。"""
    def rect(w, h):
        return [[0, 0], [w, 0], [w, h], [0, h]]
    return make_match(kind, side_a, side_b, model="sha256", variant="direct",
                      matrix=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], inliers=0,
                      ncc=1.0, rank_ncc=1.0,
                      poly_a=rect(width_a, height_a), poly_b=rect(width_b, height_b),
                      overlap_frac_a=1.0, overlap_frac_b=1.0, same_file=same_file,
                      self_hit=self_hit, result_id=result_id)


def make_intra_match(asset_side, pair, ncc_thr, rank_offset=0.05,
                     result_id=None):
    """detect_whole 报告中的单簇 → MatchResult(kind=intra)。
    side_a=side_b=同一资产；poly_a=映射回源侧区域，poly_b=图内重复区。
    verified 标志沿用算法内部判定（多通道复验等已在其内完成），reason 按
    同一双闸对最终分数复算——同一阈值下两者必然一致。"""
    ncc, rank = pair.get("structure_ncc"), pair.get("structure_rank_ncc")
    level, reason = dual_gate(ncc, rank, ncc_thr, rank_offset)
    if not pair.get("verified") and level == VERIFIED:
        # 理论不可达（同一闸同一分）；防御：以算法判定为准
        level = REJECTED
        reason += "（算法内部未判 verified，防御性降级）"
    frac = pair.get("dup_area_frac_of_image")
    extra = dict(cluster=pair.get("cluster"), channel=pair.get("channel"))
    if pair.get("merged_from"):
        # 同迁移簇合并（selfdup_detect.merge_shift_clusters）：被并入成员明细
        extra["merged_from"] = pair["merged_from"]
    m = make_match(
        "intra", asset_side, asset_side, model=pair["model"],
        variant=pair["variant"], matrix=pair["matrix"], inliers=pair["inliers"],
        ncc=ncc, rank_ncc=rank, poly_a=pair.get("dup_polygon_mapped_back"),
        poly_b=pair.get("dup_polygon_in_image"),
        overlap_frac_a=frac, overlap_frac_b=frac,
        region_grown=pair.get("region_grown"),
        matches_sample=pair.get("matches_sample"),
        result_id=result_id,
        extra=extra)
    set_verdict(m, level, reason)
    return m


# ---------------------------------------------------------------- 报告封皮

def envelope(mode, input_path, config_snapshot, assets, matches,
             flags=None, stats=None, **extra_sections):
    """schema v2 报告封皮。config_snapshot 必须携带本次全部阈值（可复现）。"""
    env = dict(version=SCHEMA_VERSION, mode=mode, input=str(input_path),
               created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
               config_snapshot=config_snapshot,
               assets=assets, matches=matches,
               flags=flags or [], stats=stats or {})
    env.update(extra_sections)
    return env


def match_stats(matches, flags=None):
    """按 kind × level 汇总（报告 stats 与 GUI 徽标同源）。"""
    st = dict(total=len(matches), verified=0, candidate=0, rejected=0,
              exact=0)
    for m in matches:
        lv = (m.get("verdict") or {}).get("level")
        if lv in (VERIFIED, CANDIDATE, REJECTED):
            st[lv] += 1
        if m["geometry"]["transform_type"] == "identity":
            st["exact"] += 1
    if flags is not None:
        st["forensic_flagged"] = sum(1 for f in flags if f.get("suspicious"))
    return st
