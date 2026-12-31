#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 生成鉴定测试套件（cc_forensic_ids / cc_forensic_wm / cc_forensic_ai / 引擎接入）
================================================================================
覆盖四层：
  A. 容器与 EXIF 解析——Pillow 作为独立写入器交叉验证 JPEG/PNG/WebP 的 EXIF
     （UserComment 三种字符集前缀）、XMP；手造大端 TIFF；损坏 EXIF 不崩。
  B. 国标 GB 45438 AIGC 隐式标识——XMP 属性（TC260:AIGC）/ 抖音式 <dc:aigc> /
     UserComment；Label 1/2/3 → declared/likely/suspect；制作方编码与外部对照表。
  C. C2PA——自建三级测试链签 JPEG/PNG：默认信任锚 → 未受信（declared）；
     加信任锚 → c2pa_valid（confirmed）/ c2pa_camera（真实拍摄，不算 AI）；
     改像素字节 → c2pa_tampered（dataHash.mismatch）；Pillow 重存 → 凭证丢失；
     签名后写入 AIGC 标签 → 哈希失效且详情说明原因；库缺失 → 字节嗅探兜底。
  D. SDXL 隐形水印——自研编码器嵌水印：原图 / JPEG 4:4:4 / 对齐裁剪 / 偶数偏移
     裁剪（deep 搜索救回）/ 2 倍放大缩回；奇数偏移与 JPEG 4:2:0 为能力边界；
     负样本（随机纹理 + 真实子集图）零误报；<256px 跳过。
  E. 像素模型后端——无模型 / 无 onnxruntime 优雅返回 None；torch 导出一个极小
     ONNX 验证预处理（RGB 顺序、归一化）、滑窗聚合、门槛覆盖（torch 缺失则 SKIP）。
  F. 生成器名 / 编辑软件 / 误报——"diffusion MRI" 说明文字不得被当成生成器。
  G. 文档内嵌——docx zip 成员 / PDF DCTDecode 流 / 旧版 Office 字节区间 都能
     回读原始字节并检出标识。
  H. 确定性——同输入两次结果逐位一致。

