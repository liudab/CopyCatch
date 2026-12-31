#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CopyCatch agent 报告生成器（stdlib-only）

把引擎产出的 ``results.json``（schema v2）转成两份产物：

* ``report.md``          —— 人可读核查报告（主交付）
* ``agent_summary.json`` —— 面向 agent 的精简摘要（省 token）

三条约束：

1. **只用标准库**：不 import numpy / cv2 / cc_*，所以在没有引擎依赖的机器上
   也能跑（skill 分发到别的机器时，桥与报告都不需要引擎的依赖）。
2. **只读 results.json**：绝不改写引擎输出。`perf_research/acceptance.py` 对
   results.json 的 matches/flags/assets 做规范化摘要比对，改一个字节基线就破。
3. **口径不越界**：报告固定带「局限与口径」章节——软件只提供证据与痕迹，
   不判定学术不端；数据核查只报痕迹；取证「没有标识 ≠ 不是 AI 生成」。

原始分数（ncc / rank_ncc / votes / inliers 等）一律原样保留，阈值只出现在
判定理由里，不回写分数。

单独使用::

    python cc_report.py <results.json> [--out report.md] [--summary out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

SCHEMA = "copycatch-agent-summary/1"

# ---------------------------------------------------------------- 语义标签

VERDICT_LABEL = {
    "verified": "已验证（像素级双闸通过）",
    "candidate": "候选（几何一致，未过像素双闸，需人工复核）",
    "rejected": "未过闸",
}
KIND_LABEL = {
    "intra": "图内重复",
    "cross": "图间相似",
    "library": "特征库命中",
}
TRANSFORM_LABEL = {
    "identity": "逐字节相同（内容哈希身份，不是相似性结论）",
    "similarity": "相似变换（平移/旋转/等比缩放）",
    "homography": "单应变换（透视/非等比缩放）",
    "mirror_h": "水平镜像",
    "mirror_v": "垂直镜像",
}
AI_LEVEL_LABEL = {
    "confirmed": "已确认",
    "declared": "自带标识",
    "likely": "疑似",
    "suspect": "可疑",
    "none": "无标识",
}
# 数据核查级别（cc_excel_forensics）：强 → 弱
EXCEL_LEVELS = ["强证据", "中置信", "弱线索", "info"]

# 图内叠加图（selfdup_detect --viz-only 重绘的产物名）
OVERVIEW_NAME = "整图交叉重复总览.png"

# ---------------------------------------------------------------- 固定口径

LIMITS = [
    "本报告提供的是**证据与痕迹**，不构成对学术不端/造假的判定。是否构成不端，"
    "须由作者、期刊或机构按各自流程复核认定。",
    "判定三态：`verified` = 像素级双闸通过（Pearson NCC ≥ 阈值，或秩相关通道过闸）；"
    "`candidate` = 几何一致但像素相关中等，可能是重渲染/缩放/通道差异的副本，"
    "**必须人工复核**；`rejected` = 未过闸。",
    "检测依赖局部特征与几何一致性：低信息图（图表/纯文本等无局部纹理的内容）会被跳过；"
    "极小重叠、强缩放或重渲染的副本可能漏检。**未检出不等于证明无误。**",
    "取证标识层（C2PA 内容凭证 / 国标 GB 45438 AIGC 隐式标识 / 出图参数块）在裁剪、"
    "重存、重新编码后会丢失——**没有标识 ≠ 不是 AI 生成**。",
    "SDXL 系隐形水印对任意比例缩放、旋转、JPEG 4:2:0 色度抽样敏感，命中说明强，"
    "未命中不能反证；不覆盖 SynthID 与各厂商私有水印。",
    "像素层 AI 鉴定是可插拔接口，**模型权重不随软件分发**；未放置 "
    "`models/<名>/manifest.json` 与 `.onnx` 时该层不参与结论。",
    "C2PA 校验全程离线（不拉远程清单、不查 OCSP、不联网）。`未受信` 不等于伪造，"
    "只说明签名链不在本机信任锚内。",
    "数据核查只报**痕迹**（偏移参数、随机数/公式套用、末位与精度），"
    "**不检测数据之间的计算关系**（口径如此）；痕迹 ≠ 造假。",
    "可复现性：同一设备同一路径重复运行逐位一致；GPU 与 CPU 路径在恰好压线的边界簇上"
    "结果可能不同（已知未修问题），本桥默认走 CPU。",
    "全程离线，未上传任何文件。报告与摘要含本地绝对路径与文件哈希，对外分发前请自行脱敏。",
]


class ReportError(Exception):
    """results.json 缺失/不可解析/结构不可用。"""


# ---------------------------------------------------------------- 小工具

def _get(d, key, default=None):
    return d.get(key, default) if isinstance(d, dict) else default


def _num(v, nd=4):
    """数值原样格式化；None/非数值 → '—'。不四舍五入到阈值语义。"""
    if v is None or isinstance(v, bool):
        return "—"
    if isinstance(v, (int, float)):
        return f"{v:.{nd}f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
    return str(v)


def _pct(v):
    if v is None or not isinstance(v, (int, float)) or isinstance(v, bool):
        return "—"
    return f"{v * 100:.1f}%"


def _cell(text, limit=160):
    """Markdown 表格单元格：去换行、转义竖线、截断。"""
    s = "" if text is None else str(text)
    s = s.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def _md_table(headers, rows):
    if not rows:
        return "_（无）_"
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(_cell(c) for c in r) + " |")
    return "\n".join(out)


