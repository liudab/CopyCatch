#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 生成鉴定评测：像素模型选型 + 标识存活率
==========================================
用法：
  python cc_aigc_eval.py --data <目录> [--model-dir models] [--model 名]
                         [--out 报告.json] [--limit N] [--perturb none,crop50,...]
                         [--pixel-thr 0.5] [--no-model]
数据集（按目录组织，文件名不限）：
  <目录>/positives/<生成器名>/xxx.jpg|png|webp      正样本：某生成器的出图
  <目录>/negatives/<来源名>/xxx.jpg|png|webp        负样本：真实图。**必须含真实论文插图**
                                                    （显微/凝胶/统计图）——通用检测器在非
                                                    照片图上的误报是本领域最大风险
扰动（模拟"图片被重新裁剪变换/重存"）：
  none        原文件
  crop50      中心裁掉一半面积（边长 ×√½）→ PNG 重存（元数据丢失，像素网格对齐中心）
  crop_odd    同上但起点取奇数像素（水印搜索要覆盖奇偶配对）
  resize0.5   长宽减半（INTER_AREA）→ PNG
  resize2     长宽加倍（双线性）→ PNG
  jpeg70      JPEG q70 4:2:0 重存（微信/社交平台常见）
  screenshot  0.75× 双线性 + PNG 重存（截图/缩略图路径）
输出：
  1. 像素模型（有 models/ 时）：每生成器×扰动的检出率与均值概率；每负样本来源×扰动的
     误报率；整体 AUC（Mann-Whitney，按 none 扰动）；阈值扫描表。
  2. 标识存活率（不依赖模型，始终输出）：每生成器×扰动下 C2PA 可信签名 / C2PA 存在 /
     国标 AIGC 标签 / SDXL 隐形水印 / 出图参数块 / 任意 ai_verdict≥declared 的比例——
     直接回答"裁剪重存后还能不能认出"。
  3. 启发式对照：频域周期峰（_freq_ai_suspect）在正/负样本上的命中率。
全程离线、确定性；报告同时写 JSON（--out）与 stdout 文本表。
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.stdout.reconfigure(encoding="utf-8")
import cc_forensic_ids as cfi  # noqa: E402
import cc_forensic_wm as cfw   # noqa: E402
import cc_forensic_ai as cfa   # noqa: E402
import copycatch_engine as ce  # noqa: E402
import cc_config as ccc        # noqa: E402

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
PERTURBS = ("none", "crop50", "crop_odd", "resize0.5", "resize2", "jpeg70", "screenshot")
ID_KEYS = ("c2pa_valid", "c2pa_any", "aigc_label", "sdxl_watermark", "gen_params", "declared_any")


def _imread(data: bytes) -> np.ndarray | None:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    return img if img is not None and min(img.shape[:2]) >= 24 else None


def _encode(img: np.ndarray, jpeg: bool = False) -> bytes:
    if jpeg:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70,
                                             cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_420])
    else:
        ok, buf = cv2.imencode(".png", img)
    return buf.tobytes() if ok else b""