用法：python cc_forensictest.py  （产物在 selftest_out/forensictest/）
"""
from __future__ import annotations

import datetime
import io
import json
import shutil
import struct
import sys
import zipfile
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.stdout.reconfigure(encoding="utf-8")
import cc_forensic_ids as cfi  # noqa: E402
import cc_forensic_wm as cfw   # noqa: E402
import cc_forensic_ai as cfa   # noqa: E402
import cc_config as ccc        # noqa: E402
import copycatch_engine as ce  # noqa: E402

OUT = HERE / "selftest_out" / "forensictest"
RESULTS: list[tuple[str, bool, str]] = []
FCFG = dict(ccc.DEFAULTS["forensic"])
AI = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
CAM = "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"：{detail}" if detail else ""), flush=True)


def skip(name: str, why: str) -> None:
    print(f"[SKIP] {name}：{why}", flush=True)


def types(flags: list[dict]) -> list[str]:
    return [f["type"] for f in flags]


def one(flags: list[dict], t: str) -> dict | None:
    return next((f for f in flags if f["type"] == t), None)


def tex(h=120, w=160, seed=0) -> np.ndarray:
    r = np.random.default_rng(seed)
    return cv2.GaussianBlur(r.integers(0, 256, (h, w, 3)).astype(np.uint8), (0, 0), 0.8)


# ---------------------------------------------------------------- A. 容器与 EXIF

def test_containers() -> None:
    from PIL import Image
    from PIL.ExifTags import IFD
    from PIL.PngImagePlugin import PngInfo
    # Pillow 的 ASCII 类字段写入会把非 ASCII 字符替换成 '?'（它的写入限制，不是本
    # 模块的解析问题），所以 ASCII 前缀用例用纯 ASCII JSON，其余字段也用 ASCII。
    aigc = {"AIGC": {"Label": "1", "ContentProducer": "测试制作方", "ProduceID": "PID-0001",
                     "ReservedCode1": "", "ContentPropagator": "测试传播平台", "PropagateID": "XID-0001",
                     "ReservedCode2": ""}}
    js = json.dumps(aigc, ensure_ascii=False)
    js_ascii = json.dumps(aigc, ensure_ascii=True)
    img = Image.fromarray(tex())
    for enc, cs, body in (("ASCII", b"ASCII\0\0\0", js_ascii.encode("utf-8")),
                          ("UNICODE", b"UNICODE\0", b"\xff\xfe" + js.encode("utf-16-le")),
                          ("ZERO", b"\0" * 8, js.encode("utf-8"))):
        ex = Image.Exif()
        ex[0x010E], ex[0x0131], ex[0x013B] = "desc text", "CopyCatch ExifWriter", "tester"
        ex.get_ifd(IFD.Exif)[0x9286] = cs + body
        for fmt in ("JPEG", "PNG", "WEBP"):
            buf = io.BytesIO()
            img.save(buf, fmt, exif=ex)
            r = cfi.scan_ids(buf.getvalue())
            f = one(r["flags"], "aigc_label")
            producer = json.loads(r["exif"]["usercomment"])["AIGC"]["ContentProducer"]
            ok = (f is not None and f["where"] == "EXIF UserComment" and f["label"] == "1"
                  and f["produce_id"] == "PID-0001" and f["propagate_id"] == "XID-0001"
                  and producer == aigc["AIGC"]["ContentProducer"]
                  and r["exif"]["software"] == "CopyCatch ExifWriter"
                  and r["exif"]["artist"] == "tester" and r["exif"]["description"] == "desc text"
                  and r["fmt"] == fmt.lower() and r["level"] == "declared")
            check(f"A1 {fmt} EXIF UserComment/{enc}（Pillow 写入）", ok,
                  "" if ok else f"flags={types(r['flags'])} exif={r['exif']} where={f and f['where']}")
    xmp = ('<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           '<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
           'xmp:CreatorTool="CopyCatch XmpWriter"/></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode("utf-8")
    for fmt in ("JPEG", "PNG", "WEBP"):
        buf = io.BytesIO()
        if fmt == "PNG":
            pi = PngInfo()
            pi.add_itxt("XML:com.adobe.xmp", xmp.decode("utf-8"))
            img.save(buf, fmt, pnginfo=pi)
        else:
            img.save(buf, fmt, xmp=xmp)
        r = cfi.scan_ids(buf.getvalue())
        check(f"A3 {fmt} XMP CreatorTool 解析", r["xmp"].get("CreatorTool") == "CopyCatch XmpWriter" and r["has_xmp"],
              str(r["xmp"]))
    # A2 手造大端 TIFF：IFD0{Software, ExifIFD 指针}，ExifIFD{UserComment(UNICODE, UTF-16BE BOM)}。
    #    >4 字节的值放在数据区、条目里存偏移（TIFF 规范）。
    uc = b"UNICODE\0" + b"\xfe\xff" + js.encode("utf-16-be")
    sw = b"BigEnd\0"
    n0, n1 = 2, 1
    ifd0_off = 8
    exif_off = ifd0_off + 2 + 12 * n0 + 4
    uc_off = exif_off + 2 + 12 * n1 + 4
    sw_off = uc_off + len(uc)
    b = bytearray(b"MM\0*" + struct.pack(">I", ifd0_off))
    b += struct.pack(">H", n0)
    b += struct.pack(">HHII", 0x0131, 2, len(sw), sw_off)
    b += struct.pack(">HHII", 0x8769, 4, 1, exif_off)
    b += struct.pack(">I", 0)
    b += struct.pack(">H", n1)
    b += struct.pack(">HHII", 0x9286, 7, len(uc), uc_off)
    b += struct.pack(">I", 0)
    b += uc + sw
    ex = cfi.parse_exif(bytes(b))
    ok = (ex["ifd0"].get(0x0131) == "BigEnd" and ex["ifd0"].get(0x8769) == exif_off
          and cfi.decode_usercomment(ex["exif"][0x9286]) == js)
    check("A2 大端 TIFF/EXIF 解析（手造 MM，UserComment UTF-16BE）", ok, str({k: {hex(t): str(v)[:30] for t, v in d.items()} for k, d in ex.items()}))
    bad = cfi.parse_exif(b"II*\0\x00\x00\x00\x08\x00\x01\xff\xff\x07\x00\x04\x00\x00\x00\xff\xff\xff\xff")
    check("A4 损坏 EXIF 不崩且返回空", bad == {"ifd0": {}, "exif": {}, "gps": {}})
    check("A4 空输入", cfi.parse_exif(None) == {"ifd0": {}, "exif": {}, "gps": {}})


# ---------------------------------------------------------------- B. 国标 AIGC 标签

def test_aigc_labels() -> None:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo
    img = Image.fromarray(tex())

    def xmp_with(attr_value: str, extra: str = "") -> bytes:
        return (f'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
                f'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" '
                f'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:TC260="http://www.tc260.org.cn/ns/AIGC/1.0/" '
                f'xmlns:dc="http://purl.org/dc/elements/1.1/" xmp:CreatorTool="CopyCatch Gen 1.0" '
                f'TC260:AIGC="{attr_value}"{extra}/></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode("utf-8")

    def esc(s: str) -> str:
        return s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")

    lab1 = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "通义万相", "ProduceID": "P-2025-0001",
                                "ReservedCode1": "", "ContentPropagator": "", "PropagateID": "", "ReservedCode2": ""}},
                      ensure_ascii=False)
    for fmt in ("JPEG", "PNG", "WEBP"):
        buf = io.BytesIO()
        x = xmp_with(esc(lab1))
        if fmt == "PNG":
            pi = PngInfo()
            pi.add_itxt("XML:com.adobe.xmp", x.decode("utf-8"))
            img.save(buf, fmt, pnginfo=pi)
        else:
            img.save(buf, fmt, xmp=x)
        r = cfi.scan_ids(buf.getvalue())
        f = one(r["flags"], "aigc_label")
        check(f"B1 {fmt} XMP TC260:AIGC → aigc_label（Label=1，declared）",
              f is not None and f["where"] == "XMP" and f["label"] == "1" and r["level"] == "declared"
              and f["content_producer"] == "通义万相" and "阿里云通义万相" in f["producer"]
              and any(i["kind"] == "produce_id" and i["value"] == "P-2025-0001" for i in r["summary"]["ids"])
              and r["level"] == "declared",
              f"flags={types(r['flags'])} level={r['level']} producer={f and f['producer']}")
    buf = io.BytesIO()
    img.save(buf, "JPEG", xmp=xmp_with(esc(lab1)))
    r = cfi.scan_ids(buf.getvalue())
    f = one(r["flags"], "aigc_label")
    check("B1 JPEG XMP TC260:AIGC 详情含制作方与 ProduceID", f is not None and "通义万相" in f["detail"] and "P-2025-0001" in f["detail"], f and f["detail"])
    for label, level in (("2", "likely"), ("3", "suspect")):
        js = json.dumps({"AIGC": {"Label": label, "ContentProducer": "X", "ProduceID": "L"}})
        buf = io.BytesIO()
        img.save(buf, "JPEG", xmp=xmp_with(esc(js)))
        r = cfi.scan_ids(buf.getvalue())
        check(f"B3 Label={label} → {level}", r["level"] == level and one(r["flags"], "aigc_label")["label"] == label, f"level={r['level']}")
    # 抖音式：<dc:aigc> 元素 + JSON 内嵌（XML 转义）
    douyin = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
              'xmlns:dc="http://purl.org/dc/elements/1.1/"><rdf:Description><dc:aigc>' + esc(lab1) +
              '</dc:aigc></rdf:Description></rdf:RDF></x:xmpmeta>')
    buf = io.BytesIO()
    img.save(buf, "JPEG", xmp=douyin.encode("utf-8"))
    r = cfi.scan_ids(buf.getvalue())
    check("B5 抖音式 <dc:aigc> 元素", one(r["flags"], "aigc_label") is not None and r["aigc"]["ContentProducer"] == "通义万相", types(r["flags"]))
    # 制作方编码：27 位 → 编码提示；外部对照表 → 名称
    code = "91330100MA2CFLDG4R000000000"   # 27 位
    js = json.dumps({"AIGC": {"Label": "1", "ContentProducer": code, "ProduceID": "C1"}})
    r = cfi.scan_ids(_jpeg_with_xmp(xmp_with(esc(js))))
    f = one(r["flags"], "aigc_label")
    check("B4 27 位服务提供者编码（无对照）→ 编码提示", f is not None and code in f["producer"] and "编码" in f["producer"], f and f["producer"])
    tbl = cfi.load_producer_table(_write_json("producers.json", {code: "某厂出图"}))
    r = cfi.scan_ids(_jpeg_with_xmp(xmp_with(esc(js))), producers_table=tbl)
    check("B4 外部对照表 models/aigc_producers.json → 名称", one(r["flags"], "aigc_label")["producer"] == "某厂出图")
    # 传播侧字段
    js = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "A", "ProduceID": "pa", "ContentPropagator": "B平台", "PropagateID": "pb"}})
    r = cfi.scan_ids(_jpeg_with_xmp(xmp_with(esc(js))))
    f = one(r["flags"], "aigc_label")
    check("B2 传播方/PropagateID 进入 ids", f is not None and f["propagate_id"] == "pb" and any(i["kind"] == "propagate_id" for i in r["summary"]["ids"]))
    # 无标签的普通图：不得有 aigc_label；JPEG EXIF 空仍报 metadata_stripped
    r = cfi.scan_ids(_jpeg_bytes(img))
    check("B6 普通图无 aigc_label，JPEG 报 metadata_stripped", one(r["flags"], "aigc_label") is None and one(r["flags"], "metadata_stripped") is not None, types(r["flags"]))
    r = cfi.scan_ids(_jpeg_bytes(img), origin="doc.docx::word/media/x.jpeg")
    check("B6 文档抽取件不报 metadata_stripped", one(r["flags"], "metadata_stripped") is None, types(r["flags"]))


def _jpeg_bytes(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _jpeg_with_xmp(xmp: bytes) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(tex()).save(buf, "JPEG", xmp=xmp, quality=92)
    return buf.getvalue()


def _write_json(name: str, obj) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return p


# ---------------------------------------------------------------- C. C2PA

def _cert(subject, issuer_name, issuer_pub, pub, sign_key, ca):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import ExtendedKeyUsageOID
    now = datetime.datetime.now(datetime.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer_name)
         .public_key(pub).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=3650))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=not ca, key_encipherment=False,
                                      data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False))
    if issuer_pub is not None:
        b = b.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_pub), critical=False)
    if not ca:
        b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=True)
    return b.sign(sign_key, hashes.SHA256())


def _test_chain():
    """三级测试链：Root ← Intermediate ← Signer。返回 (root_pem, chain_pem, key_pem)。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def nm(cn, org):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                          x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "FOR TESTING ONLY"),
                          x509.NameAttribute(NameOID.ORGANIZATION_NAME, org)])
    rk = ec.generate_private_key(ec.SECP256R1())
    root = _cert(nm("Root CA", "CopyCatch Forensic Test"), nm("Root CA", "CopyCatch Forensic Test"), None, rk.public_key(), rk, True)
    ik = ec.generate_private_key(ec.SECP256R1())
    inter = _cert(nm("Intermediate CA", "CopyCatch Forensic Test"), root.subject, rk.public_key(), ik.public_key(), rk, True)
    lk = ec.generate_private_key(ec.SECP256R1())
    leaf = _cert(nm("CopyCatch Test Signer", "CopyCatch Forensic Test"), inter.subject, ik.public_key(), lk.public_key(), ik, False)
    pem = lambda c: c.public_bytes(serialization.Encoding.PEM).decode()  # noqa: E731
    key = lk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    return pem(root), pem(leaf) + pem(inter), key