def _abs(path, outdir):
    """把 results 里的路径规范成绝对路径（引擎写绝对路径，这里只兜底）。"""
    if not path:
        return None
    p = str(path)
    if os.path.isabs(p):
        return p
    return os.path.join(outdir, p) if outdir else os.path.abspath(p)


def _exists(path):
    return bool(path) and os.path.exists(path)


def _short(path, keep=3):
    """路径展示：保留盘符/根 + 末 keep 段，避免表格被长路径撑爆。"""
    if not path:
        return "—"
    p = str(path).replace("\\", "/")
    parts = [x for x in p.split("/") if x]
    if len(parts) <= keep + 1:
        return p
    head = parts[0] if ":" in parts[0] or parts[0] == "" else parts[0]
    return f"{head}/…/" + "/".join(parts[-keep:])


# ---------------------------------------------------------------- 资产 / 侧

def _asset_desc(side, assets, outdir):
    """MatchResult 的一侧 → 可读描述。会话侧走 asset_id，库命中侧走内联 asset。"""
    side = side if isinstance(side, dict) else {}
    a = None
    aid = side.get("asset_id")
    if aid is not None:
        a = assets.get(aid)
    if a is None:
        a = side.get("asset")
    if not isinstance(a, dict):
        return {"asset_id": aid, "name": None, "file": None, "file_kind": None,
                "page": None, "media_name": None, "media_path": None,
                "sha256": None, "width": None, "height": None, "low_info": None}
    loc = a.get("locator") or {}
    return {
        "asset_id": a.get("asset_id", aid),
        "name": a.get("name"),
        "file": _abs(loc.get("file_path") or a.get("src_file") or a.get("path_original"), outdir),
        "file_kind": loc.get("file_kind") or a.get("src_kind"),
        "page": loc.get("page"),
        "media_name": loc.get("media_name"),
        "media_path": _abs(a.get("path"), outdir),
        "sha256": a.get("sha256"),
        "width": a.get("width"),
        "height": a.get("height"),
        "low_info": a.get("low_info"),
    }


def _side_label(d):
    """一侧的一句话描述：文件名 + 文档内定位。"""
    if not d or not d.get("name") and not d.get("file"):
        return "（未知来源）"
    bits = [str(d.get("name") or os.path.basename(str(d.get("file") or "")) or "（未命名）")]
    if d.get("page") is not None:
        bits.append(f"第 {d['page']} 页")
    if d.get("media_name"):
        bits.append(f"内嵌件 {d['media_name']}")
    if d.get("file_kind") and d.get("file_kind") != "image":
        bits.append(f"来源类型 {d['file_kind']}")
    return " · ".join(bits)


# ---------------------------------------------------------------- 采集

def _collect_findings(results, assets, outdir):
    """matches[] → findings（verified + candidate）与 rejected 概要。"""
    findings, rejected = [], []
    for m in results.get("matches") or []:
        if not isinstance(m, dict):
            continue
        geo = m.get("geometry") or {}
        sim = m.get("similarity") or {}
        reg = m.get("regions") or {}
        ver = m.get("verdict") or {}
        level = ver.get("level") or "rejected"
        kind = m.get("kind") or "cross"
        a = _asset_desc(m.get("side_a"), assets, outdir)
        b = _asset_desc(m.get("side_b"), assets, outdir)
        tt = geo.get("transform_type")
        item = {
            "id": m.get("result_id"),
            "kind": kind,
            "kind_label": KIND_LABEL.get(kind, kind),
            "level": level,
            "level_label": VERDICT_LABEL.get(level, level),
            "reason": ver.get("reason"),
            "a": a, "b": b,
            "same_asset": (a.get("asset_id") is not None
                           and a.get("asset_id") == b.get("asset_id")),
            "same_file": m.get("same_file"),
            "self_hit": m.get("self_hit"),
            "transform": tt,
            "transform_label": TRANSFORM_LABEL.get(tt, tt or "—"),
            "model": geo.get("model"),
            "variant": geo.get("variant"),
            "inliers": geo.get("inliers"),
            "ncc": sim.get("ncc"),
            "rank_ncc": sim.get("rank_ncc"),
            "votes": sim.get("votes"),
            "global_score": sim.get("global_score"),
            "overlap_frac_a": reg.get("overlap_frac_a"),
            "overlap_frac_b": reg.get("overlap_frac_b"),
            "region_grown": reg.get("region_grown"),
            "cluster": m.get("cluster"),
            "channel": m.get("channel"),
            "merged_from": m.get("merged_from"),
            "verify_path": m.get("verify_path"),
            "exact_identity": tt == "identity",
            "evidence": [],
            "overlay": None,
            "intra_report": None,
        }
        # 证据文件：两侧媒体副本 + 图内 report.json + 叠加总览（若已重绘）
        ev = []
        for d in (a, b):
            if d.get("media_path") and d["media_path"] not in ev:
                ev.append(d["media_path"])
        if kind == "intra" and a.get("asset_id") is not None:
            intra_dir = os.path.join(outdir, "intra", f"img{a['asset_id']}")
            for name in ("report.json", OVERVIEW_NAME):
                p = os.path.join(intra_dir, name)
                if _exists(p):
                    ev.append(p)
                    if name == "report.json":
                        item["intra_report"] = p
                    else:
                        item["overlay"] = p
        item["evidence"] = [p for p in ev if p]
        if level == "rejected":
            rejected.append({"id": item["id"], "kind": kind,
                             "reason": item["reason"], "inliers": item["inliers"]})
        else:
            findings.append(item)

    order = {"verified": 0, "candidate": 1}
    kind_order = {"intra": 0, "cross": 1, "library": 2}
    findings.sort(key=lambda f: (
        order.get(f["level"], 9),
        kind_order.get(f["kind"], 9),
        -(f["inliers"] or 0),
        str(f["id"]),
    ))
    return findings, rejected


