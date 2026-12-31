#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 检测引擎（GUI 后端）
==============================
输入：单个文件或目录（图片 jpg/jpeg/png/webp/gif/bmp/tif/tiff/jfif；文档
docx/pptx/xlsx/pdf；旧格式 doc/ppt/xls 尽力抽取内嵌 JPEG/PNG 流）。
输出：<outdir>/results.json + media/（抽取图与取证可视化 PNG）。

三类检测 + 数据核查（--modes intra,simil,forensic,excel，默认全开）：
  intra   图片内部重复视野（复用 selfdup_detect.detect_whole 全套管线）
  simil   图片间相似/同源（文件内两两 + 跨文件；dHash 预筛 + SIFT 验证）
  forensic 取证标记：PS/编辑痕迹（EXIF/XMP 元数据、ELA、噪声残差一致性、
          JPEG 重压缩曲线）、AI 生成证据三层——① 标识层：C2PA 内容凭证解析验签
          （OpenAI/Adobe/Google/Meta/微软出图自带）、国标 GB 45438 AIGC 隐式标识
          （国内平台）、A1111/ComfyUI 参数块、生成器名；② 水印层：SDXL 系隐形
          水印（抗裁剪搜索）；③ 像素层：可插拔 ONNX 模型（models/<名>/manifest.json，
          不内置）——汇总为每图 ai_verdict（confirmed/declared/likely/suspect/none），
          输出 flags + 置信度 + 证据图。文档（docx/pptx/xlsx/pdf）内嵌图也查原始
          字节。全程离线：不上传、不拉远程清单、不查 OCSP。
  excel   数据核查（Excel 数值痕迹）：随机数/公式套用、偏移参数、末位数字与精度；
          只对 xlsx/xlsm/csv 生效，结果写 excel_checks 段（口径见
          docs/数据核查设计.md：只查偏移参数，不检测数据之间的计算关系）。

进度协议：stdout 逐行 JSON（{"stage","progress","message"}），结果走
results.json；引擎被 Electron spawn，不依赖任何 GUI。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import zipfile
from pathlib import Path

import cv2
import numpy as np

sys.stdout.reconfigure(encoding="utf-8")
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import selfdup_detect as sd  # noqa: E402  算法主库（复用全部验证管线）
import cc_model as ccm       # noqa: E402  统一数据模型（results schema v2）
import cc_config as ccc      # noqa: E402  配置外置（阈值全部离开代码）
import cc_features as ccf    # noqa: E402  分层特征（两模式共享实现）
import cc_perf as ccp        # noqa: E402  性能基础设施（缓存/线程/设备）
import cc_diskcache as ccd   # noqa: E402  磁盘特征缓存（调参重跑秒级）
import cc_forensic_ids as cfi  # noqa: E402  生成标识/凭证（C2PA、国标 AIGC、参数块）
import cc_forensic_wm as cfw   # noqa: E402  SDXL 系隐形水印（抗裁剪搜索）
import cc_forensic_ai as cfa   # noqa: E402  像素模型可插拔后端（不内置模型）
import cc_excel_forensics as cfx  # noqa: E402  数据核查（Excel 数值痕迹；口径=偏移参数）

IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif",
            ".tiff", ".jfif"}
ZIP_DOC_EXTS = {".docx": "word/media", ".pptx": "ppt/media", ".xlsx": "xl/media",
                ".xlsm": "xl/media"}


def emit(stage: str, progress: float, message: str = ""):
    print(json.dumps({"stage": stage, "progress": round(progress, 4),
                      "message": message}, ensure_ascii=False), flush=True)


def _json_default(o):
    """numpy 标量/数组的兜底序列化（json.dumps 的 default=）。

    起因：库检索粗扫候选层曾把 `round(np.float32, 4)` 直接写进结果，json.dumps
    抛 "Object of type float32 is not JSON serializable"（cc_library 已按根因
    改成 float(...)）。这里再加一层兜底，避免同类数值泄漏把整次运行带崩——
    只影响"原本会崩"的值，不改变任何已能正常序列化的输出字节。
    """
    shape = getattr(o, "shape", None)
    if shape == () and hasattr(o, "item"):
        return o.item()
    if hasattr(o, "tolist"):
        return o.tolist()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


# ---------------------------------------------------------------- 文件枚举与抽图

def _imread_any(path: Path) -> np.ndarray | None:
    return ccp.pixels(path)[0]


def extract_images(src: Path, outdir: Path) -> list[dict]:
    """把一个源文件变成图片记录列表（图片文件=直接引用；文档=抽取媒体）。
    Chromium 不显示 tiff/gif 多帧：统一另存 PNG 副本供 GUI 展示。"""
    ext = src.suffix.lower()
    media_dir = outdir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    records = []

    def add_record(img: np.ndarray, name: str, kind: str, idx: int,
                   origin: str | None = None,
                   alpha: np.ndarray | None = None,
                   locator: dict | None = None) -> dict | None:
        h, w = img.shape[:2]
        stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", src.stem)[:40]
        # 媒体副本名：<源名>__<序号>_<内嵌图名>.png。原正则写成 r'[^\\w…]'（raw 串里
        # 双反斜杠 = 字面反斜杠 + w），把文件名里的字母数字全剥掉，副本名成了
        # "__000__._.png"；2026-12-28 修正（只影响副本文件名，不影响任何摘要/缓存键）
        png_name = f"{stem}__{idx:03d}_{re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', name)[:40]}.png"
        png_path = media_dir / png_name
        # 保留 alpha 写 PNG：RGBA 原图的排除掩码依赖 alpha（丢掉会使掩码漂移、
        # 特征集改变，曾致 DAPI 真簇被巨簇吸收）
        if alpha is not None:
            bgra = np.dstack([img, alpha])
            ok, buf = cv2.imencode(".png", bgra)
        else:
            ok, buf = cv2.imencode(".png", img)
        if ok:
            Path(png_path).write_bytes(buf.tobytes())
            # P1-B：媒体副本刚由内存图（无损 PNG）编码而来，直接把 (img, alpha)
            # 回填像素缓存——掩膜/特征/图内检测/取证各趟随后按媒体路径取图时
            # 命中缓存，省一次重复解码（32MP 实测 ~0.31s/张；未 configure 时
            # put_pixels 为 no-op，行为与改动前一致）。
            ccp.put_pixels(str(png_path), (img, alpha))
        else:
            return None
        md5 = hashlib.sha256(img.tobytes()).hexdigest()
        # 磁盘特征缓存键：编码后文件字节的 sha（cv2 PNG 编码确定性 →
        # 重跑媒体副本逐字节相同 → 跨会话命中；字节天然携带 alpha）
        fkey = hashlib.sha256(buf.tobytes()).hexdigest()
        return dict(id=len(records), name=name, src_file=str(src),
                    src_kind=kind, origin=origin, path=str(png_path),
                    locator=locator or ccm.make_locator(str(src), kind),
                    width=int(w), height=int(h), md5=md5, fkey=fkey,
                    size=len(img.tobytes()))

    def decode(data: bytes):
        """统一走 IMREAD_UNCHANGED 保 alpha，与直读路径等价。"""
        img, alpha = sd._imread_with_alpha_bytes(data)
        return img, alpha

    if ext in IMG_EXTS:
        img, alpha = sd._imread_with_alpha(src)
        if img is None or min(img.shape[:2]) < 24:
            emit("warn", 0, f"跳过无法解码/过小的图片: {src.name}")
            return []
        rec = add_record(img, src.name, "image", 0, alpha=alpha,
                         locator=ccm.make_locator(str(src), "image"))
        if rec:
            rec["path_display_original"] = str(src)
            records.append(rec)
        return records

    if ext in ZIP_DOC_EXTS:
        kind = {".docx": "Word", ".pptx": "PowerPoint", ".xlsx": "Excel",
                ".xlsm": "Excel"}[ext]
        try:
            with zipfile.ZipFile(src) as z:
                names = [n for n in z.namelist()
                         if Path(n).suffix.lower() in IMG_EXTS
                         and ZIP_DOC_EXTS[ext] in n.replace("\\", "/")]
                names.sort()
                for i, n in enumerate(names):
                    data = z.read(n)
                    img = cv2.imdecode(np.frombuffer(data, np.uint8),
                                       cv2.IMREAD_COLOR)
                    if img is None or min(img.shape[:2]) < 24:
                        continue
                    rec = add_record(img, Path(n).name, kind, i,
                                     origin=f"{src.name}::{n}",
                                     locator=ccm.make_locator(str(src), kind,
                                                              media_name=n))
                    if rec:
                        # 凭证/标识层要读原始字节（媒体副本已重编码为 PNG）
                        rec["raw_ref"] = {"kind": "zip", "src": str(src), "member": n}
                        records.append(rec)
        except (zipfile.BadZipFile, OSError) as e:
            emit("warn", 0, f"{kind} 抽图失败 {src.name}: {e}")
        return records

    if ext == ".pdf":
        try:
            import fitz  # PyMuPDF
            with fitz.open(src) as doc:
                i = 0
                for pno in range(len(doc)):
                    for xref, *_ in doc.get_page_images(pno, full=True):
                        pix = fitz.Pixmap(doc, xref)
                        if pix.colorspace is None or pix.n > 4:
                            continue
                        if pix.n == 4:  # CMYK → RGB
                            pix = fitz.Pixmap(fitz.csRGB, pix)
                        if pix.n != 3:
                            continue
                        img = np.frombuffer(pix.samples, np.uint8).reshape(
                            pix.height, pix.width, 3)[:, :, ::-1].copy()
                        if min(img.shape[:2]) < 24:
                            continue
                        rec = add_record(img, f"p{pno + 1}_img{i}", "PDF", i,
                                         origin=f"{src.name}::page{pno + 1}",
                                         locator=ccm.make_locator(str(src), "PDF",
                                                                  page=pno + 1))
                        if rec:
                            # 原始流字节（DCTDecode 即原 JPEG，EXIF/XMP 可能保留）
                            rec["raw_ref"] = {"kind": "pdf", "src": str(src), "xref": xref}
                            records.append(rec)
                        i += 1
        except Exception as e:  # noqa: BLE001  pdf 损坏等
            emit("warn", 0, f"PDF 抽图失败 {src.name}: {e}")
        return records

    if ext in (".doc", ".ppt", ".xls"):
        # 旧二进制格式：扫描 JPEG/PNG 流签名（内嵌图多为原始流，成功率较高）
        try:
            raw = src.read_bytes()
            out = []
            for m in re.finditer(b"\xff\xd8\xff", raw):
                e = raw.find(b"\xff\xd9", m.end())
                if e > 0 and e - m.end() > 4096:
                    out.append(("jpg", m.start(), e + 2))
            png_spans = []
            for m in re.finditer(b"\x89PNG\r\n\x1a\n", raw):
                e = raw.find(b"IEND", m.end())
                if e > 0:
                    png_spans.append(("png", m.start(), e + 8))
            # PNG 与 JPEG 区间可能交叠（截图预览），去重：保留更长 span
            spans = sorted(out + png_spans, key=lambda t: -(t[2] - t[1]))
            taken: list[tuple[int, int]] = []
            final = []
            for kind, s, e in spans:
                if any(s < te and e > ts for ts, te in taken):
                    continue
                taken.append((s, e))
                final.append((kind, s, e))
            final.sort(key=lambda t: t[1])
            for i, (kind, s, e) in enumerate(final):
                try:
                    img, alpha = decode(raw[s:e])
                except Exception:  # noqa: BLE001  签名扫描出的伪流解码即弃
                    continue
                if img is None or min(img.shape[:2]) < 24:
                    continue
                rec = add_record(img, f"stream{i}.{kind}", "旧版Office", i,
                                 origin=f"{src.name}::offset{s}", alpha=alpha,
                                 locator=ccm.make_locator(str(src), "旧版Office",
                                                          byte_span=[s, e]))
                if rec:
                    rec["raw_ref"] = {"kind": "span", "src": str(src), "span": [s, e]}
                    records.append(rec)
        except OSError as e:
            emit("warn", 0, f"旧版 Office 扫描失败 {src.name}: {e}")
        return records

    return records


