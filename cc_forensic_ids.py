#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成标识与内容凭证识别（取证层 · 确定性证据 · 完全离线）
============================================================
回答"这张图是谁、用什么生成的、自带了什么身份证"。四类证据，按可靠度排：

1. **C2PA 内容凭证**（OpenAI GPT-4o/DALL·E、Adobe Firefly、Google Imagen/Gemini、
   Meta AI、Microsoft Copilot、Amazon Titan 等出图自带；相机厂商也开始内置）：
   解析 + 验签，得到生成器、签发方、数字来源类型（trainedAlgorithmicMedia=AI
   生成、digitalCapture=真实拍摄）、实例 ID，以及"签名后文件是否被改过"（哈希
   绑定）。用 c2pa-python（Rust SDK 绑定，c2pa_c.dll ~25 MB）。验签走离线设置：
   不拉远程清单、不查 OCSP、不联网；c2pa 库不在时退回字节嗅探并注明未验签。
   - 可信签名 = 已确认（confirmed）；签名有效但签发方不在信任锚 = 自带标识
     （declared）；哈希绑定失效 = 凭证仍在但文件签名后被改（裁剪/重存/写入国标
     标签都会这样）——生成器声明仍可读，但不能再当"未被改过"的证据。
2. **国标 GB 45438-2025 AIGC 隐式标识**（国内出图平台按《人工智能生成合成
   内容标识办法》写入）：XMP（TC260:AIGC 等属性）或 EXIF UserComment 里的
   JSON {"AIGC":{Label, ContentProducer, ProduceID, ReservedCode1,
   ContentPropagator, PropagateID, ReservedCode2}}。Label 1=属于 / 2=可能为 /
   3=疑似为 AI 生成合成；制作方可以是名称或 27 位服务提供者编码（公开对照表
   不存在，models/aigc_producers.json 可自行补充）。
3. **生成器参数块**（A1111 / ComfyUI / InvokeAI 本地出图）：PNG 文本块
   parameters / prompt / workflow / invokeai_metadata 等 → 提示词、步数、采样器、
   种子、模型。
4. **元数据生成器标签**：EXIF Software / XMP CreatorTool / 说明文字里的生成器名，
   以及 IPTC DigitalSourceType。标注表在 PRODUCERS。

容器扫描纯字节（JPEG 段 / PNG 块 / WebP RIFF / TIFF IFD），EXIF 用自带的最小
TIFF 解析器（含 Exif IFD 的 UserComment，按 8 字节字符集前缀解码）。除 c2pa
外无第三方依赖。

