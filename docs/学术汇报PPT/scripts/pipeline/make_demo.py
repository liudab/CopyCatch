# -*- coding: utf-8 -*-
"""构建 CopyCatch 汇报用演示数据（真实样例 + 派生变换副本 + 自制 PDF/PPTX 文档）。
用法: python make_demo.py <src_testset_dir> <out_root>
"""
import sys, shutil
from pathlib import Path
import numpy as np
import cv2

SRC = Path(sys.argv[1])
ROOT = Path(sys.argv[2])
DEMO = ROOT / "demo_batch"
LIBSRC = ROOT / "lib_src"
for d in (DEMO, LIBSRC / "A_投稿稿件PDF", LIBSRC / "B_已发表图集", LIBSRC / "C_补充材料PPTX", LIBSRC / "D_大数据集"):
    d.mkdir(parents=True, exist_ok=True)


def rd(p):
    return cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_UNCHANGED)


def wr(p, im, q=None):
    ext = p.suffix.lower()
    if im.ndim == 3 and im.shape[2] == 4 and ext in (".jpg", ".jpeg"):
        im = cv2.cvtColor(im, cv2.COLOR_BGRA2BGR)
    if ext in (".jpg", ".jpeg"):
        ok, buf = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, q or 92])
    else:
        ok, buf = cv2.imencode(".png", im)
    p.write_bytes(buf.tobytes())
    return im


def bgr(im):
    return cv2.cvtColor(im, cv2.COLOR_BGRA2BGR) if im.ndim == 3 and im.shape[2] == 4 else im


p1, p2, p3, p4 = rd(SRC / "图片1.png"), rd(SRC / "图片2.png"), rd(SRC / "图片3.png"), rd(SRC / "图片4.jpg")
w1, w2 = rd(SRC / "418b31dade994768aa1eeb3f70c8d2f2.webp"), rd(SRC / "8e4c1af2fd5a4a83a8571dd0ea66fde6.webp")
print("图片1", p1.shape, "图片2", p2.shape, "图片3", p3.shape, "图片4", p4.shape, "w1", w1.shape, "w2", w2.shape)

# ---------- A. 独立图片（真实样例，保留原始像素） ----------
A1 = DEMO / "Fig1_荧光网格_三组.png";    wr(A1, p2)
A2 = DEMO / "Fig2_DAPI_双视野.png";      wr(A2, p3)
A3 = DEMO / "Fig3_文献对比图.jpg";       wr(A3, p4)
A4 = DEMO / "Fig4_免疫荧光_A.png";       wr(A4, bgr(w1))
A5 = DEMO / "Fig5_免疫荧光_B.jpg";       wr(A5, bgr(w2), q=45)          # 低质量重压缩 → 取证标记

# ---------- B. 派生变换副本 ----------
B1 = DEMO / "Fig6_DAPI_双视野_镜像.png"; wr(B1, cv2.flip(p3, 1))        # 水平镜像
b2 = cv2.resize(bgr(p4), None, fx=0.7, fy=0.7, interpolation=cv2.INTER_AREA)
B2 = DEMO / "Fig7_文献对比图_缩放70.jpg"; wr(B2, b2, q=85)              # 0.7× 缩放 + JPEG

# 局部复用：把 Fig3 的左上面板（原始分辨率）贴进另一张图（同分辨率局部重复 = 最难的 T24 场景）
x0, y0, x1, y1 = 38, 153, 251, 353
panel = bgr(p4)[y0:y1, x0:x1].copy()
canvas = np.full((420, 900, 3), 255, np.uint8)
other = cv2.resize(bgr(w2), (400, 344), interpolation=cv2.INTER_AREA)
canvas[40:384, 470:870] = other
ph, pw = panel.shape[:2]
canvas[80:80 + ph, 120:120 + pw] = panel
cv2.putText(canvas, "Fig. 3A", (118, 70), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 2, cv2.LINE_AA)
cv2.putText(canvas, "Fig. 3B", (468, 70), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 2, cv2.LINE_AA)
cv2.rectangle(canvas, (112, 72), (120 + pw + 8, 80 + ph + 8), (0, 0, 0), 1)
cv2.rectangle(canvas, (462, 32), (878, 392), (0, 0, 0), 1)
B3 = DEMO / "Fig8_局部复用_裁剪拼图.png"; wr(B3, canvas)

B4 = DEMO / "Fig9_荧光网格_旋转90.jpg"; wr(B4, cv2.rotate(bgr(p2), cv2.ROTATE_90_CLOCKWISE), q=90)
base = bgr(p2)
sw = base[:, :, [2, 1, 0]].astype(np.float32)                      # R↔B 通道置换（线性换色）
sw = np.clip(sw * np.array([1.25, 1.10, 0.70]), 0, 255).astype(np.uint8)
white = (base.min(axis=2) > 235)                                   # 白底保持不变
sw[white] = base[white]
B5 = DEMO / "Fig10_荧光网格_换色.jpg"; wr(B5, sw, q=90)

# 合成元数据样例：人工写入 EXIF/XMP（AI 生成器 + 编辑软件标记），演示元数据类取证
import struct, io
from PIL import Image