def _collect_forensic(results, assets, outdir):
    out = []
    for fa in results.get("flags") or []:
        if not isinstance(fa, dict):
            continue
        aid = fa.get("asset_id", fa.get("image_id"))
        asset = assets.get(aid) if aid is not None else None
        desc = _asset_desc({"asset_id": aid}, assets, outdir) if asset is not None else None
        verdict = fa.get("ai_verdict") or {}
        level = verdict.get("level") or "none"
        flags = []
        for f in fa.get("flags") or []:
            if not isinstance(f, dict):
                continue
            extra = {k: v for k, v in f.items()
                     if k not in ("type", "confidence", "detail", "evidence")}
            flags.append({
                "type": f.get("type"),
                "confidence": f.get("confidence"),
                "detail": f.get("detail"),
                "evidence": _abs(f.get("evidence"), outdir),
                "extra": extra or None,
            })
        out.append({
            "asset_id": aid,
            "asset": desc,
            "name": (desc or {}).get("name"),
            "verdict": level,
            "verdict_label": AI_LEVEL_LABEL.get(level, level),
            "generator": verdict.get("generator") or None,
            "ids": verdict.get("ids") or [],
            "basis": verdict.get("basis") or [],
            "suspicious": fa.get("suspicious"),      # 解码失败时引擎不写该键
            "decode_failed": "suspicious" not in fa,
            "ai_model": fa.get("ai_model"),
            "flags": flags,
        })
    return out


def _collect_excel(results, outdir):
    ec = results.get("excel_checks")
    if not isinstance(ec, dict):
        return None
    files = []
    for f in ec.get("files") or []:
        if not isinstance(f, dict):
            continue
        findings = []
        for fd in (f.get("findings") or []):
            if isinstance(fd, dict):
                findings.append({"type": fd.get("type"), "level": fd.get("level"),
                                 "cells": fd.get("cells"), "detail": fd.get("detail"),
                                 "evidence": fd.get("evidence")})
        # 兼容"findings 挂在 sheet 上"的旧/未来结构
        for sh in f.get("sheets") or []:
            if isinstance(sh, dict):
                for fd in (sh.get("findings") or []):
                    if isinstance(fd, dict):
                        findings.append({"type": fd.get("type"), "level": fd.get("level"),
                                         "cells": fd.get("cells"), "detail": fd.get("detail"),
                                         "evidence": fd.get("evidence")})
        findings.sort(key=lambda x: (EXCEL_LEVELS.index(x["level"])
                                     if x["level"] in EXCEL_LEVELS else 9))
        sheets = []
        for sh in f.get("sheets") or []:
            if isinstance(sh, dict):
                sheets.append({"sheet": sh.get("sheet"),
                               "blocks": len(sh.get("blocks") or []),
                               "stats": sh.get("stats")})
        files.append({
            "file": _abs(f.get("file"), outdir),
            "format": f.get("format"),
            "meta": f.get("meta"),
            "sheets": sheets,
            "findings": findings,
            "notes": f.get("notes") or [],
            "skipped": f.get("skipped"),
            "error": f.get("error"),
        })
    return {
        "error": ec.get("error"),
        "summary": ec.get("summary") or {},
        "stats": ec.get("stats") or {},
        "files": files,
    }


def _collect_thresholds(results):
    cs = results.get("config_snapshot") or {}
    verify = cs.get("verify") or {}
    out = {
        "ncc_thr": verify.get("ncc_thr", cs.get("ncc_thr")),
        "rank_offset": verify.get("rank_offset"),
        "min_inliers": verify.get("min_inliers", cs.get("min_inliers")),
        "modes": cs.get("modes"),
        "device": cs.get("device"),
        "config_file": cs.get("config_file"),
    }
    if isinstance(cs.get("intra"), dict):
        out["intra"] = cs["intra"]
    if isinstance(cs.get("forensic"), dict):
        fo = cs["forensic"]
        out["forensic"] = {k: fo.get(k) for k in
                           ("credentials", "watermark", "watermark_deep",
                            "pixel_model", "pixel_thr", "c2pa_trust_pem")
                           if k in fo}
    if isinstance(cs.get("excel"), dict):
        ex = cs["excel"]
        out["excel"] = {k: ex.get(k) for k in
                        ("enabled", "csv", "min_n_relation", "min_n_stats",
                         "min_n_drift", "max_findings_per_type", "total_check")
                        if k in ex}
    return out