# ---------------------------------------------------------------- 取证（启发式 + 标识/水印 + 模型接口）

# 事实类 flag（有或无，不按置信度过滤）；数值类只保留 conf≥0.3
_CATEGORICAL = {"c2pa_manifest", "ai_generated_tag", "ps_edit_tag",          # 历史类型
                "c2pa_valid", "c2pa_camera", "c2pa_tampered", "aigc_label",
                "sdxl_watermark", "gen_params", "ai_model"}
_LV = {"none": 0, "suspect": 1, "likely": 2, "declared": 3, "confirmed": 4}


def read_raw(rec: dict) -> bytes | None:
    """记录对应的原始文件字节。凭证/标识只认原始字节——媒体副本已重编码为 PNG；
    文档抽取件按 raw_ref 回读（zip 成员 / PDF xref 流 / 旧版 Office 字节区间）。
    源文件已移走或损坏时返回 None（= 没有标识证据，不是错误）。"""
    ref = rec.get("raw_ref")
    try:
        if ref is None:
            p = Path(rec.get("path_display_original", rec["path"]))
            return p.read_bytes() if p.is_file() else None
        kind = ref.get("kind")
        if kind == "zip":
            with zipfile.ZipFile(ref["src"]) as z:
                return z.read(ref["member"])
        if kind == "span":
            s, e = ref["span"]
            return Path(ref["src"]).read_bytes()[s:e]
        if kind == "pdf":
            import fitz  # PyMuPDF
            with fitz.open(ref["src"]) as doc:
                data = doc.xref_stream_raw(ref["xref"])
                return bytes(data) if data else None
    except Exception:  # noqa: BLE001
        return None
    return None


_TRUST_CACHE: dict[str, str] = {}
_PRODUCER_CACHE: dict[str, dict] = {}


def _identity_flags(raw: bytes | None, origin: str | None, fcfg: dict,
                    model_dir: Path) -> tuple[list[dict], dict | None]:
    """标识层：C2PA 凭证验签、国标 AIGC 隐式标识、出图参数块、生成器名、编辑软件。
    raw 为空（无原始字节）时什么都不报——文档抽取件没有 EXIF 是常态，不是"被清洗"。"""
    if raw is None:
        return [], None
    trust = None
    pem = str(fcfg.get("c2pa_trust_pem") or "")
    if pem:
        if pem not in _TRUST_CACHE:
            try:
                _TRUST_CACHE[pem] = Path(pem).read_text(encoding="utf-8")
            except OSError:
                _TRUST_CACHE[pem] = ""
        trust = _TRUST_CACHE[pem] or None
    table_path = str(Path(model_dir) / "aigc_producers.json")
    if table_path not in _PRODUCER_CACHE:
        _PRODUCER_CACHE[table_path] = cfi.load_producer_table(table_path)
    rep = cfi.scan_ids(raw, trust_pem=trust, use_c2pa=bool(fcfg.get("credentials", True)),
                       producers_table=_PRODUCER_CACHE[table_path], origin=origin)
    return rep["flags"], rep


def ai_verdict(flags: list[dict], rep: dict | None, model: dict | None,
               fcfg: dict) -> dict:
    """三层证据 → 每图结论 {level, generator, ids[], basis[]}。
    confirmed：可信 C2PA 签名且来源为 AI；declared：国标 Label=1 / SDXL 水印 /
    参数块 / 生成器名 / 凭证声明 AI 来源；likely：Label=2 或像素模型高分；
    suspect：Label=3 或像素模型中等；none。"""
    level = rep["level"] if rep else "none"
    summary = (rep or {}).get("summary") or {}
    generator = summary.get("generator", "") if level != "none" else ""
    ids = list(summary.get("ids") or [])
    # basis 只列支撑结论的证据：凭证类须声明了 AI 来源（真实拍摄的凭证被改是编辑
    # 证据，不是 AI 证据）；Label=2/3 的国标标签支撑 likely/suspect
    basis = [f["type"] for f in flags
             if f["type"] in ("aigc_label", "gen_params", "ai_generated_tag", "c2pa_valid")
             or (f["type"] in ("c2pa_tampered", "c2pa_manifest")
                 and set(f.get("source_types") or ()) & cfi.AI_SOURCE_TYPES)]
    wm = next((f for f in flags if f["type"] == "sdxl_watermark"), None)
    if wm is not None:
        if _LV[level] < _LV["declared"]:
            level = "declared"
        generator = generator or "Stable Diffusion XL"
        ids.append(dict(kind="sdxl_watermark", label="SDXL 隐形水印",
                        value=f"{wm['nbits']} 位载荷误码 {wm['ber']}（{wm['mode']}）"))
        basis.append("sdxl_watermark")
    if model is not None:
        lv = "likely" if model["prob"] >= float(fcfg.get("pixel_thr_high", 0.9)) else "suspect"
        if _LV[lv] > _LV[level]:
            level = lv
        basis.append("ai_model")
    return dict(level=level, generator=generator, ids=ids, basis=sorted(set(basis)))


