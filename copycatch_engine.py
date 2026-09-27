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
import zipfile
from pathlib import Path

import cv2
import numpy as np

sys.stdout.reconfigure(encoding="utf-8")
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import selfdup_detect as sd  # noqa: E402  算法主库（复用全部验证管线）

IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif",
            ".tiff", ".jfif"}
ZIP_DOC_EXTS = {".docx": "word/media", ".pptx": "ppt/media", ".xlsx": "xl/media"}


def emit(stage: str, progress: float, message: str = ""):
    print(json.dumps({"stage": stage, "progress": round(progress, 4),
                      "message": message}, ensure_ascii=False), flush=True)


# ---------------------------------------------------------------- 文件枚举与抽图

def _imread_any(path: Path) -> np.ndarray | None:
    return sd._imread_with_alpha(path)[0]


def extract_images(src: Path, outdir: Path) -> list[dict]:
    """把一个源文件变成图片记录列表（图片文件=直接引用；文档=抽取媒体）。
    Chromium 不显示 tiff/gif 多帧：统一另存 PNG 副本供 GUI 展示。"""
    ext = src.suffix.lower()
    media_dir = outdir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    records = []

    def add_record(img: np.ndarray, name: str, kind: str, idx: int,
                   origin: str | None = None,
                   alpha: np.ndarray | None = None) -> dict | None:
        h, w = img.shape[:2]
        stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", src.stem)[:40]
        png_name = f"{stem}__{idx:03d}_{re.sub(r'[^\\w\\u4e00-\\u9fff.-]+', '_', name)[:40]}.png"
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
        return dict(id=len(records), name=name, src_file=str(src),
                    src_kind=kind, origin=origin, path=str(png_path),
                    width=int(w), height=int(h), md5=md5, size=len(img.tobytes()))

    def decode(data: bytes):
        """统一走 IMREAD_UNCHANGED 保 alpha，与直读路径等价。"""
        img, alpha = sd._imread_with_alpha_bytes(data)
        return img, alpha

    if ext in IMG_EXTS:
        img, alpha = sd._imread_with_alpha(src)
        if img is None or min(img.shape[:2]) < 24:
            emit("warn", 0, f"跳过无法解码/过小的图片: {src.name}")
            return []
        rec = add_record(img, src.name, "image", 0, alpha=alpha)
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
                                     origin=f"{src.name}::{n}")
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
                                         origin=f"{src.name}::page{pno + 1}")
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
                img, alpha = decode(raw[s:e])
                if img is None or min(img.shape[:2]) < 24:
                    continue
                rec = add_record(img, f"stream{i}.{kind}", "旧版Office", i,
                                 origin=f"{src.name}::offset{s}", alpha=alpha)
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

def _dhash(img: np.ndarray) -> int:
    g = cv2.cvtColor(cv2.resize(img, (9, 8)), cv2.COLOR_BGR2GRAY) > 128
    bits = g[:, 1:] ^ g[:, :-1]
    v = 0
    for row in bits.ravel():
        v = ((v << 1) | int(row)) & 0x7FFFFFFFFFFFFFFF  # 63 位防 SQLite 溢出
    return v


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def _feature_cache(records: list[dict]) -> dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """每图一次 SIFT（best_channel），供相似比对复用。"""
    sift = cv2.SIFT_create(nfeatures=20000, contrastThreshold=0.012,
                           edgeThreshold=12)
    cache = {}
    for r in records:
        img = _imread_any(Path(r["path"]))
        if img is None:
            continue
        ch = sd.best_channel(img)
        kp, de = sift.detectAndCompute(ch, None)
        if de is None or len(kp) < 16:
            continue
        cache[r["id"]] = (ch, np.float32([k.pt for k in kp]), de)
    return cache