def _collect_stats(results):
    stats = results.get("stats") or {}
    if not isinstance(stats, dict):
        return {"raw": stats}
    out = {}
    for k in ("sources", "images", "low_info", "intra_images_with_dup",
              "intra_clusters", "total", "verified", "candidate", "rejected",
              "exact", "forensic_flagged", "ann_ms", "took_ms",
              "query_features", "sources_searched"):
        if k in stats:
            out[k] = stats[k]
    mp = stats.get("mem_profile")
    if isinstance(mp, dict):
        out["mem_profile"] = mp.get("name")
    fdc = stats.get("feat_disk_cache")
    if isinstance(fdc, dict):
        out["feat_disk_cache"] = {"hits": fdc.get("hits"), "misses": fdc.get("misses")}
    other = {k: v for k, v in stats.items()
             if k not in out and k not in ("mem_profile", "feat_disk_cache")}
    if other:
        out["other"] = other
    return out


def collect(results, outdir, engine=None):
    """results.json（dict）→ 报告模型。outdir 为 results.json 所在目录。"""
    if not isinstance(results, dict):
        raise ReportError("results.json 顶层不是对象")
    mode = results.get("mode") or "unknown"
    assets = {}
    for a in results.get("assets") or []:
        if isinstance(a, dict) and a.get("asset_id") is not None:
            assets[a["asset_id"]] = a

    findings, rejected = _collect_findings(results, assets, outdir)
    forensic = _collect_forensic(results, assets, outdir)
    excel = _collect_excel(results, outdir)

    model = {
        "schema": SCHEMA,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "version": results.get("version"),
        "created_at": results.get("created_at"),
        "input": results.get("input"),
        "outdir": outdir,
        "engine": engine or {},
        "thresholds": _collect_thresholds(results),
        "stats": _collect_stats(results),
        "findings": findings,
        "rejected": rejected,
        "forensic": forensic,
        "excel": excel,
        "candidates": results.get("candidates") if isinstance(results.get("candidates"), list) else None,
        "sources": results.get("sources") if isinstance(results.get("sources"), list) else None,
        "detail": results.get("detail") if isinstance(results.get("detail"), dict) else None,
        "limits": list(LIMITS),
    }

    ev_files, seen = [], set()
    for f in findings:
        for p in f["evidence"]:
            if p not in seen:
                seen.add(p); ev_files.append(p)
    for fo in forensic:
        for fl in fo["flags"]:
            p = fl.get("evidence")
            if p and p not in seen:
                seen.add(p); ev_files.append(p)
    model["evidence_files"] = ev_files
    model["next_steps"] = _next_steps(model)
    return model


def _next_steps(model):
    steps = []
    ver = [f for f in model["findings"] if f["level"] == "verified"]
    cand = [f for f in model["findings"] if f["level"] == "candidate"]
    if ver:
        steps.append(f"逐条打开证据图/叠加图确认 {len(ver)} 条已验证发现；"
                     "核对图注、面板编号与原始来源（是否同一视野/同一原图）。")
    if cand:
        steps.append(f"{len(cand)} 条候选未过像素双闸但几何一致，优先人工复核；"
                     "必要时用 `--ncc-thr` / `--min-inliers` 重跑做对照（阈值改动会改判定，不改原始分数）。")
    ai = [f for f in model["forensic"]
          if f["verdict"] in ("confirmed", "declared")]
    if ai:
        steps.append("取证标识命中：核对 C2PA 签发方 / instance_id 或 AIGC ProduceID，"
                     "并回到**原始文件**复核（裁剪重存会丢标识）。")
    heur = [f for f in model["forensic"] if f["suspicious"] and f["verdict"] == "none"]
    if heur:
        steps.append("启发式痕迹（ELA/噪声/频域/重压缩）只能提示，需结合原始文件与实验记录判断。")
    ex = model.get("excel")
    if ex:
        strong = sum(1 for f in ex["files"] for x in f["findings"] if x["level"] == "强证据")
        if strong:
            steps.append(f"数据核查有 {strong} 条强证据痕迹：核对原始记录与实验记录本；痕迹不等于造假。")
    low = _get(model["stats"], "low_info")
    if isinstance(low, int) and low > 0:
        steps.append(f"有 {low} 张低信息图被跳过局部自匹配（图表/文本类内容无局部特征可验），"
                     "这些图本次不提供图内重复结论。")
    if not steps:
        steps.append("本次未检出需复核项。这不等于证明无误——低信息图会被跳过，"
                     "极小重叠或强缩放/重渲染的副本可能漏检。")
    steps.append("需要更强证据链时，索取原始图片/原始数据后重跑（原始文件能救回被裁剪抹掉的标识）。")
    return steps


# ---------------------------------------------------------------- Markdown