def _ela_analysis(img: np.ndarray, save_to: Path) -> tuple[dict, bool]:
    """ELA：Q90 重存差值。拼接/修饰区在重压缩下误差结构异于周边。
    返回 (flag, 疑似)。证据图写入 save_to。"""
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        return dict(), False
    reimg = cv2.imdecode(buf, cv2.IMREAD_COLOR).astype(np.float32)
    diff = np.abs(img.astype(np.float32) - reimg).mean(axis=2)
    disp = np.clip(diff * 12.0, 0, 255).astype(np.uint8)
    disp = cv2.applyColorMap(disp, cv2.COLORMAP_JET)
    sd.imwrite_cn(save_to, disp)
    med = float(np.median(diff))
    p99 = float(np.percentile(diff, 99))
    # 块级误差双峰性：大片低误差区（被抹平/重压缩）+ 高误差原区域共存 → 可疑
    h, w = diff.shape
    bh = max(8, h // 64); bw = max(8, w // 64)
    blocks = diff[:h // bh * bh, :w // bw * bw].reshape(h // bh, bh, w // bw, bw)
    bstd = blocks.mean(axis=(1, 3)).ravel()
    low_frac = float((bstd < med * 0.35).mean())
    suspicious = p99 > 14 and low_frac > 0.12
    return dict(type="ela_anomaly", confidence=round(min(0.85, low_frac * 2.2), 2),
                detail=f"ELA 误差分布异常（低误差块占比 {low_frac*100:.0f}%，"
                       f"P99 误差 {p99:.1f}）", evidence=str(save_to)), suspicious


def _noise_inconsistency(img: np.ndarray, save_to: Path) -> tuple[dict, bool]:
    """噪声残差一致性：传感器噪声应空间近似平稳；拼接/生成/重采样区残差
    结构突变。返回 (flag, 疑似)。证据图写入 save_to。"""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    den = cv2.medianBlur(gray.astype(np.uint8), 5).astype(np.float32)
    res = gray - den
    res -= res.mean()
    disp = np.clip(np.abs(res) * 6, 0, 255).astype(np.uint8)
    sd.imwrite_cn(save_to, cv2.applyColorMap(disp, cv2.COLORMAP_VIRIDIS))
    h, w = res.shape
    bh = max(8, h // 48); bw = max(8, w // 48)
    blocks = np.abs(res)[:h // bh * bh, :w // bw * bw].reshape(
        h // bh, bh, w // bw, bw).mean(axis=(1, 3)).ravel()
    if blocks.size < 16:
        return dict(), False
    q1, q3 = np.percentile(blocks, [25, 75])
    spread = float((q3 - q1) / max(np.median(blocks), 1e-3))
    suspicious = spread > 1.6
    return dict(type="noise_inconsistency",
                confidence=round(float(np.clip((spread - 0.8) * 0.7, 0.0, 0.8)), 2),
                detail=f"噪声残差空间不一致（四分位距/中位数={spread:.2f}；"
                       f">1.6 提示局部拼接/生成平滑区）", evidence=str(save_to)), suspicious


def _freq_ai_suspect(img: np.ndarray) -> tuple[dict, bool]:
    """频域周期峰：扩散模型上采样会在径向谱引入周期性毛刺（启发式，
    置信度中等；深度模型接口见 run_ai_model）。"""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    h, w = gray.shape
    log = np.log1p(cv2.dct(cv2.resize(gray, (512, 512))))
    mag = np.abs(log)
    f = np.fft.rfftfreq(512)
    spec = mag.mean(axis=0)
    smooth = np.convolve(spec, np.ones(15) / 15, mode="same")
    peaks = (spec - smooth) > (0.25 * spec.std() + 0.4)
    n_peaks = int(peaks[int(len(f) * 0.2):].sum())
    suspicious = n_peaks >= 3
    return dict(type="ai_freq_suspect", confidence=round(min(0.6, 0.15 * n_peaks), 2),
                detail=f"频域高频段检测到 {n_peaks} 个周期峰"
                       f"（扩散类生成图常见特征，启发式）"), suspicious


def _jpeg_recompress(img: np.ndarray, was_jpeg: bool) -> tuple[dict, bool]:
    """JPEG 重压缩曲线：对 JPEG 原件沿 Q=55..95 重存，误差曲线若在某一 Q
    处出现显著凹陷（该 Q 即首压质量，凹陷=经历二次不同质量压缩）。"""
    if not was_jpeg:
        return dict(), False
    errs = []
    for q in range(55, 96, 5):
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])
        if not ok:
            return dict(), False
        reimg = cv2.imdecode(buf, cv2.IMREAD_COLOR).astype(np.float32)
        errs.append(float(np.abs(img.astype(np.float32) - reimg).mean()))
    arr = np.array(errs)
    # 单调递减为正常；局部极小=可疑
    mono = np.all(np.diff(arr) <= 0.15)
    suspicious = (not mono) and arr.max() > 2.0
    return dict(type="jpeg_recompress", confidence=0.55 if suspicious else 0.1,
                detail="JPEG 误差-质量曲线非单调，疑似多次重压缩/局部替换"
                       if suspicious else "重压缩曲线正常"), suspicious


def run_ai_model(img: np.ndarray, model_dir: Path, fcfg: dict | None = None) -> dict | None:
    """像素鉴定：委托 cc_forensic_ai（models/<名>/manifest.json + ONNX）。无模型 /
    未装 onnxruntime / 概率低于门槛 → None（启发式兜底，行为与无模型时一致）。"""
    fcfg = fcfg or ccc.DEFAULTS["forensic"]
    return cfa.run_pixel_model(img, Path(model_dir), str(fcfg.get("pixel_model") or ""),
                               thr=float(fcfg.get("pixel_thr", 0.5)))


def forensic_analyze(rec: dict, outdir: Path, model_dir: Path,
                     fcfg: dict | None = None) -> dict:
    """单图取证：启发式（ELA/噪声/频域/重压缩）+ 标识层（C2PA·国标 AIGC·参数块）
    + 水印层（SDXL）+ 像素层（可插拔模型）→ flags + ai_verdict。无 RNG。"""
    fcfg = fcfg or ccc.DEFAULTS["forensic"]
    # P1-B：优先走共享像素缓存（抽图趟已回填媒体副本）；缓存层异常不应让
    # 取证失败，回落 _imread_any（未 configure 时 ccp.pixels 本就等价直读）。
    try:
        img = ccp.pixels(Path(rec["path"]))[0]
    except Exception:  # noqa: BLE001
        img = _imread_any(Path(rec["path"]))
    if img is None:
        return dict(image_id=rec["id"], flags=[], ai_model=None,
                    ai_verdict=ai_verdict([], None, None, fcfg))
    ev_dir = outdir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    flags: list[dict] = []
    sus_any = False
    fl, s = _ela_analysis(img, ev_dir / f"ela_{rec['id']}.png")
    if fl:
        flags.append(fl); sus_any |= s
    fl, s = _noise_inconsistency(img, ev_dir / f"noise_{rec['id']}.png")
    if fl:
        flags.append(fl); sus_any |= s
    fl, s = _freq_ai_suspect(img)
    if fl:
        flags.append(fl); sus_any |= s
    was_jpeg = (rec.get("origin") is None
                and Path(rec.get("path_display_original", rec["path"]))
                .suffix.lower() in (".jpg", ".jpeg", ".jfif"))
    fl, s = _jpeg_recompress(img, was_jpeg)
    if fl:
        flags.append(fl); sus_any |= s
    # 标识层（原始字节；文档内嵌件也查）
    raw = read_raw(rec)
    id_flags, rep = _identity_flags(raw, rec.get("origin"), fcfg, model_dir)
    flags.extend(id_flags)
    # 水印层（像素；<256px 的图 diffusers 不嵌，模块内直接跳过）
    if fcfg.get("watermark", True):
        hit = cfw.detect_watermarks(img, deep=bool(fcfg.get("watermark_deep", True)))
        if hit is not None:
            flags.append(dict(type="sdxl_watermark", confidence=hit["confidence"],
                              detail=hit["detail"], payload=hit["payload"], ber=hit["ber"],
                              nbits=hit["nbits"], mode=hit["mode"], blocks=hit["blocks"]))
    # 像素层
    model = run_ai_model(img, model_dir, fcfg)
    if model is not None:
        flags.append(model)
    # 数值类 flag 只保留 conf≥0.3（0/低置信条目只制造噪音）；分类标签
    # （元数据/凭证/水印/模型）是"有或无"的事实，恒保留
    flags = [f for f in flags
             if f.get("confidence", 0) >= 0.3 or f["type"] in _CATEGORICAL]
    verdict = ai_verdict(flags, rep, model, fcfg)
    suspicious = (sus_any or model is not None
                  or verdict["level"] in ("confirmed", "declared", "likely", "suspect")
                  or any(f["type"] == "c2pa_tampered" for f in flags))
    return dict(image_id=rec["id"], flags=flags,
                ai_model=model, ai_verdict=verdict, suspicious=bool(suspicious))


# ---------------------------------------------------------------- 相似比对（文件内 + 跨文件）

_RATIO_KEYS = ("natural_ratio", "content_ratio", "overlay_ratio",
               "flat_ratio", "strong_px")


def _mask_pass(records: list[dict], cfg: dict,
               threads: int = 1, disk=None, ns: str = "") -> dict[int, dict]:
    """掩膜预处理趟（阶段 3）：逐图扩展自然掩膜，比率与 low_info 写回
    记录（→资产报告/统计），keep 掩膜打包缓存（packbits，30MP≈4MB）
    供 intra（detect_whole 注入）与 simil（关键点过滤+NCC exclude）复用。
    线程并行：natural_mask 全程 cv2/numpy 重载（释放 GIL），逐记录独立
    （无 RNG），结果与串行逐位一致。
    磁盘层（T31）：掩膜是"同输入×同[mask]参数必同输出"的确定性产物，
    以 (fkey=媒体文件字节 sha, 参数摘要) 为键缓存——调参重跑（改 NCC
    阈值/最小内点不触碰掩膜）直接命中，免去 32MP 图 ~3s/张。"""
    def _one(r: dict):
        img, alpha = ccp.pixels(Path(r["path"]))
        if img is None:
            return None
        fkey = r.get("fkey")
        if disk is not None and ns and fkey:
            d = disk.load(fkey, "mask", ns)
            if d is not None:
                h, w = int(d["shape"][0]), int(d["shape"][1])
                keep = np.unpackbits(d["keepbits"]).astype(bool)[:h * w] \
                    .reshape(h, w)
                ratios = {k: (int(v) if k == "strong_px" else float(v))
                          for k, v in zip(_RATIO_KEYS, d["ratios"])}
                mi = dict(keep=keep, low_info=bool(d["low_info"]),
                          ratios=ratios)
                _apply_mask(r, mi)
                return _pack_entry(mi)
        mi = ccf.natural_mask(img, alpha, cfg)
        if disk is not None and ns and fkey:
            disk.save(fkey, "mask", ns,
                      keepbits=np.packbits(mi["keep"], axis=None),
                      shape=np.int32(mi["keep"].shape),
                      low_info=np.bool_(mi["low_info"]),
                      ratios=np.float64([mi["ratios"][k] for k in _RATIO_KEYS]))
        _apply_mask(r, mi)
        return _pack_entry(mi)

    def _apply_mask(r: dict, mi: dict) -> None:
        r["natural_ratio"] = mi["ratios"]["natural_ratio"]
        r["content_ratio"] = mi["ratios"]["content_ratio"]
        r["overlay_ratio"] = mi["ratios"]["overlay_ratio"]
        r["low_info"] = mi["low_info"]
        if mi["low_info"]:
            emit("info", 0, f"低信息图（图表/文本类为主，仅哈希/全局层）: {r['name']}")

    def _pack_entry(mi: dict) -> dict:
        return dict(
            low_info=mi["low_info"],
            packed=np.packbits(mi["keep"], axis=None),
            shape=mi["keep"].shape)

    store: dict[int, dict] = {}
    for r, e in zip(records, ccp.map_lim(_one, records, threads)):
        if e is not None:
            store[r["id"]] = e
    return store


def _unpack_mask(entry: dict) -> np.ndarray:
    return np.unpackbits(entry["packed"]).astype(bool)[:entry["shape"][0]
                                                          * entry["shape"][1]
                                                          ].reshape(entry["shape"])


def _feature_cache(records: list[dict], cfg: dict,
                   mask_store: dict[int, dict] | None = None,
                   pair_cache=None, threads: int = 1) -> dict[int, tuple]:
    """每图一次：best_channel + 扩展掩膜前置门（cc_features.pair_gate
    统一实现），供相似比对复用。feats[id] = (ch, mask_u8)——mask_u8 同时
    用于 sd.sift_match 关键点过滤与 NCC exclude；pair_cache 提供时门控
    关键点计数走 per-image 缓存（顺带预热 best 通道特征，后续终验直接命中）。"""
    def _one(r: dict):
        mi = None
        if mask_store and r["id"] in mask_store:
            e = mask_store[r["id"]]
            mi = dict(low_info=e["low_info"], keep=_unpack_mask(e))
        img, alpha = ccp.pixels(Path(r["path"]))
        if img is None:
            return None
        if mi is None:
            mi = ccf.natural_mask(img, alpha, cfg)   # 回退分支同样带 alpha（T28c）
        return ccf.pair_gate(img, cfg, mi, pair_cache, r["path"])
    cache = {}
    for r, feat in zip(records, ccp.map_lim(_one, records, threads)):
        if feat is not None:
            cache[r["id"]] = feat
    return cache


def _bbox_iou(p1: np.ndarray, p2: np.ndarray) -> float:
    """内点集包围盒 IoU——跨通道组合的簇去重（同一真簇在 gray 与 B 里
    各发现一次，变换/内点几乎重合）。"""
    a = (p1[:, 0].min(), p1[:, 1].min(), p1[:, 0].max(), p1[:, 1].max())
    b = (p2[:, 0].min(), p2[:, 1].min(), p2[:, 0].max(), p2[:, 1].max())
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * \
        max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - ix
    return ix / ua if ua > 0 else 0.0


# 频带匹配的额外模糊档（目标像素；叠加在基础 σ=1 之上）与错位搜索范围。
# 2.5px 封顶：再宽的频带已到"低频布局相似"的区间（与 T28d 粗扫标定一致），
# 重度降采样的缩略图宁可不判 verified。
_BAND_SIGMAS = (1.0, 1.5, 2.5)
_SHIFTS9 = tuple((dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
# 细簇验证区的逐级外扩量（目标像素）。由小到大，取第一个够证据的最小区域。
_HULL_PADS = (4, 8, 12, 16, 24, 32)


def _dilate_poly(poly: np.ndarray, pad: int, w: int, h: int):
    """多边形外扩 pad 像素（椭圆结构元），返回外扩后的最大外轮廓（裁剪到画面）。"""
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [np.round(poly).astype(np.int32)], 255)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * int(pad) + 1, 2 * int(pad) + 1))
    m = cv2.dilate(m, k)
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    c = max(cnts, key=cv2.contourArea).reshape(-1, 2).astype(np.float32)
    return sd.clip_poly_rect(c, w, h)


def _local_scale(M: np.ndarray, pt) -> float:
    """M 在 pt 处的局部缩放 sqrt|det J|（目标像素 / 源像素）。"""
    M = np.asarray(M, np.float64)
    if M.shape != (3, 3):
        return float(np.sqrt(abs(M[0, 0] * M[1, 1] - M[0, 1] * M[1, 0])))
    a, b, c, d, e, f, g, h = (M[0, 0], M[0, 1], M[0, 2], M[1, 0], M[1, 1],
                              M[1, 2], M[2, 0], M[2, 1])
    X, Y = float(pt[0]), float(pt[1])
    w = g * X + h * Y + 1.0
    x = (a * X + b * Y + c) / w
    y = (d * X + e * Y + f) / w
    return float(np.sqrt(abs((a - x * g) * (e - y * h) - (b - x * h) * (d - y * g)))
                 / abs(w))


def _verify_cross_region(chA, chB, imgA, imgB, M, Minv, polyB, polyA,
                         forbid_a, forbid_b, min_px, ncc_thr, rank_offset,
                         threads) -> tuple:
    """图间单簇在一个验证区上的像素验证：双向 + 频带/错位级联，未过闸时
    逐级加码、过闸即停。返回 (ncc, rank, how)——how 是产出所报分数的配置
    （审计用，写入结果的 verify_path）；证据不足时 (None, None, "")。
    为什么双向（2026-11-24）：结构像素恒按"目标图"的拉普拉斯响应选取，分数
    因此不对称——目标图里仅它独有的覆盖物（标注框、文字）会抢占结构像素把
    相关拖垮（图片1↔图片2：以缩小版为目标 0.71，以原分辨率图为目标 0.97）。
    两个方向各验一次、取更优者：真实副本总有一侧的选点不被劫持。
    级联（每级只在上一级未过闸时执行；0、2 两级即改动前的全部行为）：
      0  正向 · 门控通道 · 原生频带       1  反向 · 门控通道 · 原生频带
      2  正向 B/G/R 九通道（同图内 ⑧b）  3  反向 B/G/R 九通道
      4  频带匹配（只模糊较锐的一侧）+ ±1px 错位搜索
    择优沿用多通道复验的规则（NCC 或秩相关高出 0.02 才替换），配置顺序固定，
    结果确定。模糊阶梯（T28d，封顶 candidate）由调用方在末尾执行。"""
    ncc = rank = None
    how = ""

    def take(n2, r2, tag):
        nonlocal ncc, rank, how
        if n2 is not None and ((ncc is None) or (n2 > ncc + 0.02)
                               or (r2 is not None and rank is not None
                                   and r2 > rank + 0.02)):
            ncc, rank, how = n2, r2, tag

    def passed():
        return ccm.dual_gate(ncc, rank, ncc_thr, rank_offset)[0] == ccm.VERIFIED

    take(*sd.structure_correlations(chA, chB, M, polyB, exclude=forbid_b,
                                    min_px=min_px), "fwd")
    if not passed():
        take(*sd.structure_correlations(chB, chA, Minv, polyA, exclude=forbid_a,
                                        min_px=min_px), "rev")
    has_bgr = (imgA is not None and imgB is not None
               and imgA.ndim == 3 and imgB.ndim == 3)
    if not passed() and has_bgr:
        combos = [(cn, cm) for cn in "BGR" for cm in "BGR"]
        for (cn, cm), (ncc2, rank2) in zip(combos, ccp.map_lim(
                lambda cc: sd.structure_correlations(
                    imgA[:, :, "BGR".index(cc[0])],
                    imgB[:, :, "BGR".index(cc[1])],
                    M, polyB, exclude=forbid_b, min_px=min_px),
                combos, threads)):
            take(ncc2, rank2, f"fwd:{cn}->{cm}")
    if not passed() and has_bgr:
        combos = [(cn, cm) for cn in "BGR" for cm in "BGR"]
        for (cn, cm), (ncc2, rank2) in zip(combos, ccp.map_lim(
                lambda cc: sd.structure_correlations(
                    imgB[:, :, "BGR".index(cc[0])],
                    imgA[:, :, "BGR".index(cc[1])],
                    Minv, polyA, exclude=forbid_a, min_px=min_px),
                combos, threads)):
            take(ncc2, rank2, f"rev:{cn}->{cm}")
    if not passed():
        # 频带匹配 + 错位搜索。跨分辨率的副本两侧清晰度不同：把较锐的一侧
        # 模糊到另一侧的频带再比（哪一侧更锐由基础频带下掩膜内的拉普拉斯
        # 能量判定）。缩放 ≠ 1 时几何在低分辨率图上约 0.3~0.5px 的定位误差
        # 到了高分辨率图上就是 1px 量级——最后在最优频带上做 ±1px 错位搜索
        # （零错位 NCC ≥ 0.45 才值得搜：错位不可能把 <0.45 抬过 0.8）。
        A = ({c: imgA[:, :, "BGR".index(c)] for c in "BGR"} if has_bgr else {"g": chA})
        B = ({c: imgB[:, :, "BGR".index(c)] for c in "BGR"} if has_bgr else {"g": chB})
        probe = sd.correlation_grid(A, B, M, polyB, exclude=forbid_b, min_px=min_px)
        ea, eb = probe["hf_src"], probe["hf_tgt"]
        if ea is not None and eb is not None:
            fwd = dict(src="A", tgts=B, M=M, poly=polyB, exclude=forbid_b, d="fwd",
                       scale=_local_scale(M, np.asarray(polyB, np.float64).mean(axis=0)))
            rev = dict(src="B", tgts=A, M=Minv, poly=polyA, exclude=forbid_a, d="rev",
                       scale=_local_scale(Minv, np.asarray(polyA, np.float64).mean(axis=0)))
            calls = []
            if ea > 1.5 * eb:        # A 更锐：正向给 A 预模糊（warp 前抗混叠），反向给目标 A 后模糊
                calls += [dict(fwd, mode="pre", u=u, post_blurs=(0.0,)) for u in _BAND_SIGMAS]
                calls.append(dict(rev, mode="post", u=0.0, post_blurs=_BAND_SIGMAS))
            elif eb > 1.5 * ea:      # B 更锐：对称处理
                calls.append(dict(fwd, mode="post", u=0.0, post_blurs=_BAND_SIGMAS))
                calls += [dict(rev, mode="pre", u=u, post_blurs=(0.0,)) for u in _BAND_SIGMAS]
            else:                    # 清晰度相当：只做错位搜索
                calls += [dict(fwd, mode="base", u=0.0, post_blurs=(0.0,)),
                          dict(rev, mode="base", u=0.0, post_blurs=(0.0,))]

            def _grid(call, shifts, pair=None):
                """一次网格评估；pair=(源通道, 目标通道) 时只算这一对通道。"""
                src_img = A if call["src"] == "A" else B
                keys = [pair[0]] if pair else list(src_img)
                if call["mode"] == "pre":
                    sig = call["u"] / max(call["scale"], 1e-6)
                    srcs = {k: cv2.GaussianBlur(src_img[k], (0, 0), sig) for k in keys}
                else:
                    srcs = {k: src_img[k] for k in keys}
                tgts = {pair[1]: call["tgts"][pair[1]]} if pair else call["tgts"]
                g = sd.correlation_grid(srcs, tgts, call["M"], call["poly"],
                                        exclude=call["exclude"], min_px=min_px,
                                        post_blurs=call["post_blurs"], shifts=shifts)
                head = f"band:{call['d']}:{call['mode']}{call['u']:g}"
                return [(f"{head}:{sn}->{tn}"
                         + ("" if sh == (0, 0) else f"@{sh[0]},{sh[1]}"),
                         sb, sn, tn, n2, r2)
                        for (sn, tn, sb, sh, n2, r2) in g["rows"]]

            best = None            # (ncc, 调用, 源通道, 目标通道, σ后)
            for call, res in zip(calls, ccp.map_lim(          # map 保序
                    lambda cl: _grid(cl, ((0, 0),)), calls, threads)):
                for _tag, sb, sn, tn, n2, r2 in res:
                    take(n2, r2, _tag)
                    if n2 is not None and (best is None or n2 > best[0]):
                        best = (n2, call, sn, tn, sb)
            if not passed() and best is not None and ncc is not None and ncc >= 0.45:
                _n, call, sn, tn, sb = best
                for _tag, _sb, _sn, _tn, n2, r2 in _grid(
                        dict(call, post_blurs=(sb,)), _SHIFTS9, pair=(sn, tn)):
                    take(n2, r2, _tag)
    return ncc, rank, how


def similar_pair_multi(fa: tuple, fb: tuple, min_inliers: int = 16,
                       ncc_thr: float = 0.8, rank_offset: float = 0.05,
                       imgA: np.ndarray | None = None,
                       imgB: np.ndarray | None = None,
                       max_clusters: int = 6, pairfeats=None,
                       use_cuda: bool = False, runner=None,
                       threads: int = 1) -> list[dict]:
    """两图相似终验（多簇版，T28）：sd.pair_clusters 迭代抽簇，每簇独立
    过 Pearson/Spearman 双闸 + 多通道复验 + 区域增长，坐标折回原图。
    图间的局部重复（子区复用）自此与图内同等可见——单簇版会把唯一一次
    RANSAC 锁在高自相似点云的错误全局共识上（T16），真子区匹配被吸收。
    feats 元组 = (ch, mask_u8)；imgA/imgB（可选 BGR）供失败簇的 B/G/R
    九通道复验；双侧均 <0.4MP 的小图对先 2× 升采样（T26 同法）。
    性能参数（2026-09-29）：pairfeats=(bundleA, bundleB)——cc_features
    PairFeatureCache 的 per-image 特征束（通道惰性检测），提供时
    pair_clusters 跳过现场检测（结果逐位一致）；use_cuda——精确 KNN 设备
    （仅主进程）；runner——重启作业调度器（进程池）；threads——簇内
    复验（九通道/模糊阶梯）的并行度。
    返回载荷列表（按内点数降序，verified 与 rejected 都在——调用方决定
    取舍：verified 全收，rejected 每对只保留最优一条作近失证据）。"""
    chA0, maskA0 = fa
    chB0, maskB0 = fb
    hA, wA = chA0.shape[:2]
    hB, wB = chB0.shape[:2]
    # 小图对升采样：两侧同倍缩放保持相对尺度（只升一侧会破坏尺度对齐）
    up = 2 if (hA * wA < 400_000 and hB * wB < 400_000) else 1
    if up > 1:
        chA = cv2.resize(chA0, (wA * up, hA * up), interpolation=cv2.INTER_CUBIC)
        chB = cv2.resize(chB0, (wB * up, hB * up), interpolation=cv2.INTER_CUBIC)
        maskA = cv2.resize(maskA0, (wA * up, hA * up),
                           interpolation=cv2.INTER_NEAREST) if maskA0 is not None else None
        maskB = cv2.resize(maskB0, (wB * up, hB * up),
                           interpolation=cv2.INTER_NEAREST) if maskB0 is not None else None
        if imgA is not None:
            imgA = cv2.resize(imgA, (wA * up, hA * up), interpolation=cv2.INTER_CUBIC)
        if imgB is not None:
            imgB = cv2.resize(imgB, (wB * up, hB * up), interpolation=cv2.INTER_CUBIC)
    else:
        chA, chB, maskA, maskB = chA0, chB0, maskA0, maskB0
    # 几何发现通道组合（T28）：单靠两图各自的"全图最佳通道"会漏局部重复
    # ——局部内容所在通道未必是整图方差最大者（图片3 的 DAPI 信号在 B
    # 通道、整图最佳却是 gray；图内路径同教训"通道覆盖必须是 3"）。提供
    # BGR 原图时用同通道 4 组合（gray/B/G/R）各抽簇后跨组合去重；换色
    # 副本由逐簇多通道复验兜底。imgA/imgB 缺席时退回单通道发现。
    _mpx = 120 if up > 1 else None
    forbid = None if maskB is None else (maskB == 0)
    clusters: list[dict] = []
    if imgA is not None and imgB is not None \
            and imgA.ndim == 3 and imgB.ndim == 3:
        grayA = cv2.cvtColor(imgA, cv2.COLOR_BGR2GRAY)
        grayB = cv2.cvtColor(imgB, cv2.COLOR_BGR2GRAY)
        chansA = {"gray": grayA, "B": imgA[:, :, 0],
                  "G": imgA[:, :, 1], "R": imgA[:, :, 2]}
        chansB = {"gray": grayB, "B": imgB[:, :, 0],
                  "G": imgB[:, :, 1], "R": imgB[:, :, 2]}
        for cn in ("gray", "B", "G", "R"):
            fA = pairfeats[0].channel(cn) if pairfeats is not None else None
            fB = pairfeats[1].channel(cn) if pairfeats is not None else None
            found = sd.pair_clusters(chansA[cn], chansB[cn], min_inliers,
                                     maskA, maskB, max_clusters=max_clusters,
                                     featsA=fA, featsB=fB, use_cuda=use_cuda,
                                     runner=runner)
            for c in found:
                c["channel"] = f"{cn}->{cn}"
            clusters.extend(found)
            if len(clusters) >= max_clusters * 2:
                break
            # 早停：已有簇通过像素终验时不再尝试其余通道组合（多数真命中
            # gray 就能发现；换色副本才需要后面组合——它们另有逐簇复验兜底）
            if found and any(
                    ccm.dual_gate(
                        *sd.structure_correlations(
                            chansA[cn], chansB[cn], c["M"],
                            sd.clip_poly_rect(sd.transform_points(
                                c["M"], np.array(
                                    [[0, 0], [chansA[cn].shape[1], 0],
                                     [chansA[cn].shape[1], chansA[cn].shape[0]],
                                     [0, chansA[cn].shape[0]]], np.float32)),
                                chansB[cn].shape[1], chansB[cn].shape[0]),
                            exclude=forbid, min_px=_mpx),
                        ncc_thr, rank_offset)[0] == ccm.VERIFIED
                    for c in found if c["variant"] == "direct"):
                break
    else:
        clusters = sd.pair_clusters(chA, chB, min_inliers, maskA, maskB,
                                    max_clusters=max_clusters,
                                    use_cuda=use_cuda, runner=runner)
    # 跨组合去重：同一真簇会在多个通道组合里被重复发现（gray 与 B 等）。
    # 按内点数降序，保留与已选簇（同变体）双侧内点包围盒 IoU 均 <0.3 者。
    clusters.sort(key=lambda c: -c["inliers"])
    kept: list[dict] = []
    for c in clusters:
        dup = False
        for k in kept:
            if k["variant"] != c["variant"]:
                continue
            if (_bbox_iou(c["p1"], k["p1"]) > 0.3
                    and _bbox_iou(c["p2"], k["p2"]) > 0.3):
                dup = True
                break
        if not dup:
            kept.append(c)
    clusters = kept[:max_clusters]
    if not clusters:
        return []
    hA2, wA2 = chA.shape[:2]
    hB2, wB2 = chB.shape[:2]
    cornersA = np.array([[0, 0], [wA2, 0], [wA2, hA2], [0, hA2]], np.float32)
    cornersB = np.array([[0, 0], [wB2, 0], [wB2, hB2], [0, hB2]], np.float32)
    forbid_a = None if maskA is None else (maskA == 0)
    # P1-B：同图对内的模糊阶梯结果缓存（sigma -> (bA, bB)）。多个未过闸簇
    # 都要复验时，chA/chB 与 sigma 完全相同，GaussianBlur 结果可逐位复用。
    # 键只有 4/8/16 三档；32MP 每个通道 uint8 约 32MB，最多 3×2 个数组
    # (~194MB)，与改动前 map_lim 三 sigma 并发计算时的瞬时峰值同量级。
    blur_cache: dict[float, tuple[np.ndarray, np.ndarray]] = {}
    payloads = []
    for c in clusters:
        Minv = sd.invert_model(c["M"])
        if Minv is None:
            continue
        polyB = sd.clip_poly_rect(sd.transform_points(c["M"], cornersA), wB2, hB2)
        polyA = sd.clip_poly_rect(sd.transform_points(Minv, cornersB), wA2, hA2)
        if polyA is None or polyB is None:
            continue
        # 验证区 = 内点凸包（2026-11-24，与图内路径同约定）。旧实现只验"源图
        # 四角经 M 映射"的整幅足迹：局部重复时足迹里大半是不重复的内容，NCC
        # 被稀释到闸下——同分辨率把一块区域原样贴进另一张图，带真值评测 12 例
        # 0 检出。凸包只覆盖几何一致的内点所在，即真正重复的那块。
        # 细长簇（印迹条带、窄条面板、旋转 90° 的条带）的内点凸包只有几十 px
        # 宽，结构像素不足下限：此时沿凸包**逐级小步外扩**（pad 4~32px），取
        # 第一个够证据的最小区域——外扩越多混入的不重复内容越多（实测
        # translate_220_1：pad 8 时 NCC 0.9997，pad 48 跌到 0.81）。
        # 全部外扩档仍证据不足时回退整幅足迹：稀疏荧光裁剪的关键点只落在少数
        # 亮斑上，整幅足迹还能给出结论。
        # 能这样做的前提是抽簇已过投影退化闸（sd._pair_restart_kernel）：扇形
        # 假共识的内点凸包单独看会给出 0.87 的虚假高相关。
        polyB_h = sd.clip_poly_rect(
            cv2.convexHull(c["p2"].astype(np.float32)).reshape(-1, 2), wB2, hB2)
        polyA_h = sd.clip_poly_rect(
            cv2.convexHull(c["p1"].astype(np.float32)).reshape(-1, 2), wA2, hA2)
        regions = [(polyB, polyA)]
        if polyA_h is not None and polyB_h is not None:
            regions.insert(0, (polyB_h, polyA_h))
            for pad in _HULL_PADS:
                pb = _dilate_poly(polyB_h, pad, wB2, hB2)
                pa = _dilate_poly(polyA_h, pad, wA2, hA2)
                if pb is not None and pa is not None:
                    regions.insert(1, (pb, pa))     # 由小到大排在整幅足迹之前
        ncc = rank = how = None
        for polyB, polyA in regions:
            ncc, rank, how = _verify_cross_region(
                chA, chB, imgA, imgB, c["M"], Minv, polyB, polyA,
                forbid_a, forbid, _mpx, ncc_thr, rank_offset, threads)
            if ncc is not None:
                break
        level, _ = ccm.dual_gate(ncc, rank, ncc_thr, rank_offset)
        # 降质副本模糊复验（T28d）：高倍缩小/重压缩的同视野副本在原生分辨
        # 率上 NCC 崩塌（图片2 框内子区 8-16× 缩放渲染实测 0.33，σ16 匹配
        # 模糊度后 0.53）；未过闸的簇用递增 σ 双侧同模糊重算 NCC 取最优。
        # 真低频结构从中受益，点云噪声共识不受（无低频对齐），有判别力。
        # 模糊通道封顶 candidate——低频一致是"同内容"的中等证据，不冒充
        # 像素级 verified。
        blur_ncc = None
        if level != ccm.VERIFIED and ncc is not None and ncc >= 0.15:
            def _blur(sigma):
                hit = blur_cache.get(sigma)
                if hit is None:
                    hit = (cv2.GaussianBlur(chA, (0, 0), sigma),
                           cv2.GaussianBlur(chB, (0, 0), sigma))
                    blur_cache[sigma] = hit
                bA, bB = hit
                return sd.structure_correlations(
                    bA, bB, c["M"], polyB, exclude=forbid, min_px=_mpx)
            blur_rank = None
            blur_how = ""
            for sigma, (n2, r2) in zip((4.0, 8.0, 16.0),
                                       ccp.map_lim(_blur, (4.0, 8.0, 16.0), threads)):
                if n2 is not None and (blur_ncc is None or n2 > blur_ncc):
                    blur_ncc, blur_rank = n2, r2
                    blur_how = f"blur:{sigma:g}"
            if blur_ncc is not None and blur_ncc > (ncc or -1):
                ncc, rank = blur_ncc, blur_rank if blur_rank is not None else rank
                how = blur_how
                level, _ = ccm.dual_gate(ncc, rank, ncc_thr, rank_offset)
                if level == ccm.VERIFIED:
                    level = ccm.CANDIDATE   # 模糊通道封顶：不给像素级结论
        grown = None
        if level == ccm.VERIFIED:
            # 双向区域增长互相独立（无 RNG），并行计算
            polyB_g, polyA_g = ccp.map_lim(
                lambda t: sd.grow_region(t[0], t[1], t[2], t[3]),
                [(chA, chB, c["M"], polyB), (chB, chA, Minv, polyA)],
                min(2, threads))
            grown = polyB_g is not None or polyA_g is not None
            if polyB_g is not None:
                polyB = polyB_g
            if polyA_g is not None:
                polyA = polyA_g
        if up > 1:
            k = 1.0 / up
            M_out = sd._unscale_matrix(np.asarray(c["M"]), k)
            polyA, polyB = polyA * k, polyB * k
            p1, p2 = c["p1"] * k, c["p2"] * k
        else:
            M_out = c["M"]
            p1, p2 = c["p1"], c["p2"]
        step = max(1, len(p1) // 300)
        payloads.append(dict(
            inliers=int(c["inliers"]), model=c["model"], variant=c["variant"],
            ncc=None if ncc is None else round(ncc, 4),
            rank=None if rank is None else round(rank, 4),
            overlap_a=round(sd.poly_area(polyA) / (wA * hA), 4),
            overlap_b=round(sd.poly_area(polyB) / (wB * hB), 4),
            matrix=np.asarray(M_out).tolist(),
            poly_a=[[float(v) for v in p] for p in polyA],
            poly_b=[[float(v) for v in p] for p in polyB],
            region_grown=grown,
            verify_path=how or "",     # 产出所报分数的验证配置（审计用）
            matches_sample=[[float(a[0]), float(a[1]), float(b[0]), float(b[1])]
                            for a, b in zip(p1[::step], p2[::step])][:300]))
    return payloads


def candidate_pairs(records: list[dict], feats: dict, cfg: dict):
    """候选生成·暴力策略（两层）：
    exact —— 全部资产对的内容哈希比对（O(n²) 字符串比较，低信息图同样
             参与身份判定：规格"只保留全局特征"=哈希层仍可用）；
    verify —— 仅对双方都有局部特征的资产对**全对**枚举。
    哈希/全局层只产候选、不做结论——verified 一律出自 similar_pair_multi 终验。
    阶段 4 的索引投票策略与本函数同接口互换（ARCHITECTURE.md §3.2/§3.3）。
    dHash 预筛已删除（2026-11-24）：它以固定 128 二值化，暗底/亮底为主的图
    整串为 0（18 张基准图 6 张全零），153 对里 147 对通过阈值 24——在本领域
    既不省时间也不提供保护，而在"整幅布局不同但共享一块内容"时反而可能把真
    候选挡在门外。候选收窄交给图间的投影退化闸与几何下限（实测图间 99% 的
    抽出簇是退化共识，那才是真正的浪费）。dhash 字段仍作为资产元数据保留
    （库的 source.json 存它，来源详情展示，审计用）。"""
    ids = [r["id"] for r in records if r["id"] in feats]
    for r in records:
        r.setdefault("dhash", ccf.dhash(_imread_any(Path(r["path"]))))
    by_id = {r["id"]: r for r in records}
    all_ids = [r["id"] for r in records]
    exact_pairs = []
    for i, a in enumerate(all_ids):
        for b in all_ids[i + 1:]:
            if by_id[a]["md5"] == by_id[b]["md5"]:
                exact_pairs.append(
                    (a, b, by_id[a]["src_file"] == by_id[b]["src_file"]))
    pairs = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if by_id[a]["md5"] == by_id[b]["md5"]:
                continue        # 身份对已在 exact 层报告
            pairs.append((a, b, by_id[a]["src_file"] == by_id[b]["src_file"]))
    return exact_pairs, pairs, by_id


def detect_similar(records: list[dict], feats: dict, cfg: dict,
                   pair_cache=None, use_cuda: bool = False, runner=None,
                   threads: int = 1) -> list[dict]:
    """文件内两两 + 跨文件两两：candidate_pairs（exact + 暴力两层）→
    similar_pair_multi 终验（多簇：局部重复每簇一条）。输出统一 MatchResult(kind=cross)：exact 身份 /
    verified / 几何近失 rejected。阈值全部来自 cfg。
    性能形态（2026-09-29）：verify 对并行编排（每对独立、无共享可变状态；
    像素/特征缓存线程安全，GPU KNN 在锁内串行，RANSAC 重启进进程池
    逐作业种子复位）——聚合按对序保序，结果与串行逐位一致。"""
    v = cfg["verify"]
    out = []
    exact_pairs, verify_pairs, by_id = candidate_pairs(records, feats, cfg)
    for a, b, same_file in exact_pairs:
        ra, rb = by_id[a], by_id[b]
        out.append(ccm.make_exact_match(
            "cross", ccm.make_side(a), ccm.make_side(b),
            ra["width"], ra["height"], rb["width"], rb["height"],
            same_file=same_file, result_id=f"s{len(out)}"))

    done = [0]
    lock = threading.Lock()
    n_pairs = len(verify_pairs)

    def _one(pair):
        a, b, same_file = pair
        ra, rb = by_id[a], by_id[b]
        imgA = ccp.pixels(Path(ra["path"]))[0]
        imgB = ccp.pixels(Path(rb["path"]))[0]
        pfa = pfb = None
        if pair_cache is not None and imgA is not None and imgB is not None:
            # 与 similar_pair_multi 同法的升采样判据（双侧均 <0.4MP）
            up = 2 if (ra["width"] * ra["height"] < 400_000
                       and rb["width"] * rb["height"] < 400_000) else 1
            pfa = pair_cache.bundle(ra["path"], imgA, feats[a][1], up,
                                    fkey=ra.get("fkey"))
            pfb = pair_cache.bundle(rb["path"], imgB, feats[b][1], up,
                                    fkey=rb.get("fkey"))
        payloads = similar_pair_multi(
            feats[a], feats[b], v["min_inliers"], v["ncc_thr"], v["rank_offset"],
            imgA=imgA if imgA is not None else None,
            imgB=imgB if imgB is not None else None,
            pairfeats=(pfa, pfb) if pfa is not None and pfb is not None else None,
            use_cuda=use_cuda, runner=runner, threads=threads)
        made_list = []
        rej_taken = False
        for res in payloads:
            made = ccm.make_match(
                "cross", ccm.make_side(a), ccm.make_side(b),
                model=res["model"], variant=res["variant"], matrix=res["matrix"],
                inliers=res["inliers"], ncc=res["ncc"], rank_ncc=res["rank"],
                poly_a=res["poly_a"], poly_b=res["poly_b"],
                overlap_frac_a=res["overlap_a"], overlap_frac_b=res["overlap_b"],
                region_grown=res["region_grown"],
                matches_sample=res["matches_sample"], same_file=same_file,
                ncc_thr=v["ncc_thr"], rank_offset=v["rank_offset"],
                extra={"verify_path": res.get("verify_path", "")})
            if made["verdict"]["level"] not in (ccm.VERIFIED, ccm.CANDIDATE):
                if rej_taken:
                    continue        # 每对只保留最优一条近失证据，防淹没
                rej_taken = True
            made_list.append(made)
        # result_id 在聚合阶段按序补号（线程内 len(out) 有竞态，不可用）
        with lock:
            done[0] += 1
            emit("stage", 0.62 + 0.23 * done[0] / max(n_pairs, 1),
                 f"图间终验 {done[0]}/{n_pairs}")
        return made_list

    # 保序聚合：result_id/输出顺序与串行版一致
    for made_list in ccp.map_lim(_one, verify_pairs, threads):
        for made in made_list:
            made["result_id"] = f"s{len(out)}"
            out.append(made)
    return out


# ---------------------------------------------------------------- 主流程

def main():
    import multiprocessing
    multiprocessing.freeze_support()   # PyInstaller 打包下 spawn 子进程必需
    ap = argparse.ArgumentParser(description="CopyCatch 检测引擎")
    ap.add_argument("--input", help="文件或目录（三类检测模式）")
    ap.add_argument("--outdir", required=True, help="结果输出目录")
    ap.add_argument("--modes", default="intra,simil,forensic,excel",
                    help="逗号分隔: intra,simil,forensic,excel（excel=数据核查，"
                         "只对 xlsx/xlsm/csv 生效，结果写 excel_checks 段；"
                         "输入里没有表格时该模式零开销、不写 excel_checks）")
    ap.add_argument("--excel-min-relation", type=int, default=None,
                    help="数据核查：关系类（列对偏移/整行平移/尾数一致）最小样本")
    ap.add_argument("--excel-min-stats", type=int, default=None,
                    help="数据核查：统计类（末位数字/随机指纹）最小样本")
    ap.add_argument("--excel-min-drift", type=int, default=None,
                    help="数据核查：等差漂移最小点数（≥3 个连续等差）")
    ap.add_argument("--excel-max-findings", type=int, default=None,
                    help="数据核查：每类结论输出条数上限")
    ap.add_argument("--excel-csv", action="store_true",
                    help="数据核查：把 .csv 也纳入（无公式与格式信息，只跑数值层）")
    ap.add_argument("--device", default="auto", choices=("auto", "cpu", "cuda"))
    ap.add_argument("--min-inliers", type=int, default=None,
                    help="几何簇最小内点数（缺省取配置 verify.min_inliers）")
    ap.add_argument("--ncc-thr", type=float, default=None,
                    help="像素验证 NCC 门槛（缺省取配置 verify.ncc_thr；"
                         "GUI 灵敏度控件经此覆盖，三路径同源）")
    ap.add_argument("--db", help="特征库目录（来源单元库 v2，配合下列库命令）")
    ap.add_argument("--index", help="[兼容别名] 等价 --db-import")
    ap.add_argument("--db-import", help="建库导入：文件/目录（一次导入=一个"
                                        "来源单元；--source-id 则追加既有来源）")
    ap.add_argument("--source-name", help="新建来源单元的名称")
    ap.add_argument("--source-id", help="追加导入的目标来源单元 id")
    ap.add_argument("--db-sources", action="store_true", help="列出来源单元")
    ap.add_argument("--db-source-detail", help="来源详情：图片列表（GUI 网格）")
    ap.add_argument("--db-remove", help="删除来源单元（仅删该来源，其他不受影响）")
    ap.add_argument("--db-verify", action="store_true", help="库一致性校验")
    ap.add_argument("--db-query", help="特征库以图查重：图片路径")
    ap.add_argument("--top-k", type=int, default=None,
                    help="缺省取配置 candidates.top_k")
    ap.add_argument("--config", help="TOML 配置文件（阈值外置；"
                                     "--write-config 生成模板）")
    ap.add_argument("--model-dir", help="像素鉴定模型目录（models/<名>/manifest.json +"
                                        "ONNX；缺省引擎旁 models/）。aigc_producers.json 也放这里")
    ap.add_argument("--write-config", help="生成配置模板到指定路径并退出")
    args = ap.parse_args()

    if args.write_config:
        p = ccc.write_template(args.write_config)
        od = Path(args.outdir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "results.json").write_text(
            json.dumps(dict(version=ccm.SCHEMA_VERSION, mode="write-config",
                            path=str(p)), ensure_ascii=False,
                       default=_json_default), encoding="utf-8")
        print(f"[配置] 模板已写入 {p}")
        return

    # 配置装载：内置默认 ← TOML 文件 ← CLI/GUI 显式覆盖（阶段 2，§7）
    cfg = ccc.load_config(args.config)
    if args.ncc_thr is not None:
        cfg["verify"]["ncc_thr"] = args.ncc_thr
    if args.min_inliers is not None:
        cfg["verify"]["min_inliers"] = args.min_inliers
    # 数据核查运行时覆盖（GUI 设置页 → 主进程 → 这里；与 ncc_thr 同优先级模型）
    for _k, _v in (("min_n_relation", args.excel_min_relation),
                   ("min_n_stats", args.excel_min_stats),
                   ("min_n_drift", args.excel_min_drift),
                   ("max_findings_per_type", args.excel_max_findings)):
        if _v is not None and _v > 0:
            cfg["excel"][_k] = int(_v)
    if args.excel_csv:
        cfg["excel"]["csv"] = True
    v = cfg["verify"]

    # 性能装配（[perf] 节，2026-09-29）：GPU 单持有者（主进程）+ 预热、
    # 像素/特征缓存、线程与进程池规模。CLI --device 优先于 perf.device。
    perf = cfg["perf"]
    threads = perf["threads"] or ccp.auto_threads()
    ccp.configure(pixel_cache_mb=perf["pixel_cache_mb"])
    use_cuda = ccp.use_cuda(args.device)

    # 内存自适应档位（P0-B）：32MP 并发 SIFT 实测峰值 33GB，低内存机器按
    # 档位降 SIFT/cv2 线程防 OOM。high 档 = 改动前行为（sift=auto、OpenCV
    # 默认内部线程）。显式配置 perf.threads / perf.cv_threads 非 0 时优先；
    # 验证线程跟随 SIFT 线程（低配下防验证段线程超订），进程池保持配置
    # workers（CPU RANSAC，不改语义）。
    mem = ccp.memory_profile(perf.get("mem_profile", "auto"))
    sift_threads = int(perf["threads"]) if perf["threads"] else int(mem["sift_threads"])
    verify_threads = sift_threads
    cv_threads = int(perf["cv_threads"] or 0) or int(mem["cv_threads"])
    if cv_threads > 0:
        cv2.setNumThreads(cv_threads)
    else:
        # 常驻 server 跨请求复位：cv2 线程数是进程全局状态，上一请求若降档
        # 设置过 8/4，high 档必须显式恢复默认（-1=系统默认；新进程里等价于
        # 默认 28，不改变 high 基线）。
        cv2.setNumThreads(-1)
    if use_cuda:
        emit("stage", 0.01, "GPU 初始化（CUDA 上下文一次性预热）…")
        ccp.warmup(args.device)
        emit("stage", 0.01, f"并行装配：线程 {threads}，GPU KNN 开（主进程单持有）")
    else:
        emit("stage", 0.01, f"并行装配：线程 {threads}，RANSAC 进程池 {sd._POOL_WORKERS}")
    emit("stage", 0.01,
         f"内存档位 {mem['name']}（{mem['reason']}）：SIFT/验证线程 {sift_threads}，"
         f"cv2 线程 {'OpenCV 默认' if cv_threads <= 0 else cv_threads}")
    sd.set_parallel(sift_threads=sift_threads, verify_threads=verify_threads,
                    pool_workers=perf["workers"])
    disk = ccd.DiskFeatCache.open_default(
        perf["feat_disk_cache"], perf["disk_cache_mb"], perf["cache_dir"])
    feat_ns = ccf.cache_ns(cfg)
    pair_cache = ccf.PairFeatureCache(int(perf["feat_cache_mb"]) * 1_000_000,
                                      disk=disk, ns=feat_ns)
    runner = sd.dispatch_pair_restart

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    # ---------------- 特征库模式（来源单元库 v2，委托 cc_library）
    db_op = (args.db_import or args.index or args.db_query or args.db_sources
             or args.db_source_detail or args.db_remove or args.db_verify)
    if db_op:
        if not args.db:
            raise SystemExit("特征库操作需要 --db <库目录>")
        from cc_library import Library
        cfg["perf"]["device"] = args.device   # 库检索 KNN 设备与 CLI 同源
        ccp.configure(pixel_cache_mb=cfg["perf"]["pixel_cache_mb"])
        lib = Library(Path(args.db), cfg=cfg)
        snap = ccc.snapshot(cfg, args.config) | {"device": args.device}
        if args.db_import or args.index:
            target = args.db_import or args.index
            summary = lib.import_input(target, name=args.source_name,
                                       target_source_id=args.source_id)
            env = ccm.envelope("library-build", target, config_snapshot=snap,
                               assets=[], matches=[],
                               stats=summary | dict(
                                   sources_list=lib.list_sources()))
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0,
                 f"来源 {summary['source_id']} 新增 {summary['added']} 张图；"
                 f"库内共 {summary['sources']} 来源 / {summary['images']} 图 / "
                 f"{summary['features']} 特征")
            return
        if args.db_sources:
            env = ccm.envelope("library-sources", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=lib.stats(),
                               sources=lib.list_sources())
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return
        if args.db_source_detail:
            env = ccm.envelope("library-source-detail", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=lib.stats(),
                               detail=lib.source_detail(args.db_source_detail))
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return
        if args.db_remove:
            summary = lib.remove_source(args.db_remove)
            env = ccm.envelope("library-remove", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=summary)
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0,
                 f"已删除来源 {summary['removed']}；剩余 {summary['sources']} "
                 f"来源 / {summary['images']} 图")
            return
        if args.db_verify:
            report = lib.verify()
            env = ccm.envelope("library-verify", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=report)
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0, f"校验完成：{len(report['problems'])} 个问题")
            return
        if args.db_query:
            emit("stage", 0.05, "提取查询图特征并检索…")
            r = lib.search(Path(args.db_query), args.top_k,
                           ncc_thr=v["ncc_thr"],
                           min_inliers=v["min_inliers"])
            (outdir / "results.json").write_text(
                json.dumps(r, ensure_ascii=False,
                           default=_json_default), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return

    if not args.input:
        ap.error("需要 --input（检测）或库命令（--db-import/--db-query 等）")
    modes = set(args.modes.split(","))
    input_path = Path(args.input)
    # 像素鉴定模型目录：开发态 = 引擎旁 models/；打包后 _HERE 落在包内（onefile 是
    # 临时解包目录），改用 exe 旁 models/；CLI --model-dir 优先
    if args.model_dir:
        model_dir = Path(args.model_dir)
    elif getattr(sys, "frozen", False):
        model_dir = Path(sys.executable).resolve().parent / "models"
    else:
        model_dir = _HERE / "models"

    # 1. 枚举源文件（跳过输出目录自身，防自吞）
    excel_exts = set(cfx.EXCEL_EXTS) | ({".csv"} if cfg["excel"].get("csv") else set())
    if input_path.is_dir():
        outdir_abs = outdir.resolve()
        srcs = sorted({p for p in input_path.rglob("*")
                       if p.is_file() and p.suffix.lower()
                       in (IMG_EXTS | set(ZIP_DOC_EXTS) | excel_exts
                           | {".pdf", ".doc", ".ppt", ".xls"})
                       and outdir_abs not in p.resolve().parents})
    else:
        srcs = [input_path]
    emit("stage", 0.02, f"待处理源文件 {len(srcs)} 个")

    # 2. 抽图（逐文件并行：解码与 PNG 编码均释放 GIL；输出文件互不相交，
    #    保序聚合 + 有序 emit——进度与 id 分配和串行一致）
    records: list[dict] = []
    rec_lists = ccp.map_lim(lambda s: extract_images(s, outdir), srcs, threads)
    for i, (src, recs) in enumerate(zip(srcs, rec_lists)):
        # 修正 id（extract_images 内部按单文件计数）
        for r in recs:
            r["id"] = len(records)
            records.append(r)
        emit("stage", 0.02 + 0.13 * (i + 1) / len(srcs),
             f"{src.name}: 抽取 {len(recs)} 张图")
    emit("stage", 0.15, f"共 {len(records)} 张图片进入检测")

    # 会话报告封皮（schema v2）：生效配置整体快照入报告，任何一次运行
    # 可复现；assets 在检测后组装（natural_ratio 由特征阶段写回记录）
    result = ccm.envelope(
        "session", input_path,
        config_snapshot=ccc.snapshot(cfg, args.config) | {
            "modes": sorted(modes), "device": args.device},
        assets=[], matches=[], flags=[])
    result["stats"].update(sources=len(srcs), images=len(records))
    result["stats"]["mem_profile"] = mem      # 内存档位摘要（json 安全）

    # 2b. 掩膜预处理趟（intra/simil 需要；forensic-only 跳过省时）
    mask_store: dict[int, dict] = {}
    if ("intra" in modes or "simil" in modes) and records:
        emit("stage", 0.15, "自然图像掩膜…")
        mask_store = _mask_pass(records, cfg, threads, disk, feat_ns)
        result["stats"]["low_info"] = sum(
            1 for r in records if r.get("low_info"))

    # 5. 取证（单图标记，结构独立于 MatchResult）——与图内/图间检测
    #    【重叠执行】（T32c）：forensic 全程无 RNG、只写各图独立的证据
    #    文件，与检测主流程互不依赖；后台线程跑，主流程结束后聚合。
    #    （重叠期间不逐图 emit，结束后一次报数——避免与检测进度交错。）
    forensic_box: list = []

    def _forensic_all():
        forensic_box.extend(ccp.map_lim(
            lambda r: forensic_analyze(r, outdir, model_dir, cfg["forensic"]), records, threads))

    forensic_thread = None
    if "forensic" in modes and records:
        forensic_thread = threading.Thread(target=_forensic_all, daemon=True)
        forensic_thread.start()

    # 3. 图片内重复（whole 全套管线 + 扩展掩膜注入 → 统一 MatchResult；
    #    低信息图跳过局部自匹配——图表/文本类内容无局部特征可验；
    #    未过闸簇保留为 rejected，GUI 默认折叠，便于灵敏度调参）
    if "intra" in modes and records:
        for i, r in enumerate(records):
            emit("stage", 0.15 + 0.45 * (i + 1) / len(records),
                 f"图片内重复检测 {i + 1}/{len(records)}: {r['name']}")
            if r.get("low_info"):
                continue
            entry = mask_store.get(r["id"])
            mask = _unpack_mask(entry) if entry else None
            try:
                rep = sd.detect_whole(
                    Path(r["path"]),
                    outdir / "intra" / f"img{r['id']}",
                    v["min_inliers"], make_views=False,
                    device=args.device,
                    ncc_thr=v["ncc_thr"], mask=mask,
                    preloaded=ccp.pixels(Path(r["path"])),
                    progress=lambda f, m: emit(
                        "stage", 0.15 + 0.45 * (i + f) / len(records),
                        f"{r['name'][:28]}：{m}"),
                    disk_cache=disk, cache_ns=feat_ns,
                    fkey=r.get("fkey"),
                    merge=cfg["intra"]["merge_overlap"] < 1.0,
                    merge_overlap=cfg["intra"]["merge_overlap"],
                    merge_resid_px=cfg["intra"]["merge_resid_px"])
                side = ccm.make_side(r["id"])
                for p in rep["pairs"]:
                    result["matches"].append(ccm.make_intra_match(
                        side, p, v["ncc_thr"],
                        result_id=f"i{r['id']}_{p.get('cluster')}"))
            except SystemExit:
                continue
        result["stats"]["intra_images_with_dup"] = len({
            m["side_a"]["asset_id"] for m in result["matches"]
            if m["kind"] == "intra" and m["verdict"]["level"] == ccm.VERIFIED})

    # 4. 图片间相似（文件内 + 跨文件）——与图内共用同一套阈值与掩膜
    if "simil" in modes and len(records) >= 2:
        emit("stage", 0.62, "提取相似比对特征…")
        feats = _feature_cache(records, cfg, mask_store, pair_cache, threads)
        n0 = len(result["matches"])
        result["matches"].extend(detect_similar(
            records, feats, cfg, pair_cache=pair_cache, use_cuda=use_cuda,
            runner=runner, threads=threads))
        emit("stage", 0.85,
             f"相似/同源图片对 {len(result['matches']) - n0}")

    # 5b. 聚合取证结果（检测主流程结束后 join；取证线程在 2b 之后已启动，
    #     与图内/图间检测重叠执行——重复启动的第二份已在 P0 修复中删除）
    if forensic_thread is not None:
        forensic_thread.join()
        emit("stage", 0.85, f"取证分析完成 {len(forensic_box)}/{len(records)}")
        for fa in forensic_box:
            fa["asset_id"] = fa.pop("image_id")
            result["flags"].append(fa)

    result["stats"].update(
        ccm.match_stats(result["matches"], result["flags"]))
    if disk is not None:
        result["stats"]["feat_disk_cache"] = disk.stats()
    result["stats"]["intra_clusters"] = sum(
        1 for m in result["matches"]
        if m["kind"] == "intra" and m["verdict"]["level"] == ccm.VERIFIED)

    # 6. 数据核查（excel 模式；口径=偏移参数，见 docs/数据核查设计.md）
    #    只读源文件、只写 excel_checks 段——不动 assets/matches/flags，
    #    现有 32MP/1MP 基线摘要不受影响。
    if "excel" in modes and cfg["excel"].get("enabled", True):
        excel_srcs = [s for s in srcs if s.suffix.lower() in excel_exts]
        if excel_srcs:
            emit("stage", 0.88, f"数据核查 {len(excel_srcs)} 个表格…")
            try:
                result["excel_checks"] = cfx.analyze_files(excel_srcs, cfg["excel"])
                sm = result["excel_checks"]["summary"]
                emit("stage", 0.9,
                     f"数据核查完成：强证据 {sm.get('强证据', 0)}、"
                     f"中置信 {sm.get('中置信', 0)}、弱线索 {sm.get('弱线索', 0)}")
            except Exception as e:  # noqa: BLE001  数据核查失败不应拖垮整批检测
                emit("warn", 0.9, f"数据核查失败：{type(e).__name__}: {e}")
                result["excel_checks"] = dict(files=[], summary={}, stats={},
                                              error=f"{type(e).__name__}: {e}")

    # 资产清单最后组装：natural_ratio 已由特征阶段写回（simil 关时为 null，
    # 阶段 3 掩膜扩展后对所有资产常备计算）
    result["assets"].extend(ccm.asset_json(r) for r in records)

    (outdir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False,
                   default=_json_default), encoding="utf-8")
    emit("done", 1.0, str(outdir / "results.json"))


if __name__ == "__main__":
    main()