def _c2pa_sign(data: bytes, mime: str, dst: str, chain_pem: str, key_pem: str) -> bytes:
    import c2pa
    man = {"claim_generator_info": [{"name": "CopyCatch Forensic Test Gen", "version": "2.0"}],
           "title": "forensic test fixture",
           "assertions": [{"label": "c2pa.actions",
                           "data": {"actions": [{"action": "c2pa.created", "digitalSourceType": dst}]}}]}
    signer = c2pa.Signer.from_info(c2pa.C2paSignerInfo("es256", chain_pem.encode(), key_pem.encode(), None))
    out = io.BytesIO()
    with c2pa.Builder.from_json(json.dumps(man)) as b, io.BytesIO(data) as s:
        b.sign(signer, mime, s, out)
    return out.getvalue()


def test_c2pa() -> None:
    if not cfi.c2pa_available():
        skip("C.* C2PA", f"c2pa 库不可用：{cfi._C2PA_ERR}")
        return
    root_pem, chain_pem, key_pem = _test_chain()
    from PIL import Image
    jpg = _jpeg_bytes(Image.fromarray(tex(seed=1)))
    pil = Image.fromarray(tex(seed=2))
    png = io.BytesIO()
    pil.save(png, "PNG")
    png = png.getvalue()
    OUT.mkdir(parents=True, exist_ok=True)
    fixtures = {}
    for name, data, mime, dst in (("ai.jpg", jpg, "image/jpeg", AI), ("cam.png", png, "image/png", CAM), ("ai.png", png, "image/png", AI)):
        signed = _c2pa_sign(data, mime, dst, chain_pem, key_pem)
        (OUT / f"c2pa_{name}").write_bytes(signed)
        fixtures[name] = signed
    # C1 默认信任锚：签名有效但未受信
    for name in ("ai.jpg", "ai.png"):
        r = cfi.scan_ids(fixtures[name])
        f = one(r["flags"], "c2pa_manifest")
        check(f"C1 {name} 默认信任锚 → c2pa_manifest（未受信，declared）",
              f is not None and f["trusted"] is False and r["level"] == "declared"
              and f["generator"] == "CopyCatch Forensic Test Gen" and f["source_types"] == ["trainedAlgorithmicMedia"]
              and one(r["flags"], "metadata_stripped") is None and r["c2pa"]["state"] == "Valid",
              f"flags={types(r['flags'])} level={r['level']} state={r['c2pa'] and r['c2pa']['state']}")
    # C2 加信任锚
    r = cfi.scan_ids(fixtures["ai.jpg"], trust_pem=root_pem)
    f = one(r["flags"], "c2pa_valid")
    check("C2 ai.jpg + 信任锚 → c2pa_valid（confirmed）",
          f is not None and r["level"] == "confirmed" and f["trusted"] and f["issuer"] == "CopyCatch Forensic Test"
          and any(i["kind"] == "c2pa_instance" for i in r["summary"]["ids"]) and r["c2pa"]["state"] == "Trusted",
          f"flags={types(r['flags'])} level={r['level']}")
    r = cfi.scan_ids(fixtures["cam.png"], trust_pem=root_pem)
    check("C2 cam.png + 信任锚 → c2pa_camera（真实拍摄，level=none）",
          one(r["flags"], "c2pa_camera") is not None and r["level"] == "none" and one(r["flags"], "c2pa_valid") is None,
          f"flags={types(r['flags'])} level={r['level']}")
    # C3 改像素字节（主图 SOS 之后）→ 哈希失效
    for name in ("ai.jpg", "ai.png"):
        raw = bytearray(fixtures[name])
        if name.endswith(".jpg"):
            pos = raw.rfind(b"\xff\xda")
        else:
            pos = raw.find(b"IDAT") + 12
        raw[pos + 40] ^= 0x5A
        r = cfi.scan_ids(bytes(raw), trust_pem=root_pem)
        f = one(r["flags"], "c2pa_tampered")
        check(f"C3 {name} 改像素 → c2pa_tampered（dataHash.mismatch，declared）",
              f is not None and "assertion.dataHash.mismatch" in f["failures"] and r["level"] == "declared"
              and "哈希绑定失效" in f["detail"] and one(r["flags"], "c2pa_valid") is None,
              f"flags={types(r['flags'])} fail={f and f['failures']} level={r['level']}")
    # C4 Pillow 重存 → 凭证丢失（能力边界）
    re = io.BytesIO()
    Image.open(io.BytesIO(fixtures["ai.jpg"])).save(re, "JPEG", quality=90)
    r = cfi.scan_ids(re.getvalue(), trust_pem=root_pem)
    check("C4 Pillow 重存 → C2PA 凭证丢失（无任何 c2pa 标记）", not any(t.startswith("c2pa") for t in types(r["flags"])), types(r["flags"]))
    # C5 签名后写入 AIGC 标签：往 JPEG 插一个 APP1 XMP 段 → 哈希失效 + 标签存在 + 详情说明
    lab = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "后补标签方", "ProduceID": "LATE-1"}}).replace('"', "&quot;")
    xmp = ('<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           f'<rdf:Description rdf:about="" xmlns:TC260="http://www.tc260.org.cn/ns/AIGC/1.0/" TC260:AIGC="{lab}"/>'
           '</rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode("utf-8")
    seg = b"\xff\xe1" + struct.pack(">H", len(xmp) + 31) + b"http://ns.adobe.com/xap/1.0/\0" + xmp
    late = fixtures["ai.jpg"][:2] + seg + fixtures["ai.jpg"][2:]
    r = cfi.scan_ids(late, trust_pem=root_pem)
    f = one(r["flags"], "c2pa_tampered")
    check("C5 签名后写入国标标签 → c2pa_tampered + aigc_label，详情注明原因",
          f is not None and "assertion.dataHash.mismatch" in f["failures"] and "国标 AIGC 标签" in f["detail"]
          and one(r["flags"], "aigc_label") is not None,
          f"flags={types(r['flags'])} detail={f and f['detail'][:120]}")
    # C6 库缺失兜底
    orig = cfi._import_c2pa
    cfi._import_c2pa = lambda: None
    cfi._C2PA_ERR = "模拟缺失"
    try:
        r = cfi.scan_ids(fixtures["ai.jpg"])
    finally:
        cfi._import_c2pa = orig
        cfi._C2PA_ERR = None
    f = one(r["flags"], "c2pa_manifest")
    check("C6 c2pa 库缺失 → 字节嗅探 c2pa_manifest（conf 0.5，注明未验签）",
          f is not None and f["confidence"] == 0.5 and "未验签" in f["detail"], types(r["flags"]) and f and f["detail"])
    # C7 引擎：forensic_analyze 带信任锚 → c2pa_valid + ai_verdict confirmed；相机图不算
    fcfg = dict(FCFG, c2pa_trust_pem=str(_write_pem("trust_root.pem", root_pem)))
    for name, want in (("ai.jpg", "c2pa_valid"), ("cam.png", "c2pa_camera")):
        p = OUT / f"c2pa_{name}"
        rec = dict(id=0, name=name, path=str(p), path_display_original=str(p), origin=None)
        res = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", fcfg)
        check(f"C7 引擎 {name} → {want}，verdict={'confirmed' if want == 'c2pa_valid' else 'none'}",
              one(res["flags"], want) is not None and res["ai_verdict"]["level"] == ("confirmed" if want == "c2pa_valid" else "none")
              and (want == "c2pa_camera" or res["suspicious"]),
              f"flags={types(res['flags'])} verdict={res['ai_verdict']['level']}")
    # C8 篡改图经引擎
    raw = bytearray(fixtures["ai.jpg"])
    raw[raw.rfind(b"\xff\xda") + 40] ^= 0x5A
    (OUT / "c2pa_tampered.jpg").write_bytes(bytes(raw))
    rec = dict(id=0, name="t.jpg", path=str(OUT / "c2pa_tampered.jpg"), origin=None)
    res = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", fcfg)
    check("C8 引擎篡改图 → c2pa_tampered + suspicious + basis 含 c2pa_tampered",
          one(res["flags"], "c2pa_tampered") is not None and res["suspicious"] and "c2pa_tampered" in res["ai_verdict"]["basis"],
          f"flags={types(res['flags'])} verdict={res['ai_verdict']}")


def _write_pem(name: str, text: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------- D. SDXL 水印

def test_watermark() -> None:
    big = cfw.encode_sdxl(tex(1600, 1600, seed=7))
    hit = cfw.detect_watermarks(big)
    check("D1 自研编码 → plain 命中（ber 0）", hit is not None and hit["ber"] == 0 and hit["mode"] == "plain",
          str(hit and (hit["ber"], hit["mode"])))
    ok, buf = cv2.imencode(".jpg", big, [cv2.IMWRITE_JPEG_QUALITY, 75, cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
    jpg = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    hit = cfw.detect_watermarks(jpg)
    check("D2 JPEG q75 4:4:4 → 仍命中", hit is not None and hit["ber"] <= cfw._THR_PLAIN, str(hit and hit["ber"]))
    ok, buf = cv2.imencode(".jpg", big, [cv2.IMWRITE_JPEG_QUALITY, 90, cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_420])
    hit = cfw.detect_watermarks(cv2.imdecode(buf, cv2.IMREAD_COLOR), deep=True)
    check("D2 JPEG 4:2:0 → 不命中（色度抽样破坏水印=能力边界）", hit is None, str(hit and hit["ber"]))
    cases = {"8 倍数偏移裁剪": big[64:1264, 64:1264], "偶数偏移裁剪": big[66:1066, 100:1100],
             "中心裁 512": big[256:768, 256:768]}
    for name, c in cases.items():
        plain = cfw.decode_plain(c, cfw.SDXL_BITS)["ber"]
        hit = cfw.detect_watermarks(c, deep=True)
        check(f"D3 {name} → plain 丢（{plain}）而 deep 救回（ber 0）", hit is not None and hit["ber"] == 0 and hit["mode"] == "deep" and plain > cfw._THR_PLAIN,
              str(hit and (hit["ber"], hit["mode"])))
    odd = big[67:1067, 101:1101]
    hit = cfw.detect_watermarks(odd, deep=True)
    check("D3 奇数像素偏移（起点 (101,67)）→ 奇偶配对后 deep 救回（ber 0）", hit is not None and hit["ber"] == 0 and "mod 8" in hit["detail"],
          str(hit and (hit["ber"], hit["detail"])))
    odd2 = big[3:903, 5:905]                               # (5,3)：另一种奇偶组合
    hit = cfw.detect_watermarks(odd2, deep=True)
    check("D3 奇数像素偏移（起点 (5,3)）→ deep 救回", hit is not None and hit["ber"] == 0, str(hit and hit["ber"]))
    half = cv2.resize(big, (800, 800), interpolation=cv2.INTER_AREA)
    check("D3 0.5× 缩放 → 救不回（能力边界：LL 低通打乱块结构）", cfw.detect_watermarks(half, deep=True) is None)
    up = cv2.resize(big, (3200, 3200), interpolation=cv2.INTER_NEAREST)
    hit = cfw.detect_watermarks(up, deep=True)
    check("D4 2× 放大（NEAREST）→ deep 救回", hit is not None and hit["ber"] == 0, str(hit and hit["ber"]))
    negs = [tex(300 + 40 * i, 500 + 60 * i, seed=100 + i) for i in range(12)]
    subset = sorted((HERE / "_bench" / "subset").glob("*.png"))[:12]
    for p in subset:
        im = cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_COLOR)
        if im is not None and im.shape[0] * im.shape[1] <= 4_000_000:
            negs.append(im)
    worst_plain, worst_deep = 99, 99
    for im in negs:
        worst_plain = min(worst_plain, cfw.decode_plain(im, cfw.SDXL_BITS)["ber"])
        h = cfw.detect_watermarks(im, deep=True)
        worst_deep = min(worst_deep, 99 if h is None else h["ber"])
    check(f"D5 负样本 {len(negs)} 张零误报（plain 最小误码 {worst_plain}，deep 无命中）", worst_plain > cfw._THR_PLAIN and worst_deep > cfw._THR_DEEP)
    check("D6 <256px 跳过", cfw.detect_watermarks(tex(200, 200)) is None and cfw.detect_watermarks(big[:200, :200]) is None)
    # D7 引擎接入
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / "sdxl_marked.png"
    cv2.imencode(".png", big)[1].tofile(str(p))
    rec = dict(id=0, name="sdxl_marked.png", path=str(p), path_display_original=str(p), origin=None)
    res = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", FCFG)
    wm = one(res["flags"], "sdxl_watermark")
    check("D7 引擎 → sdxl_watermark + verdict declared + ids 含 sdxl_watermark",
          wm is not None and res["ai_verdict"]["level"] == "declared" and any(i["kind"] == "sdxl_watermark" for i in res["ai_verdict"]["ids"])
          and "sdxl_watermark" in res["ai_verdict"]["basis"],
          f"flags={types(res['flags'])} verdict={res['ai_verdict']}")
    # D8 裁剪后经引擎（deep 搜索在引擎里默认开）
    c = big[66:1066, 100:1100]
    p2 = OUT / "sdxl_cropped.png"
    cv2.imencode(".png", c)[1].tofile(str(p2))
    rec = dict(id=0, name="sdxl_cropped.png", path=str(p2), path_display_original=str(p2), origin=None)
    res = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", FCFG)
    check("D8 引擎：偶数偏移裁剪图 → deep 救回 sdxl_watermark", one(res["flags"], "sdxl_watermark") is not None, types(res["flags"]))
    res = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", dict(FCFG, watermark=False))
    check("D8 [forensic] watermark=false → 不检测", one(res["flags"], "sdxl_watermark") is None, types(res["flags"]))


# ---------------------------------------------------------------- E. 像素模型后端

def test_pixel_model() -> None:
    empty = OUT / "models_empty"
    empty.mkdir(parents=True, exist_ok=True)
    check("E1 无模型目录 → run_pixel_model None", cfa.run_pixel_model(tex(), empty) is None and cfa.model_error(empty) is None)
    check("E1 无模型目录 → 引擎 forensic_analyze ai_model=None",
          ce.forensic_analyze(dict(id=0, name="x", path=str(_write_png("plain.png", tex()))), OUT / "eng", empty, FCFG)["ai_model"] is None)
    mdir = OUT / "models"
    (mdir / "tiny").mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "tiny-red-detector", "model": "tiny.onnx", "input": {"size": [32, 32], "mean": [0.5, 0.5, 0.5],
                                                                      "std": [0.5, 0.5, 0.5], "bgr": False, "range": "0-1"},
        "output": {"logits": True, "pos_index": 0}, "threshold": 0.5,
        "window": {"enabled": True, "stride": 0.5, "max": 4}, "scales": [1.0],
    }
    try:
        import torch  # noqa: F401
    except Exception as e:  # noqa: BLE001
        skip("E3/E4 极小 ONNX", f"torch 不可用：{e}")
        return

    class _M(torch.nn.Module):
        def forward(self, x):  # noqa: D401
            r = x[:, 0].mean(dim=(1, 2))
            return (r * 4.0).reshape(-1, 1)
    try:
        with __import__("warnings").catch_warnings():
            __import__("warnings").simplefilter("ignore")
            torch.onnx.export(_M().eval(), torch.zeros(1, 3, 32, 32), str(mdir / "tiny" / "tiny.onnx"),
                             input_names=["input"], output_names=["logits"], opset_version=17, dynamo=False)
    except Exception as e:  # noqa: BLE001
        skip("E3/E4 极小 ONNX", f"导出失败：{e}")
        return
    (mdir / "tiny" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if cfa._ort() is None:
        skip("E3/E4 onnxruntime 推理", f"onnxruntime 不可用：{cfa._ORC_ERR}")
        return
    red = np.zeros((64, 64, 3), np.uint8)
    red[:, :, 2] = 255                                   # BGR：纯红
    blue = np.zeros((64, 64, 3), np.uint8)
    blue[:, :, 0] = 255                                  # 纯蓝
    gray100 = np.full((64, 64, 3), 100, np.uint8)
    f = cfa.run_pixel_model(red, mdir, "tiny-red-detector")
    check("E3 纯红图 → ai_model 概率≈0.98（RGB 顺序正确）", f is not None and f["prob"] > 0.95 and f["type"] == "ai_model", str(f and f["prob"]))
    check("E3 纯蓝图 → 低于门槛 None", cfa.run_pixel_model(blue, mdir, "tiny-red-detector") is None)
    check("E4 pixel_thr 覆盖：灰 100（p≈0.30）在门槛 0.2 下报出", (g := cfa.run_pixel_model(gray100, mdir, "tiny-red-detector", thr=0.2)) is not None and g["prob"] < 0.5, str(g and g["prob"]))
    half = np.zeros((200, 200, 3), np.uint8)
    half[:, :100, 2] = 255
    half[:, 100:, 0] = 255
    m = cfa.get_model(mdir, "tiny-red-detector")
    r = m.predict(half)
    check("E5 滑窗聚合：半红半蓝 → 窗数 >1，最高窗 >0.9，均值≈0.5", r["windows"] > 1 and r["max_prob"] > 0.9 and 0.3 < r["prob"] < 0.7, str(r))
    # E6 引擎：fcfg pixel_thr=0.2 → 灰图出 ai_model，verdict likely/suspect 按高分门槛
    p = _write_png("gray100.png", gray100)
    fcfg = dict(FCFG, pixel_model="tiny-red-detector", pixel_thr=0.2, pixel_thr_high=0.9)
    res = ce.forensic_analyze(dict(id=0, name="gray100.png", path=str(p), path_display_original=str(p), origin=None), OUT / "eng", mdir, fcfg)
    check("E6 引擎 ai_model → verdict suspect（p<0.9）+ basis ai_model",
          one(res["flags"], "ai_model") is not None and res["ai_verdict"]["level"] == "suspect" and "ai_model" in res["ai_verdict"]["basis"],
          f"flags={types(res['flags'])} verdict={res['ai_verdict']}")
    p = _write_png("red.png", red)
    res = ce.forensic_analyze(dict(id=0, name="red.png", path=str(p), path_display_original=str(p), origin=None), OUT / "eng", mdir, fcfg)
    check("E6 引擎 ai_model 高分 → verdict likely", res["ai_verdict"]["level"] == "likely", str(res["ai_verdict"]))


def _write_png(name: str, img: np.ndarray) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    cv2.imencode(".png", img)[1].tofile(str(p))
    return p


# ---------------------------------------------------------------- F. 生成器名 / 编辑软件 / 误报

def test_producers() -> None:
    from PIL import Image
    img = Image.fromarray(tex(seed=3))

    def jpeg_xmp(creator: str, desc_attr: str = "") -> bytes:
        x = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
             f'<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
             f'xmp:CreatorTool="{creator}" {desc_attr}/></rdf:RDF></x:xmpmeta>').encode("utf-8")
        return _jpeg_with_xmp(x)
    r = cfi.scan_ids(jpeg_xmp("Midjourney v7"))
    f = one(r["flags"], "ai_generated_tag")
    check("F1 CreatorTool=Midjourney → ai_generated_tag（declared）", f is not None and f["generator"] == "Midjourney" and r["level"] == "declared", types(r["flags"]))
    r = cfi.scan_ids(jpeg_xmp("ImageJ 1.54f", 'dc:description="diffusion tensor imaging, b=1000 s/mm2, 32 directions"'))
    check("F2 说明文字含 diffusion MRI → 不得报 ai_generated_tag（误报防护）", one(r["flags"], "ai_generated_tag") is None and r["level"] == "none", types(r["flags"]))
    r = cfi.scan_ids(jpeg_xmp("Adobe Photoshop 26.0 (Windows)"))
    check("F3 Photoshop → ps_edit_tag，无 ai_generated_tag", one(r["flags"], "ps_edit_tag") is not None and one(r["flags"], "ai_generated_tag") is None, types(r["flags"]))
    ex = Image.Exif()
    ex[0x0131] = "HuggingFace diffusers 0.30"
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=ex)
    r = cfi.scan_ids(buf.getvalue())
    check("F4 EXIF Software=diffusers → ai_generated_tag（where=EXIF Software）", one(r["flags"], "ai_generated_tag") is not None and one(r["flags"], "ai_generated_tag")["where"] == "EXIF Software", types(r["flags"]))
    x = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
         b'<rdf:Description rdf:about="" xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-26/" '
         b'Iptc4xmpExt:DigitalSourceType="http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"/></rdf:RDF></x:xmpmeta>')
    r = cfi.scan_ids(_jpeg_with_xmp(x))
    check("F5 DigitalSourceType=digitalCapture（非 AI）→ 不报 ai_generated_tag", one(r["flags"], "ai_generated_tag") is None, types(r["flags"]))