def _render_header(model, results_path):
    lines = ["# CopyCatch 核查报告", ""]
    lines.append(f"- 生成时间：{model['generated_at']}")
    if model.get("created_at"):
        lines.append(f"- 引擎运行时间：{model['created_at']}")
    lines.append(f"- 结果文件：`{results_path}`")
    eng = model.get("engine") or {}
    if eng:
        bits = [str(eng.get("kind") or "")]
        if eng.get("path"):
            bits.append(f"`{eng['path']}`")
        if eng.get("python"):
            bits.append(f"python `{eng['python']}`")
        lines.append("- 引擎：" + " ".join(b for b in bits if b))
    lines.append("")
    lines.append("> 本报告只提供**证据与痕迹**，不构成对学术不端的判定。"
                 "判定口径与已知边界见文末「局限与口径」。")
    lines.append("")
    return lines


def _render_overview(model):
    th = model["thresholds"]
    st = model["stats"]
    mode = model["mode"]
    rows = [["模式", mode]]
    if model.get("input"):
        rows.append(["输入", f"`{model['input']}`"])
    if th.get("modes"):
        rows.append(["检测模式", ", ".join(str(m) for m in th["modes"])])
    if th.get("device"):
        rows.append(["设备", str(th["device"])])
    rows.append(["判定阈值",
                 f"ncc_thr={_num(th.get('ncc_thr'))}，rank_offset={_num(th.get('rank_offset'))}，"
                 f"min_inliers={_num(th.get('min_inliers'))}"])
    if th.get("config_file"):
        rows.append(["配置文件", str(th["config_file"])])
    for label, key in (("源文件数", "sources"), ("图片数", "images"),
                       ("低信息图（跳过局部自匹配）", "low_info"),
                       ("有重复的图片数", "intra_images_with_dup"),
                       ("图内已验证簇数", "intra_clusters")):
        if key in st:
            rows.append([label, _num(st.get(key))])
    if any(k in st for k in ("total", "verified", "candidate", "rejected")):
        rows.append(["判定统计",
                     f"共 {_num(st.get('total'))} 条：verified {_num(st.get('verified'))}，"
                     f"candidate {_num(st.get('candidate'))}，rejected {_num(st.get('rejected'))}，"
                     f"逐字节相同 {_num(st.get('exact'))}"])
    if "forensic_flagged" in st:
        rows.append(["取证标记图片数", _num(st.get("forensic_flagged"))])
    for label, key in (("检索来源数", "sources_searched"), ("查询特征数", "query_features"),
                       ("ANN 耗时(ms)", "ann_ms"), ("总耗时(ms)", "took_ms")):
        if key in st:
            rows.append([label, _num(st.get(key))])
    if st.get("mem_profile"):
        rows.append(["内存档位", str(st["mem_profile"])])
    fdc = st.get("feat_disk_cache")
    if isinstance(fdc, dict):
        rows.append(["特征磁盘缓存", f"命中 {_num(fdc.get('hits'))} / 未命中 {_num(fdc.get('misses'))}"])
    ex = model.get("excel")
    if ex and ex.get("summary"):
        sm = ex["summary"]
        rows.append(["数据核查计数",
                     "，".join(f"{k} {_num(sm.get(k))}" for k in EXCEL_LEVELS if k in sm) or "—"])
    out = ["## 1. 概要", "", _md_table(["项", "值"], rows), ""]
    other = st.get("other")
    if isinstance(other, dict) and other and mode != "session":
        out += ["补充统计：", "", "```json",
                json.dumps(other, ensure_ascii=False, indent=1)[:2000], "```", ""]
    return out


def _render_finding(f, idx):
    a, b = f["a"], f["b"]
    head = f"#### [{idx}] `{f['id']}` · {f['kind_label']}"
    lines = [head, ""]
    if f["same_asset"]:
        lines.append(f"- 位置：{_side_label(a)}（同一张图内部的两处区域）")
    else:
        lines.append(f"- A 侧：{_side_label(a)}")
        lines.append(f"- B 侧：{_side_label(b)}")
        if f.get("same_file") is True:
            lines.append("- 两图来自同一文件")
        if f.get("self_hit"):
            lines.append("- **库自命中**：查询图本身就在库内")
    lines.append(f"- 判定：{f['level_label']}")
    if f.get("reason"):
        lines.append(f"- 判定理由：{f['reason']}")
    geo = f["transform_label"]
    if f.get("model") or f.get("variant"):
        geo += f"（model={f.get('model') or '—'}，variant={f.get('variant') or '—'}）"
    lines.append(f"- 变换：{geo}")
    lines.append(f"- 证据量：内点 {_num(f.get('inliers'))}；"
                 f"NCC {_num(f.get('ncc'))}；秩相关 {_num(f.get('rank_ncc'))}"
                 + (f"；votes {_num(f.get('votes'))}" if f.get("votes") is not None else "")
                 + (f"；global_score {_num(f.get('global_score'))}"
                    if f.get("global_score") is not None else ""))
    lines.append(f"- 重叠：A 侧 {_pct(f.get('overlap_frac_a'))}，B 侧 {_pct(f.get('overlap_frac_b'))}"
                 f"（区域增长：{'是' if f.get('region_grown') else '否'}）")
    extras = []
    if f.get("cluster") is not None:
        extras.append(f"簇 {f['cluster']}")
    if f.get("channel"):
        extras.append(f"通道 {f['channel']}")
    if f.get("verify_path"):
        extras.append(f"验证路径 {f['verify_path']}")
    if f.get("merged_from"):
        extras.append(f"由 {f['merged_from']} 合并而来（同迁移簇）")
    if extras:
        lines.append("- 附加：" + "；".join(extras))
    if f["evidence"]:
        lines.append("- 证据文件：")
        for p in f["evidence"]:
            mark = "" if _exists(p) else "（文件不存在，可能已被清理）"
            lines.append(f"  - `{p}`{mark}")
    else:
        lines.append("- 证据文件：无（多边形坐标见 results.json）")
    if f["kind"] == "intra" and not f.get("overlay"):
        lines.append("- 叠加图：未生成（无头/打包模式没有 `selfdup_detect.py --viz-only`；"
                     "重复区域多边形坐标见 results.json 的 `regions.poly_a` / `poly_b`）")
    lines.append("")
    return lines