def build_exif(entries):
    n = len(entries); ifd = 2 + 12 * n + 4; off = 8 + ifd
    body = struct.pack("<H", n); heap = b""
    for tag, text in entries:
        b = text.encode("ascii") + b"\x00"
        if len(b) <= 4:
            body += struct.pack("<HHI4s", tag, 2, len(b), b)
        else:
            body += struct.pack("<HHII", tag, 2, len(b), off + len(heap)); heap += b
    return b"II*\x00" + struct.pack("<I", 8) + body + struct.pack("<I", 0) + heap

exif = b"Exif" + bytes([0, 0]) + build_exif([(0x0131, "Adobe Photoshop 26.2 (Windows)"), (0x010E, "AI-assisted schematic generated with DALL-E 3, retouched")])
xmp = (b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/">'
       b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" '
       b'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:description>generated with DALL-E 3</dc:description>'
       b'</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>')
brain = cv2.resize(bgr(p1)[105:1100, 314:4400], None, fx=0.28, fy=0.28, interpolation=cv2.INTER_AREA)
Image.fromarray(brain[:, :, ::-1]).save(DEMO / "Fig11_合成元数据样例.jpg", "JPEG", quality=88, exif=exif, xmp=xmp)

# ---------- C. 自制文档（内嵌图 → 演示自动抽图与追溯链） ----------
import fitz
pdf = fitz.open()
for i, (im, cap) in enumerate([(bgr(p4), "Figure 1"), (bgr(p3), "Figure 2"), (bgr(w1), "Figure 3"), (bgr(w2), "Figure 4")]):
    pg = pdf.new_page(width=595, height=842)
    pg.insert_text((50, 60), f"Demo manuscript - page {i + 1}", fontsize=12)
    h, w = im.shape[:2]
    s = min(495 / w, 560 / h)
    buf = cv2.imencode(".png", im)[1].tobytes()
    pg.insert_image(fitz.Rect(50, 90, 50 + w * s, 90 + h * s), stream=buf)
    pg.insert_text((50, 90 + h * s + 24), f"{cap}. Illustrative figure embedded in PDF.", fontsize=10)
C1 = DEMO / "Demo_投稿稿件.pdf"; pdf.save(str(C1)); pdf.close()

from pptx import Presentation
from pptx.util import Inches
prs = Presentation(); prs.slide_width = Inches(10); prs.slide_height = Inches(7.5)
blank = prs.slide_layouts[6]


def slide(img, title, left=0.5, top=1.0, w_in=5.0):
    s = prs.slides.add_slide(blank)
    tmp = ROOT / f"_tmp_embed{len(prs.slides)}.png"
    cv2.imencode(".png", img)[1].tofile(str(tmp))
    s.shapes.add_picture(str(tmp), Inches(left), Inches(top), width=Inches(w_in))
    tb = s.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(9), Inches(0.6))
    tb.text_frame.text = title
    return s


m3 = cv2.flip(p3, 1)
slide(cv2.cvtColor(m3, cv2.COLOR_BGRA2BGR) if m3.ndim == 3 and m3.shape[2] == 4 else m3, "Supplementary Fig. S1 (mirrored view)")
slide(bgr(w1), "Supplementary Fig. S2", top=1.0, w_in=4.4)
panel2 = bgr(p2)[288:458, 154:411].copy()                      # NeuN/Sham 子区
slide(panel2, "Supplementary Fig. S3 (panel crop)", left=0.5, top=1.0, w_in=2.2)
slide(cv2.resize(bgr(p4), None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA), "Supplementary Fig. S4 (downscaled)", w_in=6.0)
C2 = DEMO / "Demo_补充材料.pptx"; prs.save(str(C2))
for t in ROOT.glob("_tmp_embed*.png"):
    t.unlink()

# ---------- 库来源 ----------
shutil.copyfile(C1, LIBSRC / "A_投稿稿件PDF" / C1.name)
for f in (A1, A2, A3, A4, A5, B1):
    shutil.copyfile(f, LIBSRC / "B_已发表图集" / f.name)
shutil.copyfile(C2, LIBSRC / "C_补充材料PPTX" / C2.name)
shutil.copyfile(SRC / "图片1.png", LIBSRC / "D_大数据集" / "FigS1_多通道脑切片拼图.png")

# ---------- 查询图 ----------
Q = ROOT / "query"; Q.mkdir(exist_ok=True)
cv2.imencode(".png", bgr(p2)[109:279, 154:411])[1].tofile(str(Q / "查询A_DAPI面板裁剪.png"))       # 小图（<0.4MP）
cv2.imencode(".png", bgr(p2)[288:458, 154:411])[1].tofile(str(Q / "查询B_NeuN面板裁剪.png"))
cv2.imencode(".jpg", bgr(p1)[3431:5580, 495:2940], [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tofile(str(Q / "查询C_脑片网格裁剪.jpg"))
cv2.imencode(".jpg", bgr(p1)[105:1100, 314:4400], [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tofile(str(Q / "查询D_脑切片上排裁剪.jpg"))
shutil.copyfile(B1, Q / "查询E_DAPI镜像.png")
cv2.imencode(".jpg", cv2.resize(bgr(p4), None, fx=0.55, fy=0.55, interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tofile(str(Q / "查询F_对比图缩放55.jpg"))

# 供画图用的原始裁剪
X = ROOT / "xtra"; X.mkdir(exist_ok=True)
cv2.imencode(".png", panel)[1].tofile(str(X / "panel2E.png"))
print("done:", len(list(DEMO.iterdir())), "files in", DEMO)
for f in sorted(DEMO.iterdir()):
    print("  ", f.name, f.stat().st_size)
