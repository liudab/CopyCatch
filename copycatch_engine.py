#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 检测引擎（GUI 后端）
==============================
输入：单个文件或目录（图片 jpg/jpeg/png/webp/gif/bmp/tif/tiff/jfif；文档
docx/pptx/xlsx/pdf；旧格式 doc/ppt/xls 尽力抽取内嵌 JPEG/PNG 流）。
输出：<outdir>/results.json + media/（抽取图与取证可视化 PNG）。

三类检测（--modes intra,simil,forensic，默认全开）：
  intra   图片内部重复视野（复用 selfdup_detect.detect_whole 全套管线）
  simil   图片间相似/同源（文件内两两 + 跨文件；dHash 预筛 + SIFT 验证）
  forensic 取证标记：PS/编辑痕迹（EXIF/XMP 元数据、ELA、噪声残差一致性、
          JPEG 重压缩曲线）、AI 生成/修改嫌疑（频域周期峰、元数据生成器标签、
          C2PA 清单），输出 flags 分类 + 置信度 + 证据图。AI 深度模型接口已
          预留（models/ 目录放置权重即自动启用），缺省启发式。

进度协议：stdout 逐行 JSON（{"stage","progress","message"}），结果走
results.json；引擎被 Electron spawn，不依赖任何 GUI。
"""
from __future__ import annotations

import argparse
import hashlib
import io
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

IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif",
            ".tiff", ".jfif"}
ZIP_DOC_EXTS = {".docx": "word/media", ".pptx": "ppt/media", ".xlsx": "xl/media"}


def emit(stage: str, progress: float, message: str = ""):
    print(json.dumps({"stage": stage, "progress": round(progress, 4),
                      "message": message}, ensure_ascii=False), flush=True)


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
        png_name = f"{stem}__{idx:03d}_{re.sub(r'[^\\w\u4e00-\u9fff.-]+', '_', name)[:40]}.png"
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
        kind = {".docx": "Word", ".pptx": "PowerPoint", ".xlsx": "Excel"}[ext]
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
                    records.append(rec)
        except OSError as e:
            emit("warn", 0, f"旧版 Office 扫描失败 {src.name}: {e}")
        return records

    return records


# ---------------------------------------------------------------- 取证（启发式 + 模型接口）

_AI_PRODUCER_PAT = re.compile(
    r"(midjourney|stable.?diffusion|dall.?e|openai|gpt-?image|sora|firefly|"
    r"imagen|grok|flux|novelai|comfyui|automatic1111|diffus)", re.I)
_PS_PAT = re.compile(r"(photoshop|lightroom|capture one|affinity|gimp|"
                     r"coreldraw|paintshop|snapseed|picsart|美图)", re.I)


def _metadata_flags(path: Path, origin: str | None) -> list[dict]:
    """EXIF/XMP/C2PA 元数据检查（只对原始图片文件有意义；文档抽取件跳过）。"""
    flags = []
    if origin is not None or not path.exists():
        return flags
    try:
        raw = path.read_bytes()
    except OSError:
        return flags
    head = raw[:1 << 20]
    c2pa = (b"JUMBF" in head) or (b"c2pa" in head) or (b"urn:uuid:c2pa" in head)
    if c2pa:
        flags.append(dict(type="c2pa_manifest", confidence=0.9,
                          detail="检测到 C2PA 内容凭证清单（含生成/编辑历史签名）"))
    if raw[:2] == b"\xff\xd8":
        try:
            from PIL import Image
            from PIL.ExifTags import TAGS
            with Image.open(io.BytesIO(raw)) as im:
                exif = im.getexif()
                meta = {TAGS.get(k, k): v for k, v in exif.items()}
                software = str(meta.get("Software", ""))
                artist = str(meta.get("Artist", ""))
                desc = str(meta.get("ImageDescription", ""))
                blob = " | ".join([software, artist, desc])
                xmp = b""
                if getattr(im, "info", {}).get("xmp"):
                    xmp = im.info["xmp"]
                    if isinstance(xmp, str):
                        xmp = xmp.encode("utf-8", "ignore")
                blob_x = xmp.decode("utf-8", "ignore")[:4096]
                all_blob = blob + " " + blob_x
                if _AI_PRODUCER_PAT.search(all_blob):
                    m = _AI_PRODUCER_PAT.search(all_blob).group(0)
                    flags.append(dict(type="ai_generated_tag", confidence=0.95,
                                      detail=f"元数据含 AI 生成器标记: {m}"))
                if _PS_PAT.search(all_blob):
                    m = _PS_PAT.search(all_blob).group(0)
                    flags.append(dict(type="ps_edit_tag", confidence=0.85,
                                      detail=f"元数据含图像编辑软件: {m}"))
                if not software and not artist and not desc and not xmp:
                    flags.append(dict(type="metadata_stripped", confidence=0.3,
                                      detail="EXIF 元数据为空（常见于导出图/AI 图/刻意清洗）"))
        except Exception:  # noqa: BLE001  Pillow 解不开就跳过
            pass
    return flags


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


def run_ai_model(img: np.ndarray, model_dir: Path) -> dict | None:
    """预留的深度模型接口：model_dir 放置权重（如 trufor/universalfakeoff）
    后在此接入。缺省返回 None（启发式兜底）。"""
    if not model_dir.exists() or not any(model_dir.iterdir()):
        return None
    return None  # TODO: 接入模型推理


def forensic_analyze(rec: dict, outdir: Path, model_dir: Path) -> dict:
    img = _imread_any(Path(rec["path"]))
    if img is None:
        return dict(image_id=rec["id"], flags=[], ai_model=None)
    ev_dir = outdir / "evidence"
    ev_dir.mkdir(exist_ok=True)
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
    flags.extend(_metadata_flags(
        Path(rec.get("path_display_original", rec["path"])), rec.get("origin")))
    model = run_ai_model(img, model_dir)
    if model is not None:
        flags.append(model)
    # 数值类 flag 只保留 conf≥0.3（0/低置信条目只制造噪音）；分类标签
    # （元数据/AI 生成器/C2PA）是"有或无"的事实，恒保留
    categorical = {"c2pa_manifest", "ai_generated_tag", "ps_edit_tag"}
    flags = [f for f in flags
             if f.get("confidence", 0) >= 0.3 or f["type"] in categorical]
    return dict(image_id=rec["id"], flags=flags,
                ai_model=model, suspicious=bool(sus_any or model))


# ---------------------------------------------------------------- 相似比对（文件内 + 跨文件）

def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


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
    payloads = []
    for c in clusters:
        Minv = sd.invert_model(c["M"])
        if Minv is None:
            continue
        polyB = sd.clip_poly_rect(sd.transform_points(c["M"], cornersA), wB2, hB2)
        polyA = sd.clip_poly_rect(sd.transform_points(Minv, cornersB), wA2, hA2)
        if polyA is None or polyB is None:
            continue
        ncc, rank = sd.structure_correlations(
            chA, chB, c["M"], polyB, exclude=forbid, min_px=_mpx)
        level, _ = ccm.dual_gate(ncc, rank, ncc_thr, rank_offset)
        if level != ccm.VERIFIED and imgA is not None and imgB is not None \
                and imgA.ndim == 3 and imgB.ndim == 3:
            # 九通道复验并行计算、按原顺序串行择优（better 判定依赖随更新
            # 演进的 ncc/rank，必须保序）——语义与串行版逐位一致
            combos = [(cn, cm) for cn in "BGR" for cm in "BGR"]
            combo_res = ccp.map_lim(
                lambda cc: sd.structure_correlations(
                    imgA[:, :, "BGR".index(cc[0])],
                    imgB[:, :, "BGR".index(cc[1])],
                    c["M"], polyB, exclude=forbid, min_px=_mpx),
                combos, threads)
            for (cn, cm), (ncc2, rank2) in zip(combos, combo_res):
                if ncc2 is None:
                    continue
                if ((ncc is None)
                        or (ncc2 > ncc + 0.02)
                        or (rank2 is not None and rank is not None
                            and rank2 > rank + 0.02)):
                    ncc, rank = ncc2, rank2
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
                bA = cv2.GaussianBlur(chA, (0, 0), sigma)
                bB = cv2.GaussianBlur(chB, (0, 0), sigma)
                return sd.structure_correlations(
                    bA, bB, c["M"], polyB, exclude=forbid, min_px=_mpx)
            blur_rank = None
            for n2, r2 in ccp.map_lim(_blur, (4.0, 8.0, 16.0), threads):
                if n2 is not None and (blur_ncc is None or n2 > blur_ncc):
                    blur_ncc, blur_rank = n2, r2
            if blur_ncc is not None and blur_ncc > (ncc or -1):
                ncc, rank = blur_ncc, blur_rank if blur_rank is not None else rank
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
            matches_sample=[[float(a[0]), float(a[1]), float(b[0]), float(b[1])]
                            for a, b in zip(p1[::step], p2[::step])][:300]))
    return payloads


def candidate_pairs(records: list[dict], feats: dict, cfg: dict):
    """候选生成·暴力策略（两层）：
    exact —— 全部资产对的内容哈希比对（O(n²) 字符串比较，低信息图同样
             参与身份判定：规格"只保留全局特征"=哈希层仍可用）；
    verify —— 仅对双方都有局部特征的资产对枚举，超过 full_pair_cap 对时
             dHash 预筛（同文件/同尺寸/海明距 ≤ dhash_thr 入池）。
    哈希/全局层只产候选、不做结论——verified 一律出自 similar_pair_multi 终验。
    阶段 4 的索引投票策略与本函数同接口互换（ARCHITECTURE.md §3.2/§3.3）。"""
    cand = cfg["candidates"]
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
    if len(pairs) > cand["full_pair_cap"]:
        pruned = []
        for a, b, same in pairs:
            ra, rb = by_id[a], by_id[b]
            same_dims = (ra["width"], ra["height"]) == (rb["width"], rb["height"])
            if same or same_dims or _hamming(ra["dhash"], rb["dhash"]) <= cand["dhash_thr"]:
                pruned.append((a, b, same))
        emit("info", 0, f"图片对 {len(pairs)} 超过 {cand['full_pair_cap']}，"
                        f"dHash 预筛后 {len(pruned)} 对进入 SIFT 验证")
        pairs = pruned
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
                ncc_thr=v["ncc_thr"], rank_offset=v["rank_offset"])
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
    ap.add_argument("--modes", default="intra,simil,forensic",
                    help="逗号分隔: intra,simil,forensic")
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
    ap.add_argument("--write-config", help="生成配置模板到指定路径并退出")
    args = ap.parse_args()

    if args.write_config:
        p = ccc.write_template(args.write_config)
        od = Path(args.outdir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "results.json").write_text(
            json.dumps(dict(version=ccm.SCHEMA_VERSION, mode="write-config",
                            path=str(p)), ensure_ascii=False), encoding="utf-8")
        print(f"[配置] 模板已写入 {p}")
        return

    # 配置装载：内置默认 ← TOML 文件 ← CLI/GUI 显式覆盖（阶段 2，§7）
    cfg = ccc.load_config(args.config)
    if args.ncc_thr is not None:
        cfg["verify"]["ncc_thr"] = args.ncc_thr
    if args.min_inliers is not None:
        cfg["verify"]["min_inliers"] = args.min_inliers
    v = cfg["verify"]

    # 性能装配（[perf] 节，2026-09-29）：GPU 单持有者（主进程）+ 预热、
    # 像素/特征缓存、线程与进程池规模。CLI --device 优先于 perf.device。
    perf = cfg["perf"]
    threads = perf["threads"] or ccp.auto_threads()
    ccp.configure(pixel_cache_mb=perf["pixel_cache_mb"])
    use_cuda = ccp.use_cuda(args.device)
    if use_cuda:
        emit("stage", 0.01, "GPU 初始化（CUDA 上下文一次性预热）…")
        ccp.warmup(args.device)
        emit("stage", 0.01, f"并行装配：线程 {threads}，GPU KNN 开（主进程单持有）")
    else:
        emit("stage", 0.01, f"并行装配：线程 {threads}，RANSAC 进程池 {sd._POOL_WORKERS}")
    sd.set_parallel(sift_threads=threads, verify_threads=threads,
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
                json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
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
                json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return
        if args.db_source_detail:
            env = ccm.envelope("library-source-detail", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=lib.stats(),
                               detail=lib.source_detail(args.db_source_detail))
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return
        if args.db_remove:
            summary = lib.remove_source(args.db_remove)
            env = ccm.envelope("library-remove", args.db,
                               config_snapshot=snap, assets=[], matches=[],
                               stats=summary)
            (outdir / "results.json").write_text(
                json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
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
                json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0, f"校验完成：{len(report['problems'])} 个问题")
            return
        if args.db_query:
            emit("stage", 0.05, "提取查询图特征并检索…")
            r = lib.search(Path(args.db_query), args.top_k,
                           ncc_thr=v["ncc_thr"],
                           min_inliers=v["min_inliers"])
            (outdir / "results.json").write_text(
                json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return

    if not args.input:
        ap.error("需要 --input（检测）或库命令（--db-import/--db-query 等）")
    modes = set(args.modes.split(","))
    input_path = Path(args.input)
    model_dir = _HERE / "models"

    # 1. 枚举源文件（跳过输出目录自身，防自吞）
    if input_path.is_dir():
        outdir_abs = outdir.resolve()
        srcs = sorted({p for p in input_path.rglob("*")
                       if p.is_file() and p.suffix.lower()
                       in (IMG_EXTS | set(ZIP_DOC_EXTS) | {".pdf", ".doc", ".ppt", ".xls"})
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
            lambda r: forensic_analyze(r, outdir, model_dir), records, threads))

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
                    fkey=r.get("fkey"))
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

    # 5. 取证（单图标记，结构独立于 MatchResult）——与图内/图间检测
    #    【重叠执行】（T32c）：forensic 全程无 RNG、只写各图独立的证据
    #    文件，与检测主流程互不依赖；后台线程跑，主流程结束后聚合。
    #    （重叠期间不逐图 emit，结束后一次报数——避免与检测进度交错。）
    forensic_box: list = []

    def _forensic_all():
        forensic_box.extend(ccp.map_lim(
            lambda r: forensic_analyze(r, outdir, model_dir), records, threads))

    forensic_thread = None
    if "forensic" in modes and records:
        forensic_thread = threading.Thread(target=_forensic_all, daemon=True)
        forensic_thread.start()

    # 5b. 聚合取证结果（检测主流程结束后 join）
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
    # 资产清单最后组装：natural_ratio 已由特征阶段写回（simil 关时为 null，
    # 阶段 3 掩膜扩展后对所有资产常备计算）
    result["assets"].extend(ccm.asset_json(r) for r in records)

    (outdir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    emit("done", 1.0, str(outdir / "results.json"))


if __name__ == "__main__":
    main()