def _render_findings(model, heading="## 2. 需人工复核的发现", sub="2"):
    """需复核发现章节。heading/sub 由调用方给（库检索模式下章节号不同）。"""
    ver = [f for f in model["findings"] if f["level"] == "verified"]
    cand = [f for f in model["findings"] if f["level"] == "candidate"]
    rej = model["rejected"]
    out = [heading, ""]
    if not ver and not cand:
        out += ["本次没有 verified 或 candidate 级发现。", ""]
    n = 0
    if ver:
        out += [f"### {sub}.1 已验证（verified）— {len(ver)} 条", ""]
        for f in ver:
            n += 1
            out += _render_finding(f, n)
    if cand:
        out += [f"### {sub}.2 候选（candidate）— {len(cand)} 条", "",
                "候选未过像素双闸，但几何一致——可能是重渲染/缩放/通道差异的真实副本，"
                "**不要当作结论，也不要直接忽略**。", ""]
        for f in cand:
            n += 1
            out += _render_finding(f, n)
    if rej:
        by_kind = {}
        for r in rej:
            by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        detail = "，".join(f"{KIND_LABEL.get(k, k)} {v}" for k, v in sorted(by_kind.items()))
        out += [f"### {sub}.3 未过闸（rejected）— {len(rej)} 条（仅计数）", "",
                f"分布：{detail}。rejected 表示未过像素双闸，默认不逐条列出；"
                "需要调阈值重跑时用 `--ncc-thr` / `--min-inliers`（会改判定，不改原始分数）。", ""]
    return out


def _render_forensic(model):
    fo = model["forensic"]
    out = ["## 3. 取证标记（AI 生成 / 编辑痕迹）", ""]
    if not fo:
        out += ["本次未运行取证（`--modes` 未含 forensic）或没有图片。", ""]
        return out
    for item in fo:
        name = item.get("name") or f"asset {item.get('asset_id')}"
        sus = item.get("suspicious")
        sus_txt = "是" if sus else ("否" if sus is False else "未知（图片解码失败）")
        out += [f"### {name} — 徽标：{item['verdict_label']}（{item['verdict']}）· suspicious={sus_txt}", ""]
        if item.get("decode_failed"):
            out += ["- 该图解码失败，取证未产出有效结论。", ""]
            continue
        if item.get("generator"):
            out += [f"- 生成器：{item['generator']}"]
        if item.get("ids"):
            ids = "；".join(
                f"{i.get('label') or i.get('kind')}={i.get('value')}"
                for i in item["ids"] if isinstance(i, dict))
            out += [f"- 标识 ID：{ids}"]
        if item.get("basis"):
            out += [f"- 判定依据：{', '.join(str(b) for b in item['basis'])}"]
        if item.get("ai_model"):
            am = item["ai_model"]
            out += [f"- 像素模型：{am.get('model')}（prob={_num(am.get('prob'))}，"
                    f"max_prob={_num(am.get('max_prob'))}）"]
        if item["flags"]:
            rows = []
            for fl in item["flags"]:
                ev = fl.get("evidence")
                ev_txt = f"`{ev}`" if ev else "—"
                if ev and not _exists(ev):
                    ev_txt += "（缺失）"
                extra = fl.get("extra")
                if extra:
                    ev_txt += "；" + json.dumps(extra, ensure_ascii=False)[:120]
                rows.append([fl.get("type"), _num(fl.get("confidence"), 2),
                             fl.get("detail"), ev_txt])
            out += ["", _md_table(["类型", "置信", "说明", "证据 / 附加字段"], rows), ""]
        else:
            out += ["- 无标记", ""]
    return out