def test_gen_params() -> None:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo
    img = Image.fromarray(tex(seed=4))
    pi = PngInfo()
    pi.add_text("parameters", "a cute cat, masterpiece\nNegative prompt: blurry, lowres\nSteps: 30, Sampler: DPM++ 2M Karras, "
                              "CFG scale: 7, Seed: 123456, Size: 1024x1024, Model hash: abcd, Model: sd_xl_base_1.0")
    buf = io.BytesIO()
    img.save(buf, "PNG", pnginfo=pi)
    r = cfi.scan_ids(buf.getvalue())
    f = one(r["flags"], "gen_params")
    check("G1 A1111 parameters（tEXt）→ gen_params，解析 steps/sampler/seed/model",
          f is not None and f["generator"] == "AUTOMATIC1111 Stable Diffusion WebUI" and f["params"]["steps"] == "30"
          and f["params"]["seed"] == "123456" and f["params"]["model"] == "sd_xl_base_1.0" and r["level"] == "declared",
          str(f and f["params"]))
    pi = PngInfo()
    pi.add_itxt("prompt", json.dumps({"3": {"class_type": "KSampler", "inputs": {"seed": 99, "steps": 20, "cfg": 5.5, "sampler_name": "euler"}},
                                      "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "flux1-dev.safetensors"}},
                                      "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a dog"}}}), zip=True)
    pi.add_itxt("workflow", "{}")
    buf = io.BytesIO()
    img.save(buf, "PNG", pnginfo=pi)
    r = cfi.scan_ids(buf.getvalue())
    f = one(r["flags"], "gen_params")
    check("G2 ComfyUI prompt（iTXt 压缩）→ gen_params，解析 seed/steps/model",
          f is not None and f["generator"] == "ComfyUI" and f["params"].get("seed") == 99 and f["params"].get("model") == "flux1-dev.safetensors",
          str(f and f["params"]))
    pi = PngInfo()
    pi.add_itxt("invokeai_metadata", json.dumps({"positive_prompt": "a dog", "steps": 28, "model": "sdxl"}))
    buf = io.BytesIO()
    img.save(buf, "PNG", pnginfo=pi)
    r = cfi.scan_ids(buf.getvalue())
    check("G3 InvokeAI invokeai_metadata → gen_params", one(r["flags"], "gen_params") is not None and one(r["flags"], "gen_params")["generator"] == "InvokeAI", types(r["flags"]))