def perturb(name: str, data: bytes) -> bytes:
    """原文件字节 → 扰动后的文件字节（模拟工具重存；元数据一律丢失）。"""
    if name == "none":
        return data
    img = _imread(data)
    if img is None:
        return b""
    h, w = img.shape[:2]
    if name in ("crop50", "crop_odd"):
        s = int(round(2 ** -0.5 * min(h, w)))
        y0, x0 = (h - s) // 2, (w - s) // 2
        if name == "crop_odd":
            y0, x0 = y0 | 1, x0 | 1
        img = img[y0:y0 + s, x0:x0 + s]
    elif name == "resize0.5":
        img = cv2.resize(img, (max(24, w // 2), max(24, h // 2)), interpolation=cv2.INTER_AREA)
    elif name == "resize2":
        img = cv2.resize(img, (w * 2, h * 2), interpolation=cv2.INTER_LINEAR)
    elif name == "jpeg70":
        return _encode(img, jpeg=True)
    elif name == "screenshot":
        img = cv2.resize(img, (max(24, int(w * 0.75)), max(24, int(h * 0.75))), interpolation=cv2.INTER_LINEAR)
    return _encode(img)


def identifier_hits(data: bytes, fcfg: dict, model_dir: Path) -> dict:
    """标识层 + 水印层（不含像素模型）→ 各类证据是否命中。"""
    out = {k: 0 for k in ID_KEYS}
    if not data:
        return out
    rep = cfi.scan_ids(data, use_c2pa=bool(fcfg.get("credentials", True)))
    ts = {f["type"] for f in rep["flags"]}
    if "c2pa_valid" in ts:
        out["c2pa_valid"] = 1
    if any(t.startswith("c2pa") for t in ts):
        out["c2pa_any"] = 1
    if "aigc_label" in ts:
        out["aigc_label"] = 1
    if "gen_params" in ts:
        out["gen_params"] = 1
    if rep["level"] in ("confirmed", "declared"):
        out["declared_any"] = 1
    if fcfg.get("watermark", True):
        img = _imread(data)
        if img is not None and cfw.detect_watermarks(img, deep=bool(fcfg.get("watermark_deep", True))) is not None:
            out["sdxl_watermark"] = 1
            out["declared_any"] = 1
    return out


def heuristic_hit(data: bytes) -> int:
    img = _imread(data)
    if img is None:
        return 0
    return 1 if ce._freq_ai_suspect(img)[1] else 0


def auc(pos: list[float], neg: list[float]) -> float | None:
    """Mann-Whitney AUC（秩和），无第三方依赖。"""
    if not pos or not neg:
        return None
    allv = pos + neg
    order = sorted(range(len(allv)), key=lambda i: allv[i])
    ranks = [0.0] * len(allv)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and allv[order[j + 1]] == allv[order[i]]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    rp = sum(ranks[:len(pos)])
    return float((rp - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


def collect(data_dir: Path, limit: int | None) -> dict[str, list[tuple[str, bytes, Path]]]:
    sets: dict[str, list[tuple[str, bytes, Path]]] = {}
    for group in ("positives", "negatives"):
        root = data_dir / group
        if not root.is_dir():
            continue
        for sub in sorted(p for p in root.iterdir() if p.is_dir()):
            files = sorted(p for p in sub.iterdir() if p.suffix.lower() in IMG_EXT and p.is_file())
            if limit:
                files = files[:limit]
            items = []
            for f in files:
                try:
                    items.append((f.name, f.read_bytes(), f))
                except OSError:
                    continue
            if items:
                sets[f"{group}/{sub.name}"] = items
    return sets


def main() -> None:
    ap = argparse.ArgumentParser(description="AI 生成鉴定评测")
    ap.add_argument("--data", required=True, help="含 positives/<生成器>/ 与 negatives/<来源>/ 的目录")
    ap.add_argument("--model-dir", default=str(HERE / "models"))
    ap.add_argument("--model", default="", help="models/ 下的模型名（空=唯一时自动）")
    ap.add_argument("--out", default="", help="报告 JSON 路径（空=不写）")
    ap.add_argument("--limit", type=int, default=0, help="每类最多取 N 张（0=全部）")
    ap.add_argument("--perturb", default=",".join(PERTURBS))
    ap.add_argument("--pixel-thr", type=float, default=float(ccc.DEFAULTS["forensic"]["pixel_thr"]))
    ap.add_argument("--no-model", action="store_true", help="跳过像素模型，只测标识存活率")
    args = ap.parse_args()
    data_dir = Path(args.data)
    sets = collect(data_dir, args.limit or None)
    if not sets:
        raise SystemExit(f"数据集为空：{data_dir}/positives|negatives/<子目录>/ 下放图片")
    perts = [p for p in args.perturb.split(",") if p in PERTURBS]
    fcfg = dict(ccc.DEFAULTS["forensic"])
    model = None if args.no_model else None
    if not args.no_model:
        try:
            model = cfa.get_model(Path(args.model_dir), args.model)
        except Exception as e:  # noqa: BLE001
            print(f"[提示] 像素模型不可用：{e}；只输出标识存活率")
            model = None
        if model is None:
            why = cfa.model_error(Path(args.model_dir), args.model) or "models/ 下无 manifest.json"
            print(f"[提示] 未加载像素模型（{why}）；只输出标识存活率。像素模型选型待权重就位后重跑。")
    # 统计容器
    id_stat: dict = defaultdict(lambda: {p: {k: [0, 0] for k in ID_KEYS} for p in perts})   # [hits, n]
    px_stat: dict = defaultdict(lambda: {p: {"prob": [], "hit": 0} for p in perts})
    heur_stat: dict = defaultdict(lambda: {p: [0, 0] for p in perts})
    total = sum(len(v) for v in sets.values())
    done = 0
    for set_name, items in sets.items():
        is_pos = set_name.startswith("positives/")
        for _fname, data, _path in items:
            done += 1
            if done % 20 == 0 or done == total:
                print(f"  进度 {done}/{total}", flush=True)
            for p in perts:
                d = perturb(p, data)
                hits = identifier_hits(d, fcfg, Path(args.model_dir))
                for k, v in hits.items():
                    id_stat[set_name][p][k][0] += v
                    id_stat[set_name][p][k][1] += 1
                heur_stat[set_name][p][0] += heuristic_hit(d)
                heur_stat[set_name][p][1] += 1
                if model is not None and d:
                    img = _imread(d)
                    if img is not None:
                        try:
                            prob = model.predict(img)["prob"]
                            px_stat[set_name][p]["prob"].append(prob)
                            px_stat[set_name][p]["hit"] += int(prob >= args.pixel_thr)
                        except Exception:  # noqa: BLE001
                            pass
    # ---- 报告
    lines: list[str] = []
    pos_sets = [s for s in sets if s.startswith("positives/")]
    neg_sets = [s for s in sets if s.startswith("negatives/")]
    lines.append(f"# AI 生成鉴定评测  数据={data_dir}  样本={ {k: len(v) for k, v in sets.items()} }")
    lines.append(f"像素模型：{model.name if model else '（未加载）'}  pixel_thr={args.pixel_thr}")
    lines.append("\n## 1. 标识存活率（确定性证据；分母=该类样本数）")
    hdr = f"{'样本集':34s} " + " ".join(f"{p:>18s}" for p in perts)
    lines.append("### C2PA 可信签名 / C2PA 存在")
    lines.append(hdr)
    for s in pos_sets:
        lines.append(f"{s:34s} " + " ".join(
            f"{id_stat[s][p]['c2pa_valid'][0]:>5d}/{id_stat[s][p]['c2pa_valid'][1]:<3d} {id_stat[s][p]['c2pa_any'][0]:>3d}     "
            for p in perts))
    for key, title in (("aigc_label", "### 国标 AIGC 隐式标识"), ("sdxl_watermark", "### SDXL 隐形水印（像素类，抗裁剪）"),
                       ("gen_params", "### 出图参数块"), ("declared_any", "### 任意确定性结论（verdict ≥ declared）")):
        lines.append(title)
        lines.append(hdr)
        for s in pos_sets:
            lines.append(f"{s:34s} " + " ".join(f"{id_stat[s][p][key][0]:>5d}/{id_stat[s][p][key][1]:<12d}" for p in perts))
    lines.append("### 负样本上的确定性误报（c2pa_any / aigc_label / sdxl_watermark / declared_any）")
    lines.append(hdr)
    for s in neg_sets:
        lines.append(f"{s:34s} " + " ".join(
            "/".join(str(id_stat[s][p][k][0]) for k in ("c2pa_any", "aigc_label", "sdxl_watermark", "declared_any")).rjust(18) for p in perts))
    if model is not None:
        lines.append(f"\n## 2. 像素模型 {model.name}（检出率 = prob ≥ {args.pixel_thr}；括号内均值概率）")
        lines.append(hdr)
        for s in pos_sets + neg_sets:
            cells = []
            for p in perts:
                st = px_stat[s][p]
                cells.append(f"{st['hit']:>4d}/{len(st['prob']):<3d}({np.mean(st['prob']) if st['prob'] else 0:.2f})".rjust(18))
            lines.append(f"{s:34s} " + " ".join(cells))
        pos_none = [x for s in pos_sets for x in px_stat[s]["none"]["prob"]]
        neg_none = [x for s in neg_sets for x in px_stat[s]["none"]["prob"]]
        a = auc(pos_none, neg_none)
        lines.append(f"\n整体 AUC（none 扰动，正 {len(pos_none)} / 负 {len(neg_none)}）：{a:.3f}" if a is not None else "\n整体 AUC：样本不足")
        lines.append("\n阈值扫描（none 扰动）：阈值 → 正样本检出率 / 负样本误报率")
        for thr in (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
            tp = sum(1 for x in pos_none if x >= thr) / max(1, len(pos_none))
            fp = sum(1 for x in neg_none if x >= thr) / max(1, len(neg_none))
            lines.append(f"  {thr:.1f} → {tp * 100:5.1f}% / {fp * 100:5.1f}%")
    lines.append("\n## 3. 启发式对照：频域周期峰命中率（正样本应高、负样本应低）")
    lines.append(hdr)
    for s in pos_sets + neg_sets:
        lines.append(f"{s:34s} " + " ".join(
            f"{heur_stat[s][p][0]:>4d}/{heur_stat[s][p][1]:<4d}".rjust(18) for p in perts))
    lines.append("\n说明：crop/resize/jpeg/screenshot 扰动模拟'重存且不保留元数据'——标识类（C2PA/国标标签/参数块）"
                 "必然丢失，丢失≠不是 AI 生成；SDXL 水印抗任意像素偏移的裁剪（mod 8 全覆盖），"
                 "抗不了任意比例缩放、色度抽样 JPEG（4:2:0，微信/多数社交平台）。"
                 "SynthID 与各厂商私有水印检测器不开放，本评测不覆盖。")
    text = "\n".join(lines)
    print(text)
    if args.out:
        report = dict(data=str(data_dir), model=model.name if model else None, pixel_thr=args.pixel_thr,
                      perturbs=perts,
                      counts={k: len(v) for k, v in sets.items()},
                      identifiers={s: {p: {k: dict(hits=v[0], n=v[1]) for k, v in d.items()} for p, d in ps.items()}
                                    for s, ps in id_stat.items()},
                      pixel={s: {p: dict(hit=d["hit"], n=len(d["prob"]), mean=float(np.mean(d["prob"])) if d["prob"] else None,
                                         probs=d["prob"]) for p, d in ps.items()} for s, ps in px_stat.items()},
                      heuristic={s: {p: dict(hits=v[0], n=v[1]) for p, v in ps.items()} for s, ps in heur_stat.items()})
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")


if __name__ == "__main__":
    main()