def _render_excel(model):
    ex = model.get("excel")
    out = ["## 4. 数据核查（Excel 数值痕迹）", ""]
    if not ex:
        out += ["本次没有表格输入，或未启用 excel 模式。", ""]
        return out
    if ex.get("error"):
        out += [f"数据核查整体失败：`{ex['error']}`（不影响图片检测结果）。", ""]
    if ex.get("summary"):
        sm = ex["summary"]
        out += ["计数：" + "，".join(f"{k} {_num(sm.get(k))}" for k in EXCEL_LEVELS if k in sm), ""]
    if not ex["files"]:
        out += ["没有可核查的表格。", ""]
        return out
    for f in ex["files"]:
        out += [f"### `{f['file']}`", ""]
        if f.get("error"):
            out += [f"- 读取失败：`{f['error']}`", ""]
            continue
        if f.get("skipped"):
            out += [f"- 已跳过：{f['skipped']}", ""]
        if f.get("sheets"):
            rows = [[s.get("sheet"), _num(s.get("blocks")),
                     json.dumps(s.get("stats"), ensure_ascii=False)[:120] if s.get("stats") else "—"]
                    for s in f["sheets"]]
            out += ["工作表：", "", _md_table(["表名", "表块数", "统计"], rows), ""]
        if f["findings"]:
            rows = [[x.get("level"), x.get("type"),
                     json.dumps(x.get("cells"), ensure_ascii=False)[:80] if x.get("cells") else "—",
                     x.get("detail")] for x in f["findings"]]
            out += ["痕迹：", "", _md_table(["级别", "类型", "范围", "说明"], rows), ""]
        else:
            out += ["- 无痕迹", ""]
        if f.get("notes"):
            out += ["解析告警：" + "；".join(_cell(n, 120) for n in f["notes"][:8]), ""]
    out += ["口径：只报偏移参数、随机数/公式套用、末位与精度痕迹；"
            "**不检测数据之间的计算关系**；痕迹 ≠ 造假。", ""]
    return out


def _render_library(model):
    """库相关 mode 的中段。"""
    mode = model["mode"]
    out = []
    if mode == "library-search":
        out += ["## 2. 粗扫候选（未终验）", ""]
        cands = model.get("candidates") or []
        if cands:
            rows = [[c.get("source_name"), c.get("name"), _num(c.get("votes")),
                     _num(c.get("score"), 3)] for c in cands if isinstance(c, dict)]
            out += [_md_table(["来源", "图片", "票数", "分数"], rows), "",
                    "候选层只说明「值得看」，不构成结论；终验命中见下节。", ""]
        else:
            out += ["无候选。", ""]
        out += _render_findings(model, heading="## 3. 终验命中", sub="3")
        return out
    if mode == "library-sources":
        out += ["## 2. 来源单元", ""]
        srcs = model.get("sources") or []
        if srcs:
            rows = [[s.get("source_id"), s.get("name"), _num(s.get("images")),
                     _num(s.get("features")), _num(s.get("disk_mb")),
                     s.get("updated_at")] for s in srcs if isinstance(s, dict)]
            out += [_md_table(["source_id", "名称", "图片数", "特征数", "占用(MiB)", "更新时间"], rows), ""]
        else:
            out += ["库内没有来源单元。", ""]
        return out
    if mode == "library-source-detail":
        out += ["## 2. 来源详情", ""]
        d = model.get("detail") or {}
        out += ["```json", json.dumps(d, ensure_ascii=False, indent=1)[:4000], "```", ""]
        return out
    if mode in ("library-build", "library-remove", "library-verify", "write-config"):
        title = {"library-build": "入库结果", "library-remove": "删除结果",
                 "library-verify": "校验结果", "write-config": "配置模板"}[mode]
        out += [f"## 2. {title}", ""]
        st = model["stats"]
        payload = st.get("other", st)
        out += ["```json", json.dumps(payload, ensure_ascii=False, indent=1)[:4000], "```", ""]
        return out
    out += ["## 2. 原始统计", "",
            "```json", json.dumps(model["stats"], ensure_ascii=False, indent=1)[:4000], "```", ""]
    return out


def _render_limits(model):
    out = ["## 局限与口径", ""]
    for i, t in enumerate(model["limits"], 1):
        out.append(f"{i}. {t}")
    out.append("")
    return out


def _render_next_steps(model):
    out = ["## 复核建议", ""]
    for s in model["next_steps"]:
        out.append(f"- {s}")
    out.append("")
    return out


def _render_appendix(model, results_path, report_path, summary_path):
    out = ["## 附录", ""]
    out.append(f"- results.json：`{results_path}`（完整数据，含多边形坐标与全部原始分数）")
    if report_path:
        out.append(f"- 本报告：`{report_path}`")
    if summary_path:
        out.append(f"- agent 摘要：`{summary_path}`")
    th = model["thresholds"]
    if th.get("intra") or th.get("forensic") or th.get("excel"):
        out.append("- 生效配置（节选）：`"
                   + json.dumps({k: th[k] for k in ("intra", "forensic", "excel") if th.get(k)},
                                ensure_ascii=False) + "`；完整快照见 results.json 的 `config_snapshot`")
    ev = model.get("evidence_files") or []
    if ev:
        out.append(f"- 证据文件（{len(ev)} 个）：")
        for p in ev:
            mark = "" if _exists(p) else "（缺失）"
            out.append(f"  - `{p}`{mark}")
    out.append("")
    return out


def render_markdown(model, results_path, report_path=None, summary_path=None):
    lines = _render_header(model, results_path)
    lines += _render_overview(model)
    if model["mode"] == "session":
        lines += _render_findings(model)
        lines += _render_forensic(model)
        lines += _render_excel(model)
    else:
        lines += _render_library(model)
    lines += _render_limits(model)
    lines += _render_next_steps(model)
    lines += _render_appendix(model, results_path, report_path, summary_path)
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- 摘要