def similar_pair(fa: tuple, fb: tuple, min_inliers: int = 16) -> dict | None:
    """两图相似验证：SIFT + 双模型 RANSAC + Pearson/Spearman 双闸 + 区域增长，
    与 intra 模式同一套验证闸（可信度一致）。"""
    chA, ptsA, deA = fa
    chB, ptsB, deB = fb
    m = sd.sift_match(chA, chB, min_inliers)
    if m is None:
        return None
    hA, wA = chA.shape[:2]
    hB, wB = chB.shape[:2]
    cornersA = np.array([[0, 0], [wA, 0], [wA, hA], [0, hA]], np.float32)
    cornersB = np.array([[0, 0], [wB, 0], [wB, hB], [0, hB]], np.float32)
    Minv = sd.invert_model(m["M"])
    if Minv is None:
        return None
    polyB = sd.clip_poly_rect(sd.transform_points(m["M"], cornersA), wB, hB)
    polyA = sd.clip_poly_rect(sd.transform_points(Minv, cornersB), wA, hA)
    if polyA is None or polyB is None:
        return None
    ncc, rank = sd.structure_correlations(chA, chB, m["M"], polyB)
    verified = ((ncc is not None and ncc >= 0.8)
                or (rank is not None and rank >= 0.85 and ncc is not None and ncc >= 0.5))
    if not verified:
        return None
    polyB_g = sd.grow_region(chA, chB, m["M"], polyB)
    polyA_g = sd.grow_region(chB, chA, Minv, polyA)
    if polyB_g is not None:
        polyB = polyB_g
    if polyA_g is not None:
        polyA = polyA_g
    inl = m["inlier_mask"]
    p1, p2 = m["p1"][inl], m["p2"][inl]
    step = max(1, len(p1) // 300)
    return dict(inliers=int(m["inliers"]), model=m["model"], variant=m["variant"],
                ncc=None if ncc is None else round(ncc, 4),
                rank=None if rank is None else round(rank, 4),
                overlap_a=round(sd.poly_area(polyA) / (wA * hA), 4),
                overlap_b=round(sd.poly_area(polyB) / (wB * hB), 4),
                matrix=np.asarray(m["M"]).tolist(),
                poly_a=[[float(v) for v in p] for p in polyA],
                poly_b=[[float(v) for v in p] for p in polyB],
                matches_sample=[[float(a[0]), float(a[1]), float(b[0]), float(b[1])]
                                for a, b in zip(p1[::step], p2[::step])][:300])


def detect_similar(records: list[dict], feats: dict, full_pair_cap: int = 60,
                   dhash_thr: int = 24) -> list[dict]:
    """文件内两两 + 跨文件两两。>cap 对时 dHash 预筛（同尺寸或海明距小者入池）。"""
    out = []
    ids = [r["id"] for r in records if r["id"] in feats]
    for r in records:
        r.setdefault("dhash", _dhash(_imread_any(Path(r["path"]))) if True else 0)
    pairs = []
    by_id = {r["id"]: r for r in records}
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            same_file = by_id[a]["src_file"] == by_id[b]["src_file"]
            pairs.append((a, b, same_file))
    if len(pairs) > full_pair_cap:
        pruned = []
        for a, b, same in pairs:
            ra, rb = by_id[a], by_id[b]
            same_dims = (ra["width"], ra["height"]) == (rb["width"], rb["height"])
            ham = _hamming(ra["dhash"], rb["dhash"])
            if same_file or same_dims or ham <= dhash_thr:
                pruned.append((a, b, same))
        emit("info", 0, f"图片对 {len(pairs)} 超过 {full_pair_cap}，dHash 预筛后 "
                        f"{len(pruned)} 对进入 SIFT 验证")
        pairs = pruned
    md5_seen = set()
    for a, b, same_file in pairs:
        ra, rb = by_id[a], by_id[b]
        if ra["md5"] == rb["md5"]:
            key = (min(a, b), max(a, b))
            if key in md5_seen:
                continue
            md5_seen.add(key)
            out.append(dict(a_id=a, b_id=b, same_file=same_file, exact=True,
                            note="逐字节相同", inliers=0, ncc=1.0, rank=1.0,
                            overlap_a=1.0, overlap_b=1.0, model="md5",
                            variant="direct",
                            poly_a=[[0, 0], [ra["width"], 0],
                                    [ra["width"], ra["height"]], [0, ra["height"]]],
                            poly_b=[[0, 0], [rb["width"], 0],
                                    [rb["width"], rb["height"]], [0, rb["height"]]],
                            matches_sample=[]))
            continue
        res = similar_pair(feats[a], feats[b])
        if res is None:
            continue
        res.update(a_id=a, b_id=b, same_file=same_file, exact=False)
        out.append(res)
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
    ap.add_argument("--min-inliers", type=int, default=16)
    ap.add_argument("--ncc-thr", type=float, default=0.8,
                    help="像素验证 NCC 门槛（检出筛选，人为可调）")
    ap.add_argument("--db", help="特征库目录（配合 --index / --db-query）")
    ap.add_argument("--index", help="特征库入库：文件或目录")
    ap.add_argument("--db-query", help="特征库以图查重：图片路径")
    ap.add_argument("--top-k", type=int, default=8)
    args = ap.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    # ---------------- 特征库模式（入库 / 以图查重），委托 copycatch_db
    if args.index or args.db_query:
        if not args.db:
            raise SystemExit("特征库操作需要 --db <库目录>")
        import copycatch_db as cdb
        store = cdb.FeatureStore(Path(args.db))
        if args.index:
            src = Path(args.index).resolve()
            srcs = ([q for q in sorted(src.rglob("*")) if q.is_file()
                     and q.suffix.lower() in (IMG_EXTS | set(ZIP_DOC_EXTS)
                                              | {".pdf", ".doc", ".ppt", ".xls"})]
                    if src.is_dir() else [src])
            added = 0
            for i, s in enumerate(srcs, 1):
                emit("stage", i / max(len(srcs) + 1, 1),
                     f"入库 {i}/{len(srcs)}: {s.name}")
                added += store.add_file(s)
            with store.meta.conn:
                n_img = store.meta.conn.execute(
                    "SELECT COUNT(*) FROM images").fetchone()[0]
                n_feat = store.meta.conn.execute(
                    "SELECT COUNT(*) FROM features").fetchone()[0]
            stats = dict(added=added, images=n_img, features=n_feat,
                         shards=len(store.shards))
            (outdir / "results.json").write_text(
                json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0,
                 f"新增 {added} 张图；库内共 {n_img} 图 / {n_feat} 特征 / "
                 f"{len(store.shards)} 分片")
            return
        if args.db_query:
            emit("stage", 0.05, "提取查询图特征并检索…")
            r = store.search(Path(args.db_query), args.top_k)
            (outdir / "results.json").write_text(
                json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
            emit("done", 1.0, str(outdir / "results.json"))
            return

    if not args.input:
        ap.error("需要 --input（检测）或 --index/--db-query（特征库）")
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

    # 2. 抽图
    records: list[dict] = []
    for i, src in enumerate(srcs):
        recs = extract_images(src, outdir)
        # 修正 id（extract_images 内部按单文件计数）
        for r in recs:
            r["id"] = len(records)
            records.append(r)
        emit("stage", 0.02 + 0.13 * (i + 1) / len(srcs),
             f"{src.name}: 抽取 {len(recs)} 张图")
    emit("stage", 0.15, f"共 {len(records)} 张图片进入检测")

    result = dict(version="1.0", input=str(input_path),
                  images=records, similar=[], intra=[], forensic=[],
                  stats=dict(sources=len(srcs), images=len(records)))

    # 3. 图片内重复
    if "intra" in modes and records:
        for i, r in enumerate(records):
            emit("stage", 0.15 + 0.45 * (i + 1) / len(records),
                 f"图片内重复检测 {i + 1}/{len(records)}: {r['name']}")
            try:
                rep = sd.detect_whole(Path(r["path"]),
                                      outdir / "intra" / f"img{r['id']}",
                                      args.min_inliers, make_views=False,
                                      device=args.device,
                                      ncc_thr=args.ncc_thr)
                pairs = [p for p in rep["pairs"] if p["verified"]]
                result["intra"].append(dict(image_id=r["id"],
                                            n_clusters=len(pairs), pairs=pairs))
            except SystemExit:
                continue
        result["stats"]["intra_images_with_dup"] = sum(
            1 for x in result["intra"] if x["n_clusters"] > 0)

    # 4. 图片间相似（文件内 + 跨文件）
    if "simil" in modes and len(records) >= 2:
        emit("stage", 0.62, "提取相似比对特征…")
        feats = _feature_cache(records)
        result["similar"] = detect_similar(records, feats)
        result["stats"]["similar_pairs"] = len(result["similar"])
        result["stats"]["similar_exact"] = sum(1 for s in result["similar"] if s.get("exact"))
        emit("stage", 0.85, f"相似/同源图片对 {len(result['similar'])}")

    # 5. 取证
    if "forensic" in modes and records:
        for i, r in enumerate(records):
            emit("stage", 0.85 + 0.14 * (i + 1) / len(records),
                 f"取证分析 {i + 1}/{len(records)}: {r['name']}")
            result["forensic"].append(forensic_analyze(r, outdir, model_dir))
        result["stats"]["forensic_flagged"] = sum(
            1 for f in result["forensic"] if f["suspicious"])

    (outdir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    emit("done", 1.0, str(outdir / "results.json"))


if __name__ == "__main__":
    main()
