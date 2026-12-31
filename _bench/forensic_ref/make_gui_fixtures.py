"""重建 GUI 截图验证用的 9 张取证样图 + 专用信任锚 gui_trust_root.pem。

信任锚刻意不放 selftest_out/forensictest/trust_root.pem：那个文件每跑一次 cc_forensictest
就换一套测试 CA，样图会对不上（12-28 踩过：截图里 C2PA 样图全变"未受信"，查了半天是 CA
被换而不是打包问题）。本脚本每次整体重建样图与信任锚，两者始终配套。

用法：python _bench/forensic_ref/make_gui_fixtures.py
然后：python copycatch_engine.py --input _bench/forensic_ref/gui_fixtures --outdir _bench/forensic_ref/gui_out
             --modes forensic --device cpu --config _bench/forensic_ref/gui_fixtures.toml
      cd app && npx electron ../_bench/forensic_ref/gui_shot.js
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

import cc_forensic_wm as cfw  # noqa: E402
import cc_forensictest as ft  # noqa: E402  复用测试链 / 签名 / 来源类型常量

OUT = HERE / "gui_fixtures"
TRUST = HERE / "gui_trust_root.pem"
AIGC_NS = "http://www.tc260.org.cn/ns/AIGC/1.0/"


def tex(h: int, w: int, seed: int) -> np.ndarray:
    """色度有纹理的图：水印解码在平滑图上不稳，所以沿用测试套件的噪声纹理。"""
    return ft.tex(h, w, seed)


def jpeg(img: np.ndarray, q: int = 92, **kw) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, "JPEG", quality=q, **kw)
    return buf.getvalue()


def png_bytes(img: np.ndarray, **kw) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, "PNG", **kw)
    return buf.getvalue()


def aigc_xmp(label: str, producer: str, pid: str, propagator: str = "", prop_id: str = "") -> bytes:
    obj = {"AIGC": {"Label": label, "ContentProducer": producer, "ProduceID": pid, "ReservedCode1": "",
                    "ContentPropagator": propagator, "PropagateID": prop_id, "ReservedCode2": ""}}
    js = json.dumps(obj, ensure_ascii=False).replace('"', "&quot;")
    return (f'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/">'
            f'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            f'<rdf:Description rdf:about="" xmlns:TC260="{AIGC_NS}" TC260:AIGC="{js}"/>'
            f'</rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode("utf-8")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.iterdir():
        old.unlink()
    root_pem, chain_pem, key_pem = ft._test_chain()
    TRUST.write_text(root_pem, encoding="utf-8")

    # 01 C2PA 可信签名 + AI 来源；02 真实拍摄；03 签名后改了像素
    ai_jpg = jpeg(tex(900, 1200, seed=1))
    signed = ft._c2pa_sign(ai_jpg, "image/jpeg", ft.AI, chain_pem, key_pem)
    (OUT / "01_gpt_image_like_c2pa.jpg").write_bytes(signed)
    cam_png = png_bytes(tex(900, 1200, seed=2))
    (OUT / "02_camera_c2pa.png").write_bytes(ft._c2pa_sign(cam_png, "image/png", ft.CAM, chain_pem, key_pem))
    raw = bytearray(signed)
    raw[raw.rfind(b"\xff\xda") + 40] ^= 0x5A
    (OUT / "03_c2pa_edited_after_sign.jpg").write_bytes(bytes(raw))

    # 04 SDXL 隐形水印原图；05 任意偏移裁剪（走网格搜索恢复）
    marked = cfw.encode_sdxl(tex(1200, 1200, seed=7))
    (OUT / "04_sdxl_marked.png").write_bytes(png_bytes(marked[:, :, ::-1]))
    (OUT / "05_sdxl_cropped.png").write_bytes(png_bytes(marked[101:1001, 67:967, ::-1]))

    # 06 国标 AIGC 隐式标签 Label=1；08 Label=2（平台自标"可能为"）
    xmp1 = aigc_xmp("1", "示例生图平台（测试样例）", "JIMENG-TEST-20251228-0001")
    (OUT / "06_jimeng_aigc_label.jpg").write_bytes(jpeg(tex(600, 800, seed=3), xmp=xmp1))
    xmp2 = aigc_xmp("2", "某内容平台（测试样例）", "P-2025-1208-0007", "某传播平台（测试样例）", "X-88")
    (OUT / "08_label2_userdeclared.jpg").write_bytes(jpeg(tex(900, 1200, seed=5), xmp=xmp2))

    # 07 本地出图工具写进 PNG 的参数块
    info = PngInfo()
    info.add_text("parameters", "a cute cat sitting on a windowsill, masterpiece, 8k\n"
                                "Negative prompt: blurry, lowres\n"
                                "Steps: 30, Sampler: DPM++ 2M Karras, CFG scale: 7, Seed: 123456, "
                                "Size: 1024x1024, Model: sd_xl_base_1.0")
    (OUT / "07_a1111_params.png").write_bytes(png_bytes(tex(900, 1200, seed=4), pnginfo=info))

    # 09 什么元数据都没有的 JPEG（→ metadata_stripped）
    (OUT / "09_plain_real_photo.jpg").write_bytes(jpeg(tex(900, 1200, seed=6), q=90))

    # 自检：信任锚生效、水印两张都命中
    import cc_forensic_ids as cfi
    r = cfi.scan_ids((OUT / "01_gpt_image_like_c2pa.jpg").read_bytes(), trust_pem=root_pem)
    ok1 = any(f["type"] == "c2pa_valid" for f in r["flags"]) and r["level"] == "confirmed"
    r2 = cfi.scan_ids((OUT / "02_camera_c2pa.png").read_bytes(), trust_pem=root_pem)
    ok2 = any(f["type"] == "c2pa_camera" for f in r2["flags"])
    for n in ("04_sdxl_marked.png", "05_sdxl_cropped.png"):
        hit = cfw.detect_watermarks(cv2.imread(str(OUT / n)), deep=True)
        print(f"{'OK ' if hit else 'BAD'} {n}: {hit and (hit['ber'], hit['mode'])}")
    print(f"{'OK ' if ok1 else 'BAD'} 01 trusted+confirmed | {'OK ' if ok2 else 'BAD'} 02 camera")
    print("trust anchor:", TRUST)
    print("fixtures:", OUT, sorted(p.name for p in OUT.iterdir()))
    sys.exit(0 if ok1 and ok2 else 1)


if __name__ == "__main__":
    main()