def build_summary(model, results_path, report_path=None):
    """面向 agent 的精简摘要：只保留需复核项，原始分数原样。"""
    def side(d):
        return {"asset_id": d.get("asset_id"), "name": d.get("name"),
                "file": d.get("file"), "page": d.get("page"),
                "media_name": d.get("media_name"), "media_path": d.get("media_path"),
                "sha256": d.get("sha256")}

    findings = [{
        "id": f["id"], "kind": f["kind"], "level": f["level"], "reason": f["reason"],
        "a": side(f["a"]), "b": side(f["b"]),
        "same_asset": f["same_asset"], "same_file": f["same_file"], "self_hit": f["self_hit"],
        "transform": f["transform"], "model": f["model"], "variant": f["variant"],
        "inliers": f["inliers"], "ncc": f["ncc"], "rank_ncc": f["rank_ncc"],
        "votes": f["votes"], "global_score": f["global_score"],
        "overlap_frac_a": f["overlap_frac_a"], "overlap_frac_b": f["overlap_frac_b"],
        "region_grown": f["region_grown"], "cluster": f["cluster"], "channel": f["channel"],
        "merged_from": f["merged_from"], "verify_path": f["verify_path"],
        "exact_identity": f["exact_identity"], "evidence": f["evidence"],
    } for f in model["findings"]]

    forensic = [{
        "asset_id": f["asset_id"], "name": f.get("name"),
        "verdict": f["verdict"], "generator": f["generator"], "ids": f["ids"],
        "basis": f["basis"], "suspicious": f["suspicious"],
        "decode_failed": f["decode_failed"], "ai_model": f["ai_model"],
        "flags": [{"type": x["type"], "confidence": x["confidence"], "detail": x["detail"],
                   "evidence": x["evidence"], "extra": x["extra"]} for x in f["flags"]],
    } for f in model["forensic"]]

    excel = None
    if model.get("excel"):
        ex = model["excel"]
        excel = {
            "error": ex.get("error"), "summary": ex.get("summary"), "stats": ex.get("stats"),
            "files": [{"file": f["file"], "format": f["format"], "skipped": f["skipped"],
                       "error": f["error"], "notes": f["notes"],
                       "findings": f["findings"]} for f in ex["files"]],
        }

    return {
        "schema": SCHEMA,
        "generated_at": model["generated_at"],
        "mode": model["mode"],
        "version": model["version"],
        "engine_run_at": model["created_at"],
        "input": model["input"],
        "results_path": results_path,
        "report_path": report_path,
        "engine": model.get("engine") or {},
        "thresholds": model["thresholds"],
        "stats": model["stats"],
        "findings": findings,
        "rejected_count": len(model["rejected"]),
        "forensic": forensic,
        "excel": excel,
        "candidates": model.get("candidates"),
        "sources": model.get("sources"),
        "detail": model.get("detail"),
        "evidence_files": model.get("evidence_files") or [],
        "limits": model["limits"],
        "next_steps": model["next_steps"],
    }


# ---------------------------------------------------------------- 入口

def load_results(results_path):
    p = str(results_path)
    if not os.path.exists(p):
        raise ReportError(f"results.json 不存在：{p}")
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as e:  # noqa: BLE001
        raise ReportError(f"results.json 无法解析（{type(e).__name__}: {e}）：{p}")


def write(results_path, report_path=None, summary_path=None, engine=None):
    """读 results.json → 写 report.md / agent_summary.json，返回 summary dict。"""
    results_path = os.path.abspath(str(results_path))
    outdir = os.path.dirname(results_path)
    results = load_results(results_path)
    model = collect(results, outdir, engine=engine)
    report_path = os.path.abspath(str(report_path)) if report_path \
        else os.path.join(outdir, "report.md")
    summary_path = os.path.abspath(str(summary_path)) if summary_path \
        else os.path.join(outdir, "agent_summary.json")
    md = render_markdown(model, results_path, report_path, summary_path)
    summary = build_summary(model, results_path, report_path)
    try:
        with open(report_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(md)
        with open(summary_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
    except Exception as e:  # noqa: BLE001
        raise ReportError(f"报告写入失败（{type(e).__name__}: {e}）")
    summary["summary_path"] = summary_path
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="results.json → report.md + agent_summary.json")
    ap.add_argument("results", help="引擎产出的 results.json")
    ap.add_argument("--out", help="report.md 输出路径（默认与 results.json 同目录）")
    ap.add_argument("--summary", help="agent_summary.json 输出路径（默认同目录）")
    ap.add_argument("--json", action="store_true", help="把摘要 JSON 打到 stdout")
    args = ap.parse_args(argv)
    try:
        summary = write(args.results, args.out, args.summary)
    except ReportError as e:
        print(f"[cc_report] 失败：{e}", file=sys.stderr)
        return 6
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(f"[cc_report] report.md      -> {summary['report_path']}")
        print(f"[cc_report] agent_summary  -> {summary['summary_path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
