# -*- coding: utf-8 -*-
"""补充图形：点、多边形描边、圆环、箭头、放大镜、多行文字、聚焦遮罩。都画在 2 倍超采样图层上再缩回。"""
import math

from PIL import Image, ImageDraw, ImageFilter

from vis import *


class OV:
    """覆盖 (x0,y0)-(x1,y1) 区域的超采样画布。"""

    def __init__(self, x0, y0, x1, y1, k=2, pad=18):
        x0, y0 = int(math.floor(x0)) - pad, int(math.floor(y0)) - pad
        x1, y1 = int(math.ceil(x1)) + pad + 1, int(math.ceil(y1)) + pad + 1
        self.k = k
        self.x0, self.y0, self.x1, self.y1 = max(x0, 0), max(y0, 0), min(x1, W), min(y1, H)
        self.im = Image.new('RGBA', (max(1, (self.x1 - self.x0) * k), max(1, (self.y1 - self.y0) * k)), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.im)

    def p(self, x, y):
        return (x - self.x0) * self.k, (y - self.y0) * self.k

    def commit(self, frame, alpha=1.0):
        if self.x1 <= self.x0 or self.y1 <= self.y0 or alpha <= 0.004:
            return
        ov = self.im.resize((self.x1 - self.x0, self.y1 - self.y0), Image.BOX)
        if alpha < 0.996:
            ov.putalpha(ov.getchannel('A').point([int(v * alpha) for v in range(256)]))
        frame.paste(ov, (self.x0, self.y0), ov)