证据等级（engine 汇总为 ai_verdict）：confirmed > declared > likely > suspect >
none。元数据类标识裁剪重存会丢——丢了不等于不是 AI 生成，只是没证据；像素层
（SDXL 水印 / 像素模型）另行检测。
"""
from __future__ import annotations

import html
import io
import json
import re
import struct
import threading
import zlib
from pathlib import Path

# ---------------------------------------------------------------- 名称表

# (正则, 展示名)。匹配对象：EXIF Software/Artist/ImageDescription/UserComment、
# XMP 全文、PNG 文本块、JPEG COM。大小写不敏感；短横线/空格/点号都当分隔符。
# 顺序即优先级（先匹配到的先报）。通用词都加了词边界，避免 "diffusion MRI"
# "Adobe Spark" 这类学术图说明被当成生成器名。
PRODUCERS: list[tuple[str, str]] = [
    (r"midjourney", "Midjourney"),
    (r"stable[\s_-]?diffusion|(?<![\w])sdxl(?![\w])|(?<![\w])sd[\s_-]?(?:1\.5|2\.[01]|3)(?![\d.])"
     r"|automatic1111|(?<![\w])a1111(?![\w])|stable[\s_-]?web[\s_-]?ui|comfyui|(?<![\w])forge(?![\w])",
     "Stable Diffusion 系"),
    (r"dall[\s·.-]?e|gpt[\s_-]?image|openai|chatgpt|(?<![\w])sora(?![\w])", "OpenAI"),
    (r"firefly", "Adobe Firefly"),
    (r"(?<![\w])imagen(?![\w])|gemini|nano[\s_-]?banana", "Google Imagen / Gemini"),
    (r"(?<![\w])grok(?![\w])|(?<![\w])xai(?![\w])", "xAI Grok"),
    (r"(?<![\w])flux(?![\w])|black forest labs|(?<![\w])bfl(?![\w])", "FLUX"),
    (r"novelai", "NovelAI"),
    (r"ideogram", "Ideogram"),
    (r"recraft", "Recraft"),
    (r"leonardo(?:\.ai)?", "Leonardo.Ai"),
    (r"nightcafe", "NightCafe"),
    (r"playground(?:\.ai|ai)", "Playground"),
    (r"通义万相|wanxiang|(?<![\w])wanx(?![\w])", "阿里云通义万相"),
    (r"即梦|jimeng|dreamina", "字节跳动即梦"),
    (r"豆包|doubao", "字节跳动豆包"),
    (r"可灵|kling", "快手可灵"),
    (r"海螺|hailuo|minimax", "MiniMax 海螺"),
    (r"混元|hunyuan", "腾讯混元"),
    (r"文心一格|ernie[\s_-]?(?:vi|bot)", "百度文心一格"),
    (r"智谱|cogview|chatglm|清言", "智谱 CogView"),
    (r"讯飞|iflytek|sparkdesk", "科大讯飞星火"),
    (r"pixverse", "PixVerse"),
    (r"(?<![\w])vidu(?![\w])", "Vidu"),
    (r"seedream|seededit|seedance", "字节跳动 Seedream"),
    (r"(?<![\w])diffusers(?![\w])", "HuggingFace diffusers"),
    (r"ai[\s_-]?generated|generated[\s_-]?by[\s_-]?ai|created[\s_-]?by[\s_-]?ai"
     r"|synthetic[\s_-]?(?:image|media)|ai合成|人工智能生成", "AI 生成标注"),
]
_PRODUCER_RES = [(re.compile(p, re.I), name) for p, name in PRODUCERS]

EDITORS = re.compile(r"(photoshop|lightroom|capture one|affinity|gimp|"
                     r"coreldraw|paintshop|snapseed|picsart|美图)", re.I)

# IPTC DigitalSourceType（C2PA actions 与 XMP 共用）：AI / 合成类
AI_SOURCE_TYPES = {"trainedAlgorithmicMedia", "compositeWithTrainedAlgorithmicMedia",
                   "trainedAlgorithmicData", "compositeSynthetic"}
_SOURCE_TYPE_LABEL = {
    "trainedAlgorithmicMedia": "AI 生成（trainedAlgorithmicMedia）",
    "compositeWithTrainedAlgorithmicMedia": "含 AI 生成成分的合成（compositeWithTrainedAlgorithmicMedia）",
    "trainedAlgorithmicData": "AI 训练数据（trainedAlgorithmicData）",
    "compositeSynthetic": "合成/虚拟媒体（compositeSynthetic）",
    "digitalCapture": "真实拍摄（digitalCapture）",
    "computationalCapture": "计算摄影（computationalCapture）",
    "digitalCreation": "软件创作（digitalCreation）",
    "humanEdits": "人工编辑（humanEdits）",
    "algorithmicallyEnhanced": "算法增强（algorithmicallyEnhanced）",
    "composite": "合成图（composite）",
    "dataDrivenMedia": "数据驱动媒体（dataDrivenMedia）",
    "algorithmicMedia": "算法媒体（algorithmicMedia）",
    "screenCapture": "屏幕截图（screenCapture）",
    "virtualRecording": "虚拟录制（virtualRecording）",
}
_SOURCE_TYPE_RE = re.compile(r"digitalsourcetype/([A-Za-z]+)")

AIGC_FIELDS = ("Label", "ContentProducer", "ProduceID", "ReservedCode1",
               "ContentPropagator", "PropagateID", "ReservedCode2")
AIGC_LABEL_MEANING = {"1": "属于 AI 生成合成内容", "2": "可能为 AI 生成合成内容",
                      "3": "疑似为 AI 生成合成内容"}
_PRODUCER_CODE = re.compile(r"^[0-9A-Z]{27}$")     # 《服务提供者编码规则》：27 位

# PNG 文本块关键字 → 生成器（本地出图）
PNG_GEN_KEYS = {"parameters": "AUTOMATIC1111 Stable Diffusion WebUI",
                "prompt": "ComfyUI", "workflow": "ComfyUI",
                "invokeai_metadata": "InvokeAI", "sd-metadata": "Stable Diffusion WebUI",
                "Dream": "Stable Diffusion 系"}

_XMP_MAX = 256 * 1024
_PROMPT_MAX = 160


def _dec(b: bytes) -> str:
    """文本块解码：先 UTF-8，失败退 latin-1（tEXt 规范是 latin-1，但 A1111 写 UTF-8）。"""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("latin-1")


# ---------------------------------------------------------------- 容器扫描

def scan_container(data: bytes) -> dict:
    """纯字节扫 JPEG / PNG / WebP / TIFF 容器，取出元数据：
    {"fmt", "xmp": [str], "exif": bytes|None, "texts": [(key, value)], "comments": [str]}"""
    out: dict = dict(fmt=None, xmp=[], exif=None, texts=[], comments=[])
    if data[:2] == b"\xff\xd8":
        _scan_jpeg(data, out)
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        _scan_png(data, out)
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        _scan_webp(data, out)
    elif data[:4] in (b"II*\0", b"MM\0*"):
        out["fmt"], out["exif"] = "tiff", data
    elif data[:2] == b"BM":
        out["fmt"] = "bmp"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        out["fmt"] = "gif"
    return out


def _scan_jpeg(data: bytes, out: dict) -> None:
    out["fmt"] = "jpeg"
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            break
        m = data[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2 or i + 2 + length > n:
            break
        seg = data[i + 4:i + 2 + length]
        if m == 0xDA:                      # SOS：像素数据开始，元数据段都在前面
            break
        if m == 0xE1:
            if seg[:6] == b"Exif\0\0":
                out["exif"] = seg[6:]
            elif seg[:29] == b"http://ns.adobe.com/xap/1.0/\0":
                out["xmp"].append(seg[29:].decode("utf-8", "replace"))
        elif m == 0xFE:
            out["comments"].append(seg.decode("utf-8", "replace"))
        i += 2 + length


def _scan_png(data: bytes, out: dict) -> None:
    out["fmt"] = "png"
    i, n = 8, len(data)
    while i + 8 <= n:
        length = int.from_bytes(data[i:i + 4], "big")
        typ = data[i + 4:i + 8]
        body = data[i + 8:i + 8 + length]
        if typ == b"IDAT" or typ == b"IEND":
            break
        try:
            if typ == b"eXIf":
                out["exif"] = body
            elif typ == b"tEXt":
                k, _, v = body.partition(b"\0")
                out["texts"].append((_dec(k), _dec(v)))
            elif typ == b"zTXt":
                k, _, rest = body.partition(b"\0")
                out["texts"].append((_dec(k), _dec(zlib.decompress(rest[1:]))))
            elif typ == b"iTXt":
                k, _, rest = body.partition(b"\0")
                comp = rest[:1]
                lang, _, rest2 = rest[2:].partition(b"\0")
                _tkey, _, text = rest2.partition(b"\0")
                if comp == b"\x01":
                    text = zlib.decompress(text)
                out["texts"].append((_dec(k), text.decode("utf-8", "replace")))
        except (zlib.error, ValueError, IndexError):
            continue
        i += 12 + length
    out["xmp"].extend(v for k, v in out["texts"] if k == "XML:com.adobe.xmp")


def _scan_webp(data: bytes, out: dict) -> None:
    out["fmt"] = "webp"
    i, n = 12, len(data)
    while i + 8 <= n:
        typ, length = data[i:i + 4], int.from_bytes(data[i + 4:i + 8], "little")
        body = data[i + 8:i + 8 + length]
        if typ == b"EXIF":
            out["exif"] = body[6:] if body[:6] == b"Exif\0\0" else body
        elif typ == b"XMP ":
            out["xmp"].append(body.decode("utf-8", "replace"))
        i += 8 + length + (length & 1)


# ---------------------------------------------------------------- EXIF（最小 TIFF 解析）

_TIFF_TYPES = {1: (1, "B"), 2: (1, "s"), 3: (2, "H"), 4: (4, "I"), 5: (8, "r"),
               6: (1, "b"), 7: (1, "p"), 8: (2, "h"), 9: (4, "i"), 10: (8, "R"),
               11: (4, "f"), 12: (8, "d")}


def parse_exif(buf: bytes | None) -> dict:
    """解析 TIFF 头起的 EXIF：{"ifd0": {tag: value}, "exif": {...}, "gps": {...}}。
    ASCII→str，UNDEFINED→bytes，RATIONAL→[(分子, 分母)]，其余→int/float 或其列表。
    解析失败返回空 dict（EXIF 损坏不该让取证失败）。"""
    res: dict = {"ifd0": {}, "exif": {}, "gps": {}}
    if not buf or len(buf) < 8 or buf[:2] not in (b"II", b"MM"):
        return res
    en = "<" if buf[:2] == b"II" else ">"

    def read_ifd(off: int) -> dict:
        d: dict = {}
        if off < 0 or off + 2 > len(buf):
            return d
        count = struct.unpack_from(en + "H", buf, off)[0]
        for k in range(min(count, 512)):
            e = off + 2 + 12 * k
            if e + 12 > len(buf):
                break
            tag, typ, n = struct.unpack_from(en + "HHI", buf, e)
            if typ not in _TIFF_TYPES or n > 1 << 20:
                continue
            size, fmt = _TIFF_TYPES[typ]
            total = size * n
            pos = e + 8 if total <= 4 else struct.unpack_from(en + "I", buf, e + 8)[0]
            if pos + total > len(buf):
                continue
            try:
                if typ == 2:
                    val = _dec(bytes(buf[pos:pos + total])).split("\0")[0]
                elif typ == 7:
                    val = bytes(buf[pos:pos + total])
                elif typ in (5, 10):
                    f2 = 2 * ("I" if typ == 5 else "i")
                    val = [struct.unpack_from(en + f2, buf, pos + 8 * j) for j in range(n)]
                elif n > 1:
                    val = list(struct.unpack_from(en + fmt * n, buf, pos))
                else:
                    val = struct.unpack_from(en + fmt, buf, pos)[0]
            except struct.error:
                continue
            d[tag] = val
        return d

    try:
        first = struct.unpack_from(en + "I", buf, 4)[0]
        d0 = read_ifd(first)
        res["ifd0"] = d0
        for tag, key in ((0x8769, "exif"), (0x8825, "gps")):
            sub = d0.get(tag)
            if isinstance(sub, int):
                res[key] = read_ifd(sub)
    except struct.error:
        pass
    return res


def decode_usercomment(b: bytes) -> str:
    """EXIF UserComment（type UNDEFINED）：跳过 8 字节字符集前缀后解码。
    UNICODE 无 BOM 时按 UTF-16LE（Windows 写入者常见）。"""
    if len(b) < 8:
        return _dec(b).rstrip("\0")
    cs, body = bytes(b[:8]), bytes(b[8:])
    if cs.startswith(b"ASCII"):
        return body.decode("ascii", "replace").rstrip("\0")
    if cs.startswith(b"UNICODE"):
        if body[:2] == b"\xfe\xff":
            return body[2:].decode("utf-16-be", "replace").rstrip("\0")
        if body[:2] == b"\xff\xfe":
            return body[2:].decode("utf-16-le", "replace").rstrip("\0")
        return body.decode("utf-16-le", "replace").rstrip("\0")
    if cs.startswith(b"JIS"):
        for enc in ("iso2022_jp", "shift_jis"):
            try:
                return body.decode(enc).rstrip("\0")
            except UnicodeDecodeError:
                continue
        return body.decode("utf-8", "replace").rstrip("\0")
    if cs == b"\0" * 8:
        return _dec(body).rstrip("\0")
    return _dec(bytes(b)).rstrip("\0")


# ---------------------------------------------------------------- XMP / 国标标签 / 参数块

_XMP_FIELD_RE = re.compile(r"<(?:[\w-]+:)?(?P<n>CreatorTool|DigitalSourceType|Software|"
                           r"Title|Description|DescriptionAlt|Credit)>"
                           r"(?P<v>.*?)</(?:[\w-]+:)?(?P=n)>", re.S | re.I)
_XMP_ATTR_RE = re.compile(r"(?:[\w-]+:)?(?P<n>CreatorTool|DigitalSourceType)=\"(?P<v>[^\"]*)\"", re.I)


def xmp_fields(xmp: str) -> dict:
    """从 XMP 包里抓几个常用字段（元素或属性形式都认），值为去空白文本。"""
    out: dict = {}
    for rx in (_XMP_FIELD_RE, _XMP_ATTR_RE):
        for m in rx.finditer(xmp):
            v = re.sub(r"\s+", " ", html.unescape(m.group("v"))).strip()
            if v and m.group("n") not in out:
                out[m.group("n")] = v
    return out


def find_aigc_json(text: str) -> dict | None:
    """在任意文本里找 {"AIGC": {...}}（XMP 属性值被 XML 转义过，调用前先 unescape）。"""
    for m in re.finditer(r'"AIGC"\s*:\s*\{', text):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text, m.end() - 1)
        except ValueError:
            continue
        if isinstance(obj, dict) and any(k in obj for k in AIGC_FIELDS):
            return obj
    return None


def _clip(s: str, n: int = _PROMPT_MAX) -> str:
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def _a1111_params(v: str) -> dict:
    out: dict = {}
    lines = v.split("\n")
    neg = -1
    for i, ln in enumerate(lines):
        if ln.startswith("Negative prompt:"):
            neg = i
            break
    prompt = "\n".join(lines[:neg]) if neg >= 0 else "\n".join(lines[:-1]) if len(lines) > 1 else v
    out["prompt"] = _clip(prompt)
    for key in ("Steps", "Sampler", "CFG scale", "Seed", "Size", "Model"):
        m = re.search(r"(?<![\w])" + re.escape(key) + r":\s*([^,\n]+)", v)
        if m:
            out[key.lower().replace(" ", "_")] = m.group(1).strip()
    return out


def _comfy_params(v: str) -> dict | None:
    """ComfyUI 的 prompt/workflow 是节点图 JSON；抓采样器/检查点/文本编码节点。"""
    try:
        g = json.loads(v)
    except ValueError:
        return None
    if not isinstance(g, dict) or not any(isinstance(x, dict) and "class_type" in x for x in g.values()):
        return None
    out: dict = {}
    for node in g.values():
        if not isinstance(node, dict):
            continue
        ct, inp = node.get("class_type", ""), node.get("inputs", {}) or {}
        if "KSampler" in ct or "SamplerCustom" in ct:
            for k_src, k_dst in (("seed", "seed"), ("steps", "steps"), ("cfg", "cfg"), ("sampler_name", "sampler")):
                if k_src in inp and k_dst not in out:
                    out[k_dst] = inp[k_src]
        elif "CheckpointLoader" in ct and "ckpt_name" in inp and "model" not in out:
            out["model"] = inp["ckpt_name"]
        elif ct == "CLIPTextEncode" and "text" in inp and "prompt" not in out and len(str(inp["text"]).strip()) > 0:
            out["prompt"] = _clip(inp["text"])
    return out or None


def gen_params_from_texts(texts: list[tuple[str, str]]) -> list[dict]:
    """PNG 文本块 → 生成参数记录列表 [{generator, key, params}]。"""
    out: list[dict] = []
    seen: set[str] = set()
    for k, v in texts:
        kl = k.lower()
        if kl not in {g.lower() for g in PNG_GEN_KEYS} or not v.strip():
            continue
        gen = next(name for g, name in PNG_GEN_KEYS.items() if g.lower() == kl)
        if kl == "parameters":
            params = _a1111_params(v)
            if not any(x in params for x in ("steps", "sampler", "seed")):
                continue
        else:
            params = _comfy_params(v)
            if params is None:
                if kl in ("prompt", "workflow"):
                    continue
                try:
                    params = {"prompt": _clip(json.loads(v))}
                except ValueError:
                    params = {"prompt": _clip(v)}
        if gen in seen and kl not in ("workflow",):
            continue
        seen.add(gen)
        out.append(dict(generator=gen, key=k, params=params))
    return out


# ---------------------------------------------------------------- C2PA

_LOCK = threading.Lock()
_CTX = None                      # 进程级离线 Context（Rust 侧线程安全）
_C2PA_ERR: str | None = None     # 导入失败原因（只记一次）

# 完全离线：不拉远程清单、不查 OCSP；allowed_network_hosts 为空 = 不允许任何主机。
_OFFLINE_SETTINGS = {"verify": {"remote_manifest_fetch": False, "ocsp_fetch": False},
                     "core": {"allowed_network_hosts": []}}


def c2pa_available() -> bool:
    return _import_c2pa() is not None


def _import_c2pa():
    global _C2PA_ERR
    try:
        import c2pa  # noqa: PLC0415
        return c2pa
    except Exception as e:  # noqa: BLE001  DLL 缺失 / 平台不支持
        if _C2PA_ERR is None:
            _C2PA_ERR = f"{type(e).__name__}: {e}"
        return None


def _offline_context(trust_pem: str | None = None):
    c2pa = _import_c2pa()
    if c2pa is None:
        return None
    cfg = json.loads(json.dumps(_OFFLINE_SETTINGS))
    if trust_pem:
        cfg["trust"] = {"user_anchors": trust_pem}
    return c2pa.Context.from_dict(cfg)


def _get_context():
    """进程级共享 Context（首次创建加锁；Reader 可多线程共用）。"""
    global _CTX
    with _LOCK:
        if _CTX is None:
            _CTX = _offline_context()
        return _CTX


# 失败码分类：哈希绑定失效（签名后文件被改） vs 其它（签名无效/证书吊销等）
_HASH_MISMATCH = {"assertion.dataHash.mismatch", "assertion.hashedURI.mismatch",
                  "assertion.dataHash.multiple", "assertion.hashedURI.multiple"}
_UNTRUSTED = {"signingCredential.untrusted", "signingCredential.notTrusted"}


def _short_source(iri: str) -> str:
    return iri.rsplit("/", 1)[-1] if isinstance(iri, str) else str(iri)


def _manifest_source_types(m: dict) -> list[str]:
    types: list[str] = []
    for a in m.get("assertions") or []:
        if not str(a.get("label", "")).startswith("c2pa.actions"):
            continue
        for act in (a.get("data") or {}).get("actions") or []:
            dst = act.get("digitalSourceType")
            if dst and _short_source(dst) not in types:
                types.append(_short_source(dst))
    return types


def read_c2pa(data: bytes, trust_pem: str | None = None) -> dict | None:
    """读取并验签 C2PA 凭证。无凭证返回 None；否则
    {"state", "trusted", "failures", "successes", "generator", "generator_version",
     "issuer", "signer", "alg", "source_types", "ai", "instance_id", "title",
     "tampered", "hash_mismatch", "embedded", "note"}。
    c2pa 库不可用 / 解析失败 → {"error": 原因}。"""
    c2pa = _import_c2pa()
    if c2pa is None:
        return {"error": f"c2pa 库不可用（{_C2PA_ERR}）"}
    ctx = _get_context() if not trust_pem else _offline_context(trust_pem)
    if ctx is None:
        return {"error": "c2pa Context 创建失败"}
    try:
        reader = c2pa.Reader.try_create(format_or_path=None, stream=io.BytesIO(data), context=ctx)
        if reader is None:
            return None
        try:
            d = json.loads(reader.json())
            embedded = bool(reader.is_embedded)
        finally:
            reader.close()
    except Exception as e:  # noqa: BLE001
        return {"error": f"C2PA 解析失败: {type(e).__name__}: {e}"}
    finally:
        if trust_pem:
            ctx.close()
    label = d.get("active_manifest")
    active = (d.get("manifests") or {}).get(label) or {}
    vr = ((d.get("validation_results") or {}).get("activeManifest")) or {}
    failures = [f.get("code", "") for f in vr.get("failure") or []]
    successes = [f.get("code", "") for f in vr.get("success") or []]
    infos = [f.get("code", "") for f in vr.get("informational") or []]
    state = str(d.get("validation_state") or "")
    trusted = state.lower() == "trusted" or "signingCredential.trusted" in successes
    hash_mismatch = bool(set(failures) & _HASH_MISMATCH)
    other_fail = [c for c in failures if c not in _HASH_MISMATCH and c not in _UNTRUSTED]
    tampered = state.lower() == "invalid" or hash_mismatch or bool(other_fail)
    info = active.get("claim_generator_info") or [{}]
    generator = active.get("claim_generator") or (info[0].get("name") if info and isinstance(info[0], dict) else "") or ""
    version = info[0].get("version", "") if info and isinstance(info[0], dict) else ""
    sig = active.get("signature_info") or {}
    source_types = _manifest_source_types(active)
    # 活动清单没写 AI 来源时再看清单库里的成分清单（素材里含 AI 生成图）
    ai = any(t in AI_SOURCE_TYPES for t in source_types)
    via_ingredient = False
    if not ai:
        for lab, m in (d.get("manifests") or {}).items():
            if lab != label and any(t in AI_SOURCE_TYPES for t in _manifest_source_types(m)):
                ai = via_ingredient = True
                break
    note = ""
    if hash_mismatch and "signingCredential.untrusted" in failures:
        note = "签发方不在信任锚内；"
    if via_ingredient:
        note += "AI 来源来自成分清单；"
    if "signingCredential.ocsp.skipped" in infos:
        note = (note + "离线未查吊销").rstrip("；") + "；"
    return dict(state=state, trusted=trusted, failures=failures, successes=successes,
                generator=str(generator), generator_version=str(version),
                issuer=str(sig.get("issuer", "")), signer=str(sig.get("common_name", "")),
                alg=str(sig.get("alg", "")), source_types=source_types, ai=ai,
                instance_id=str(active.get("instance_id", "")), title=str(active.get("title", "")),
                tampered=tampered, hash_mismatch=hash_mismatch, other_failures=other_fail,
                embedded=embedded, note=note.strip("；"))


# ---------------------------------------------------------------- 汇总入口

def load_producer_table(path: str | Path | None = None) -> dict[str, str]:
    """可选的 models/aigc_producers.json：{"通义万相": "阿里云通义万相", "编码27位": "名称"}。"""
    if not path:
        return {}
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_producer(code: str, table: dict[str, str]) -> str:
    """制作方名称/编码 → 展示名。27 位编码无对照时提示去官方平台校验。"""
    code = (code or "").strip()
    if not code:
        return ""
    if code in table:
        return table[code]
    if _PRODUCER_CODE.match(code):
        return f"服务提供者编码 {code}（归属可在 gcmark.com 校验）"
    for rx, name in _PRODUCER_RES:
        if rx.search(code):
            return f"{code}（{name}）"
    return code


def scan_ids(data: bytes, *, trust_pem: str | None = None, use_c2pa: bool = True,
             producers_table: dict[str, str] | None = None,
             origin: str | None = None) -> dict:
    """一份图片文件的原始字节 → 生成标识报告：
    {"fmt", "flags": [...], "level", "summary": {generator, generator_source, ids[]},
     "c2pa", "aigc", "gen_params", "exif": {software, artist, description, usercomment},
     "xmp": {...}, "has_xmp"}
    flags 的 type 与 engine 约定：c2pa_valid / c2pa_camera / c2pa_tampered /
    c2pa_manifest / aigc_label / gen_params / ai_generated_tag / ps_edit_tag /
    metadata_stripped。origin 非空（文档抽取件）时不报 metadata_stripped。"""
    table = producers_table or {}
    cont = scan_container(data)
    ex = parse_exif(cont["exif"])
    ifd0, exif_ifd = ex["ifd0"], ex["exif"]
    software, artist = str(ifd0.get(0x0131, "") or ""), str(ifd0.get(0x013B, "") or "")
    desc = str(ifd0.get(0x010E, "") or "")
    uc = decode_usercomment(exif_ifd[0x9286]) if 0x9286 in exif_ifd else ""
    xmp_raw = "\n".join(cont["xmp"])
    xmp = html.unescape(xmp_raw)[:_XMP_MAX]
    xf = xmp_fields(xmp)
    flags: list[dict] = []
    ids: list[dict] = []
    generator, gen_src = "", ""

    # 0. 国标 AIGC 标签先查：C2PA 失败详情要提示"写入标签会破坏哈希绑定"
    aigc, aigc_where = None, ""
    _uc_text = uc
    for _where, _text in ([("XMP", xmp)] if xmp else []) + ([("EXIF UserComment", _uc_text)] if _uc_text else []):
        _obj = find_aigc_json(_text)
        if _obj:
            aigc, aigc_where = _obj, _where
            break
    aigc_hint = aigc is not None

    # 1. C2PA（先做字节门控，避免每张图都进 Rust 解析）
    c2pa_rep = None
    if use_c2pa and b"c2pa" in data:
        c2pa_rep = read_c2pa(data, trust_pem)
        if c2pa_rep is None:
            c2pa_rep = {"error": "检测到 c2pa 字节但无清单"}
        if "error" in c2pa_rep:
            flags.append(dict(type="c2pa_manifest", confidence=0.5,
                              detail=f"检测到 C2PA 凭证字节但未解析：{c2pa_rep['error']}（未验签）"))
        else:
            who = c2pa_rep["generator"] + (f" {c2pa_rep['generator_version']}" if c2pa_rep["generator_version"] else "")
            src = "、".join(_SOURCE_TYPE_LABEL.get(t, t) for t in c2pa_rep["source_types"]) or "未声明数字来源"
            sig_by = f"签发方 {c2pa_rep['issuer'] or c2pa_rep['signer'] or '未知'}"
            if c2pa_rep["tampered"]:
                if c2pa_rep["hash_mismatch"]:
                    why = ("哈希绑定失效——签名后文件被修改（裁剪/重存/写入元数据都会这样"
                           + ("，含国标 AIGC 标签写入" if aigc_hint else "") + "）；原凭证的来源声明仍可读，但文件已不是签名时的原始字节")
                else:
                    why = "清单校验未通过：" + "、".join(c2pa_rep["other_failures"] or c2pa_rep["failures"])
                flags.append(dict(type="c2pa_tampered", confidence=0.95,
                                  detail=f"C2PA 凭证：{who}，{src}；{why}。{sig_by}",
                                  generator=c2pa_rep["generator"], issuer=c2pa_rep["issuer"],
                                  source_types=c2pa_rep["source_types"], failures=c2pa_rep["failures"],
                                  instance_id=c2pa_rep["instance_id"]))
            elif c2pa_rep["trusted"]:
                if c2pa_rep["ai"]:
                    flags.append(dict(type="c2pa_valid", confidence=0.99,
                                      detail=f"C2PA 可信签名：{who} 声明 {src}；{sig_by}（{c2pa_rep['alg']}）",
                                      generator=c2pa_rep["generator"], issuer=c2pa_rep["issuer"],
                                      signer=c2pa_rep["signer"], source_types=c2pa_rep["source_types"],
                                      instance_id=c2pa_rep["instance_id"], trusted=True))
                else:
                    flags.append(dict(type="c2pa_camera", confidence=0.99,
                                      detail=f"C2PA 可信签名：{src}；{sig_by}（真实拍摄/非 AI 来源）",
                                      generator=c2pa_rep["generator"], issuer=c2pa_rep["issuer"],
                                      source_types=c2pa_rep["source_types"],
                                      instance_id=c2pa_rep["instance_id"], trusted=True))
            else:
                flags.append(dict(type="c2pa_manifest", confidence=0.9,
                                  detail=f"C2PA 凭证（签名有效，签发方不在信任锚内——未受信）：{who}，{src}；{sig_by}",
                                  generator=c2pa_rep["generator"], issuer=c2pa_rep["issuer"],
                                  source_types=c2pa_rep["source_types"], trusted=False,
                                  instance_id=c2pa_rep["instance_id"]))
            if c2pa_rep["instance_id"]:
                ids.append(dict(kind="c2pa_instance", label="C2PA 实例 ID", value=c2pa_rep["instance_id"]))
            if c2pa_rep["issuer"] or c2pa_rep["signer"]:
                ids.append(dict(kind="c2pa_signer", label="C2PA 签发方",
                                value=c2pa_rep["issuer"] or c2pa_rep["signer"]))
            if c2pa_rep["generator"] and not generator:
                generator, gen_src = c2pa_rep["generator"], "c2pa"

    # 2. 国标 AIGC 隐式标识（XMP 属性 / EXIF UserComment / 任意文本块）——上面只查了
    #    XMP 与 UserComment，这里补文本块；已找到就不再重复解析
    if aigc is None:
        for where, text in [(f"PNG 文本块 {k}", v) for k, v in cont["texts"]
                            if k != "XML:com.adobe.xmp" and len(v) < 1 << 18]:
            obj = find_aigc_json(text)
            if obj is None and text.strip().startswith("{"):
                try:
                    cand = json.loads(text)
                    obj = cand.get("AIGC") if isinstance(cand, dict) and isinstance(cand.get("AIGC"), dict) else None
                except ValueError:
                    obj = None
            if obj:
                aigc, aigc_where = obj, where
                break
    if aigc:
        label = str(aigc.get("Label", "")).strip()
        producer_raw = str(aigc.get("ContentProducer", "") or "").strip()
        producer = resolve_producer(producer_raw, table)
        conf = {"1": 0.95, "2": 0.7, "3": 0.55}.get(label, 0.6)
        meaning = AIGC_LABEL_MEANING.get(label, f"Label={label!r}")
        parts = [f"国标 GB 45438 AIGC 隐式标识（{aigc_where}）：{meaning}"]
        if producer_raw:
            parts.append(f"制作方 {producer}")
        if aigc.get("ProduceID"):
            parts.append(f"ProduceID {aigc['ProduceID']}")
        if aigc.get("ContentPropagator"):
            parts.append(f"传播方 {resolve_producer(str(aigc['ContentPropagator']), table)}"
                         + (f"（PropagateID {aigc['PropagateID']}）" if aigc.get("PropagateID") else ""))
        flags.append(dict(type="aigc_label", confidence=conf, detail="；".join(parts) + "。元数据类标识，裁剪重存会丢失",
                          label=label, content_producer=producer_raw, producer=producer,
                          produce_id=str(aigc.get("ProduceID", "") or ""),
                          content_propagator=str(aigc.get("ContentPropagator", "") or ""),
                          propagate_id=str(aigc.get("PropagateID", "") or ""), where=aigc_where))
        if aigc.get("ProduceID"):
            ids.append(dict(kind="produce_id", label="ProduceID", value=str(aigc["ProduceID"])))
        if aigc.get("PropagateID"):
            ids.append(dict(kind="propagate_id", label="PropagateID", value=str(aigc["PropagateID"])))
        if not generator and producer_raw:
            generator, gen_src = producer, "aigc"

    # 3. 生成器参数块
    gps = gen_params_from_texts(cont["texts"])
    for g in gps:
        p = g["params"]
        bits = [f"{k}={v}" for k, v in p.items() if k != "prompt"]
        prompt = p.get("prompt", "")
        detail = f"出图参数块（PNG {g['key']}）：{g['generator']}" + (f"；提示词「{prompt}」" if prompt else "") \
            + ("；" + "，".join(bits) if bits else "")
        flags.append(dict(type="gen_params", confidence=0.9, detail=detail, generator=g["generator"],
                          key=g["key"], params=p))
        if not generator:
            generator, gen_src = g["generator"], "gen_params"

    # 4. 生成器名 / 数字来源类型 / 编辑软件
    creator_tool = xf.get("CreatorTool", "")
    blob_parts = [("EXIF Software", software), ("EXIF Artist", artist), ("EXIF ImageDescription", desc),
                  ("EXIF UserComment", uc), ("XMP CreatorTool", creator_tool), ("XMP", xmp)]
    blob_parts += [(f"PNG 文本块 {k}", v) for k, v in cont["texts"] if k != "XML:com.adobe.xmp"]
    blob_parts += [("JPEG COM", c) for c in cont["comments"]]
    for field, val in blob_parts:
        if not val:
            continue
        hit = next(((name, m) for rx, name in _PRODUCER_RES for m in [rx.search(val)] if m), None)
        if hit:
            name, m = hit
            flags.append(dict(type="ai_generated_tag", confidence=0.95,
                              detail=f"元数据含 AI 生成器标记: {m.group(0)}（{name}；{field}）",
                              generator=name, where=field, match=m.group(0)))
            if not generator:
                generator, gen_src = name, "producer"
            break
    dst = xf.get("DigitalSourceType", "")
    if not dst:
        m = _SOURCE_TYPE_RE.search(xmp)
        dst = m.group(1) if m else ""
    dst_short = _short_source(dst)
    if dst_short in AI_SOURCE_TYPES and not (c2pa_rep and "error" not in c2pa_rep and c2pa_rep["source_types"]):
        flags.append(dict(type="ai_generated_tag", confidence=0.9,
                          detail=f"IPTC 数字来源类型 = {_SOURCE_TYPE_LABEL.get(dst_short, dst_short)}（XMP DigitalSourceType）",
                          generator=dst_short, where="XMP DigitalSourceType"))
        if not generator:
            generator, gen_src = dst_short, "producer"
    for field, val in blob_parts[:5]:
        if val and EDITORS.search(val):
            flags.append(dict(type="ps_edit_tag", confidence=0.85,
                              detail=f"元数据含图像编辑软件: {EDITORS.search(val).group(0)}"))
            break
    # 有 C2PA 凭证就不算"元数据被清洗"——凭证本身就是元数据
    if (cont["fmt"] == "jpeg" and origin is None and not software and not artist and not desc
            and not cont["xmp"] and not any(f["type"].startswith("c2pa") for f in flags)):
        flags.append(dict(type="metadata_stripped", confidence=0.3,
                          detail="EXIF 元数据为空（常见于导出图/AI 图/刻意清洗）"))

    # 5. 证据等级：可信签名且来源为 AI = confirmed；国标 Label=1 / 参数块 / 生成器名 /
    #    凭证声明 AI 来源（含被改过的凭证）= declared；Label=2 = likely；Label=3 = suspect
    types = {f["type"] for f in flags}
    lab = next((f["label"] for f in flags if f["type"] == "aigc_label"), None)
    c2pa_ai_declared = any(f["type"] in ("c2pa_tampered", "c2pa_manifest")
                           and set(f.get("source_types") or ()) & AI_SOURCE_TYPES for f in flags)
    if "c2pa_valid" in types:
        level = "confirmed"
    elif lab == "1" or types & {"gen_params", "ai_generated_tag"} or c2pa_ai_declared:
        level = "declared"
    elif lab == "2":
        level = "likely"
    elif lab == "3":
        level = "suspect"
    else:
        level = "none"
    return dict(fmt=cont["fmt"], flags=flags, level=level,
                summary=dict(generator=generator, generator_source=gen_src, ids=ids),
                c2pa=c2pa_rep, aigc=aigc, gen_params=gps,
                exif=dict(software=software, artist=artist, description=desc, usercomment=uc[:2000]),
                xmp=xf, has_xmp=bool(cont["xmp"]))
