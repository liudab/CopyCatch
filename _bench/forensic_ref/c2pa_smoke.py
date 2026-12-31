#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""c2pa-python 0.39.2 冒烟（2026-12-28 实测通过）：
自建三级测试链（Root←Intermediate←Signer；EKU emailProtection 关键扩展、
KeyUsage、SKI/AKI；签名链只带 leaf+intermediate）→ Builder 签 JPEG/PNG →
Reader 验签。验证：信任锚、离线设置、篡改检测、重存丢凭证、线程安全、耗时。
用法：python c2pa_smoke.py [输出目录]"""
import datetime
import io
import json
import sys
import threading
from contextlib import nullcontext
import time
from pathlib import Path

import cv2
import numpy as np
import c2pa
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.stdout.reconfigure(encoding="utf-8")
TMP = Path(sys.argv[1] if len(sys.argv) > 1 else "_bench/forensic_ref/c2pa_smoke")
TMP.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- 1. 测试证书链
now = datetime.datetime.now(datetime.timezone.utc)


def _name(cn, org):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                      x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "FOR TESTING ONLY"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, org)])


def _cert(subject, issuer_name, issuer_pub, pub, sign_key, ca):
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer_name)
         .public_key(pub).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=3650))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=not ca,
                                      key_encipherment=False, data_encipherment=False, key_agreement=False,
                                      key_cert_sign=ca, crl_sign=ca, encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False))
    if issuer_pub is not None:
        b = b.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_pub), critical=False)
    if not ca:
        b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=True)
    return b.sign(sign_key, hashes.SHA256())


root_key = ec.generate_private_key(ec.SECP256R1())
root = _cert(_name("Root CA", "CopyCatch Test Root CA"), _name("Root CA", "CopyCatch Test Root CA"), None,
             root_key.public_key(), root_key, True)
int_key = ec.generate_private_key(ec.SECP256R1())
inter = _cert(_name("Intermediate CA", "CopyCatch Test Intermediate Root CA"), root.subject,
              root_key.public_key(), int_key.public_key(), root_key, True)
leaf_key = ec.generate_private_key(ec.SECP256R1())
leaf = _cert(_name("C2PA Signer", "CopyCatch Test Signing Cert"), inter.subject, int_key.public_key(),
             leaf_key.public_key(), int_key, False)


def pem(c):
    return c.public_bytes(serialization.Encoding.PEM).decode()


key_pem = leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()

# ---------------------------------------------------------------- 2. 源图
rng = np.random.default_rng(0)
img = cv2.GaussianBlur(rng.integers(0, 256, (400, 500, 3)).astype(np.uint8), (0, 0), 1.0)
src_jpg, src_png = TMP / "src.jpg", TMP / "src.png"
cv2.imencode(".jpg", img)[1].tofile(str(src_jpg))
cv2.imencode(".png", img)[1].tofile(str(src_png))

AI = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
CAM = "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"


def manifest(dst):
    return {"claim_generator_info": [{"name": "CopyCatch Smoke", "version": "1.0"}],
            "title": "CopyCatch smoke fixture",
            "assertions": [{"label": "c2pa.actions",
                            "data": {"actions": [{"action": "c2pa.created", "digitalSourceType": dst}]}}]}


OFFLINE = {"verify": {"remote_manifest_fetch": False, "ocsp_fetch": False}}


def rctx(trust=None):
    return c2pa.Context.from_dict({**OFFLINE, **({"trust": trust} if trust else {})})


def rd(**kw):
    """try_create 在无凭证时返回 None → 用 nullcontext 让 with 语句照常工作。"""
    r = c2pa.Reader.try_create(**kw)
    return r if r is not None else nullcontext(None)


TRUST = {"user_anchors": pem(root)}
signer = c2pa.Signer.from_info(c2pa.C2paSignerInfo("es256", (pem(leaf) + pem(inter)).encode(), key_pem.encode(), None))

for name, src, mime, dst in (("ai_jpg", src_jpg, "image/jpeg", AI), ("cam_png", src_png, "image/png", CAM),
                             ("ai_png", src_png, "image/png", AI)):
    out = TMP / f"{name}{src.suffix}"
    with c2pa.Builder.from_json(json.dumps(manifest(dst))) as b, open(src, "rb") as s, open(out, "wb") as d:
        b.sign(signer, mime, s, d)
    print(f"\n== {name}: signed {out.stat().st_size} bytes")
    for label, trust in (("trusted", TRUST), ("default", None)):
        t0 = time.perf_counter()
        ctx = rctx(trust)
        with rd(format_or_path=str(out), context=ctx) as r:
            assert r is not None
            d = json.loads(r.json())
            am = d.get("manifests", {}).get(d.get("active_manifest")) or {}
            vr = (d.get("validation_results") or {}).get("activeManifest") or {}
            print(f"  [{label}] {time.perf_counter() - t0:.3f}s state={d.get('validation_state')!r} "
                  f"generator_info={am.get('claim_generator_info')!r} status={d.get('validation_status')}")
            print("     failure:", [(s.get("code"), (s.get("url") or "")[-50:]) for s in vr.get("failure", [])])
            print("     info:", [s.get("code") for s in vr.get("informational", [])])
            print("     success:", [s.get("code") for s in vr.get("success", [])])
        ctx.close()
    if name == "ai_jpg":
        am = d.get("manifests", {}).get(d.get("active_manifest")) or {}
        print("   top keys:", sorted(d.keys()))
        print("   active_manifest keys:", sorted(am.keys()))
        for k in ("claim_generator", "claim_generator_info", "instance_id", "signature_info", "label", "title", "claim_version"):
            print(f"   {k}: {json.dumps(am.get(k), ensure_ascii=False)[:300]}")
        print("   assertions:", [(a.get("label"), a.get("kind"), list((a.get("data") or {}).keys())) for a in am.get("assertions", [])])

# ---------------------------------------------------------------- 3. 篡改 vs 重存
from PIL import Image  # noqa: E402

re = TMP / "ai_jpg_resaved.jpg"
Image.open(TMP / "ai_jpg.jpg").save(re, quality=90)
with rd(format_or_path=str(re), context=rctx()) as r:
    print("\nPillow 重存 → reader:", "None（凭证丢失）" if r is None else "仍有凭证")

raw = (TMP / "ai_jpg.jpg").read_bytes()
pos = raw.find(b"\xff\xda")
tampered = bytearray(raw)
tampered[pos + 40] ^= 0x5A
tp = TMP / "ai_jpg_tampered.jpg"
tp.write_bytes(bytes(tampered))
print("篡改图可解码:", cv2.imdecode(np.frombuffer(bytes(tampered), np.uint8), cv2.IMREAD_COLOR) is not None)
for label, trust in (("trusted", TRUST), ("default", None)):
    ctx = rctx(trust)
    with rd(format_or_path=str(tp), context=ctx) as r:
        if r is None:
            print(f"篡改[{label}] → 无凭证")
        else:
            d = json.loads(r.json())
            vr = (d.get("validation_results") or {}).get("activeManifest") or {}
            print(f"篡改[{label}] state={d.get('validation_state')!r} status={d.get('validation_status')} "
                  f"failure={[s.get('code') for s in vr.get('failure', [])]} success={[s.get('code') for s in vr.get('success', [])]}")
    ctx.close()

# ---------------------------------------------------------------- 4. 无凭证 / 耗时 / 线程
t0 = time.perf_counter()
with rd(format_or_path=str(src_jpg), context=rctx()) as r:
    print(f"\n普通 JPEG → reader: {r}  ({time.perf_counter() - t0:.3f}s)")
big = cv2.GaussianBlur(rng.integers(0, 256, (6000, 5000, 3)).astype(np.uint8), (0, 0), 1.0)
bigp = TMP / "big.jpg"
cv2.imencode(".jpg", big, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tofile(str(bigp))
with c2pa.Builder.from_json(json.dumps(manifest(AI))) as b, open(bigp, "rb") as s, open(TMP / "big_signed.jpg", "wb") as d:
    t0 = time.perf_counter()
    b.sign(signer, "image/jpeg", s, d)
    print(f"30MP 签名 {time.perf_counter() - t0:.2f}s")
for f in (bigp, TMP / "big_signed.jpg"):
    ctx = rctx(TRUST)
    t0 = time.perf_counter()
    with rd(format_or_path=str(f), context=ctx) as r:
        d = json.loads(r.json()) if r else {}
    am = d.get("manifests", {}).get(d.get("active_manifest")) or {}
    print(f"30MP 读取 {f.name}: {time.perf_counter() - t0:.2f}s manifest={'yes' if d else 'no'} state={d.get('validation_state')!r} "
          f"failure={[s.get('code') for s in ((d.get('validation_results') or {}).get('activeManifest') or {}).get('failure', [])]}")
    ctx.close()

errs = []


def worker():
    try:
        ctx = rctx(TRUST)
        for _ in range(5):
            with rd(format_or_path=str(TMP / "ai_jpg.jpg"), context=ctx) as r:
                assert r is not None and "CopyCatch" in r.json()
        ctx.close()
    except Exception as e:  # noqa: BLE001
        errs.append(repr(e))


ths = [threading.Thread(target=worker) for _ in range(8)]
t0 = time.perf_counter()
[t.start() for t in ths]
[t.join() for t in ths]
print(f"8 线程×5 次读取（各自 Context）: {'OK' if not errs else errs} {time.perf_counter() - t0:.3f}s")

shared = rctx(TRUST)
errs.clear()


def worker_shared():
    try:
        for _ in range(5):
            with rd(format_or_path=str(TMP / "ai_jpg.jpg"), context=shared) as r:
                assert r is not None and "CopyCatch" in r.json()
    except Exception as e:  # noqa: BLE001
        errs.append(repr(e))


ths = [threading.Thread(target=worker_shared) for _ in range(8)]
t0 = time.perf_counter()
[t.start() for t in ths]
[t.join() for t in ths]
print(f"8 线程×5 次读取（共享 Context）: {'OK' if not errs else errs} {time.perf_counter() - t0:.3f}s")
shared.close()

# ---------------------------------------------------------------- 5. 字节流读取（文档内嵌图用）
buf = io.BytesIO((TMP / "ai_jpg.jpg").read_bytes())
ctx = rctx(TRUST)
with rd(format_or_path="image/jpeg", stream=buf, context=ctx) as r:
    print("\n流式读取:", "OK" if r is not None and "CopyCatch" in r.json() else "FAIL")
ctx.close()
print("sdk", c2pa.sdk_version())