def points(f, pts, r=4.0, color=DOT, alpha=1.0):
    if not pts or alpha <= 0.004:
        return
    xs, ys = zip(*pts)
    ov = OV(min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
    for x, y in pts:
        cx, cy = ov.p(x, y)
        ov.d.ellipse([cx - r * 2, cy - r * 2, cx + r * 2, cy + r * 2], fill=color + (255,))
    ov.commit(f, alpha)


def points_multi(f, pts, colors, r=3.5, alpha=1.0):
    if not pts or alpha <= 0.004:
        return
    xs, ys = zip(*pts)
    ov = OV(min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
    for (x, y), c in zip(pts, colors):
        cx, cy = ov.p(x, y)
        ov.d.ellipse([cx - r * 2, cy - r * 2, cx + r * 2, cy + r * 2], fill=tuple(c) + (255,))
    ov.commit(f, alpha)


def poly_outline(f, pts, color, width=5, alpha=1.0, progress=1.0, fill=44):
    """多边形描边；progress<1 时按周长逐段画出；fill 为内部填充透明度（0 表示不填）。"""
    if alpha <= 0.004 or len(pts) < 2:
        return
    P = list(pts) + [pts[0]]
    if progress < 1:
        L = [math.dist(P[i], P[i + 1]) for i in range(len(P) - 1)]
        target, acc, cut = sum(L) * clamp01(progress), 0.0, []
        for i, l in enumerate(L):
            if acc + l <= target:
                cut.append(P[i])
            else:
                k = (target - acc) / l
                cut += [P[i], (lerp(P[i][0], P[i + 1][0], k), lerp(P[i][1], P[i + 1][1], k))]
                break
            acc += l
        P = cut
    xs, ys = zip(*pts)
    ov = OV(min(xs) - width, min(ys) - width, max(xs) + width, max(ys) + width)
    if fill and progress >= 1:
        ov.d.polygon([ov.p(*q) for q in pts], fill=color + (fill,))
    if len(P) >= 2:
        ov.d.line([ov.p(*q) for q in P], fill=color + (255,), width=int(width * ov.k), joint='curve')
    ov.commit(f, alpha)


def ring(f, x, y, r, color, alpha=1.0, width=4):
    if alpha <= 0.004:
        return
    ov = OV(x - r - width, y - r - width, x + r + width, y + r + width)
    cx, cy = ov.p(x, y)
    R = (r + width / 2) * ov.k
    ov.d.ellipse([cx - R, cy - R, cx + R, cy + R], outline=color + (255,), width=int(width * ov.k))
    ov.commit(f, alpha)


def arrow(f, p0, p1, color, alpha=1.0, width=3, progress=1.0, head=13):
    if alpha <= 0.004 or progress <= 0:
        return
    q = (lerp(p0[0], p1[0], progress), lerp(p0[1], p1[1], progress))
    ov = OV(min(p0[0], q[0]) - head, min(p0[1], q[1]) - head, max(p0[0], q[0]) + head, max(p0[1], q[1]) + head)
    ov.d.line([ov.p(*p0), ov.p(*q)], fill=color + (230,), width=int(width * ov.k))
    if progress > 0.92:
        ang = math.atan2(q[1] - p0[1], q[0] - p0[0])
        tip = [q, (q[0] - head * math.cos(ang - 0.45), q[1] - head * math.sin(ang - 0.45)),
               (q[0] - head * math.cos(ang + 0.45), q[1] - head * math.sin(ang + 0.45))]
        ov.d.polygon([ov.p(*z) for z in tip], fill=color + (255,))
    ov.commit(f, alpha)


@lru_cache(maxsize=32)
def _circle_mask(r):
    k = 4
    m = Image.new('L', (2 * r * k, 2 * r * k), 0)
    ImageDraw.Draw(m).ellipse([0, 0, 2 * r * k - 1, 2 * r * k - 1], fill=255)
    return m.resize((2 * r, 2 * r), Image.LANCZOS)


def lens(f, im, cx, cy, px, py, r, zoom, alpha=1.0, border=WHITE):
    """放大镜：画面 (cx,cy) 处半径 r 的圆镜，显示 im 中以源图坐标 (px,py) 为中心、半径 r/zoom 的区域。"""
    if alpha <= 0.004:
        return
    r = int(round(r))
    if r < 3:
        return
    rs = r / zoom
    crop = im.resize((2 * r, 2 * r), Image.BICUBIC, box=(px - rs, py - rs, px + rs, py + rs)).convert('RGB')
    shadow(f, cx - r, cy - r, 2 * r, 2 * r, r, 0.9 * alpha, dy=8)
    f.paste(crop, (int(round(cx - r)), int(round(cy - r))), _circle_mask(r).point([int(v * alpha) for v in range(256)]))
    ring(f, cx, cy, r + 2, border, alpha, 4)
    ring(f, cx, cy, r + 6, (20, 24, 32), 0.55 * alpha, 2)


@lru_cache(maxsize=256)
def para(lines, size=36, color=MUTED, gap=2, weight='r'):
    layers = [text_layer(l, size, color, weight) for l in lines]
    im = Image.new('RGBA', (max(l.size[0] for l in layers), sum(l.size[1] for l in layers) + gap * (len(layers) - 1)), (0, 0, 0, 0))
    y = 0
    for l in layers:
        im.alpha_composite(l, (0, y))
        y += l.size[1] + gap
    return im


def rect_stroke(f, x0, y0, x1, y1, color, alpha=1.0, width=4, radius=12, k=1.0):
    """圆角矩形描边，k<1 时从中心向外放大出现。"""
    if alpha <= 0.004 or x1 <= x0 or y1 <= y0:
        return
    w, h = x1 - x0, y1 - y0
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    w, h = max(8, int(round(w * k))), max(8, int(round(h * k)))
    blit(f, rrect(w, h, int(radius * k), None, tuple(color) + (255,), width), cx, cy, alpha, 'cc')


def focus(f, rect, alpha=0.55, radius=14):
    """压暗 rect 以外的区域，突出一块界面。"""
    if alpha <= 0.004:
        return
    x0, y0, x1, y1 = rect
    a = int(255 * alpha)
    ov = OV(0, 0, W, H, k=1, pad=0)
    for box in [(0, 0, W, y0 - radius), (0, y1 + radius, W, H), (0, y0 - radius, x0 - radius, y1 + radius), (x1 + radius, y0 - radius, W, y1 + radius)]:
        bx0, by0, bx1, by1 = max(box[0], 0), max(box[1], 0), min(box[2], W), min(box[3], H)   # 目标贴到画面边缘时有的块是空的
        if bx1 - bx0 >= 1 and by1 - by0 >= 1:
            ov.d.rectangle([bx0, by0, bx1, by1], fill=(8, 10, 16, a))
    ov.commit(f)


def fade_black(f, k):
    if k <= 0.004:
        return
    ov = Image.new('RGB', (W, H), (0, 0, 0))
    f.paste(ov, (0, 0), Image.new('L', (W, H), int(255 * k)))