# ---------------------------------------------------------------- G. 文档内嵌

def test_documents() -> None:
    from PIL import Image
    lab = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "文档内嵌测试", "ProduceID": "DOC-1"}}).replace('"', "&quot;")
    xmp = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           f'<rdf:Description rdf:about="" xmlns:TC260="http://www.tc260.org.cn/ns/AIGC/1.0/" TC260:AIGC="{lab}"/>'
           f'</rdf:RDF></x:xmpmeta>').encode("utf-8")
    jpg = _jpeg_with_xmp(xmp)
    # docx：zip 成员
    docx = OUT / "embed.docx"
    OUT.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/media/image1.jpeg", jpg)
        z.writestr("[Content_Types].xml", "<Types/>")
    recs = ce.extract_images(docx, OUT / "doc_out")
    raw = ce.read_raw(recs[0]) if recs else None
    check("G1 docx zip 成员 → raw_ref 回读原始字节（逐字节相等）", raw == jpg and recs[0]["raw_ref"]["kind"] == "zip")
    res = ce.forensic_analyze(recs[0], OUT / "doc_out", HERE / "models", FCFG) if recs else None
    check("G1 docx 内嵌图 → forensic_analyze 检出 aigc_label",
          res is not None and one(res["flags"], "aigc_label") is not None and res["ai_verdict"]["level"] == "declared",
          types(res["flags"]) if res else "no records")
    # PDF：PyMuPDF insert_image(stream=jpeg) 保持 DCTDecode 原始流
    try:
        import fitz  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        skip("G2 PDF 内嵌", f"PyMuPDF 不可用：{e}")
    else:
        pdf = OUT / "embed.pdf"
        with fitz.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_image(fitz.Rect(20, 20, 380, 280), stream=jpg)
            doc.save(str(pdf))
        recs = ce.extract_images(pdf, OUT / "pdf_out")
        raw = ce.read_raw(recs[0]) if recs else None
        check("G2 PDF DCTDecode 流 → raw_ref 回读（含 XMP）", raw is not None and raw[:2] == b"\xff\xd8" and b"TC260" in raw and recs[0]["raw_ref"]["kind"] == "pdf")
        res = ce.forensic_analyze(recs[0], OUT / "pdf_out", HERE / "models", FCFG)
        check("G2 PDF 内嵌图 → aigc_label", one(res["flags"], "aigc_label") is not None, types(res["flags"]))
    # 旧版 Office：字节区间
    legacy = OUT / "embed.doc"
    legacy.write_bytes(b"\xd0\xcf\x11\xe0" + b"\0" * 4096 + jpg + b"\0" * 64)
    recs = ce.extract_images(legacy, OUT / "legacy_out")
    raw = ce.read_raw(recs[0]) if recs else None
    check("G3 旧版 Office 字节区间 → raw_ref 回读原始字节", raw == jpg and recs and recs[0]["raw_ref"]["kind"] == "span")
    # 源文件移走 → read_raw None，不崩
    recs2 = dict(recs[0]) if recs else None
    if recs2:
        recs2["raw_ref"] = {"kind": "zip", "src": str(OUT / "missing.docx"), "member": "x"}
        check("G4 源文件缺失 → read_raw None", ce.read_raw(recs2) is None)


# ---------------------------------------------------------------- H. 确定性

def test_determinism() -> None:
    from PIL import Image
    img = Image.fromarray(tex(seed=5))
    lab = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "X", "ProduceID": "D1"}}).replace('"', "&quot;")
    xmp = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           f'<rdf:Description rdf:about="" xmlns:TC260="http://www.tc260.org.cn/ns/AIGC/1.0/" TC260:AIGC="{lab}"/>'
           f'</rdf:RDF></x:xmpmeta>').encode("utf-8")
    data = _jpeg_with_xmp(xmp)
    a, b = cfi.scan_ids(data), cfi.scan_ids(data)
    check("H1 scan_ids 两次结果一致", json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False))
    marked = cfw.encode_sdxl(tex(1024, 1024, seed=9))
    h1, h2 = cfw.detect_watermarks(marked, deep=True), cfw.detect_watermarks(marked, deep=True)
    check("H2 detect_watermarks 两次结果一致", h1 == h2 and h1 is not None)
    c = marked[66:900, 100:934]
    d1, d2 = cfw.detect_watermarks(c, deep=True), cfw.detect_watermarks(c, deep=True)
    check("H2 deep 搜索两次结果一致（含 N/c/scale）", d1 == d2 and d1 is not None)
    p = _write_png("det.png", tex(400, 500, seed=11))
    rec = dict(id=0, name="det.png", path=str(p), path_display_original=str(p), origin=None)
    r1 = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", FCFG)
    r2 = ce.forensic_analyze(rec, OUT / "eng", HERE / "models", FCFG)
    check("H3 forensic_analyze 两次结果一致", json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True))
    _ = img


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    test_containers()
    test_aigc_labels()
    test_c2pa()
    test_watermark()
    test_pixel_model()
    test_producers()
    test_gen_params()
    test_documents()
    test_determinism()
    n = len(RESULTS)
    ok = sum(1 for _, o, _ in RESULTS if o)
    print(f"\n==== FORENSIC TEST {ok}/{n} PASS ====", flush=True)
    if ok != n:
        print("FAILED:", [r for r in RESULTS if not r[1]], flush=True)
    sys.exit(0 if ok == n else 1)


if __name__ == "__main__":
    main()
