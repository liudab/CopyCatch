# -*- coding: utf-8 -*-
"""绘图工具：画布、文字、圆角卡片、配对连线、关键点、界面镜头、光标、字幕。所有坐标单位为画面像素。"""
import math
from functools import lru_cache

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from common import W, H, FPS

BG = (15, 18, 24)
BLUE = (79, 140, 255)
CORAL = (255, 93, 115)
OK = (55, 201, 139)
WARN = (255, 184, 77)
MUTED = (140, 160, 191)
TEXT = (233, 237, 246)
WHITE = (255, 255, 255)
CARD = (30, 38, 54)
DOT = (255, 214, 92)            # 关键点
LINE_A = (255, 138, 96)         # 配对连线（左端）
LINE_B = (120, 180, 255)        # 配对连线（右端）


# ---------- 缓动 ----------
def clamp01(x):
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def lerp(a, b, k):
    return a + (b - a) * k


def seg(t, t0, dur):
    """t0 起 dur 秒内从 0 到 1 的进度（区间外截断）。"""
    return clamp01((t - t0) / dur) if dur > 0 else (1.0 if t >= t0 else 0.0)


def ease_out(x):
    x = clamp01(x)
    return 1 - (1 - x) ** 3


def ease_in_out(x):
    x = clamp01(x)
    return 3 * x * x - 2 * x * x * x


def ease_out_back(x, s=1.5):
    x = clamp01(x)
    return 1 + (s + 1) * (x - 1) ** 3 + s * (x - 1) ** 2


def env(t, t_on, t_off, fade=0.25):
    """t_on 淡入、t_off 前淡出的透明度包络。"""
    if t_off is None:
        return seg(t, t_on, fade)
    return min(seg(t, t_on, fade), 1 - seg(t, t_off - fade, fade))


# ---------- 画布 ----------
_bg = None


def background(t=None):
    """深色底：上亮下暗 + 顶部一团柔光 + 抖动防色带。给了时刻 t 就再叠三团缓慢游走的彩色柔光，
    让画面始终有细微变化（讲解停顿的时候不会像一张死图）。"""
    global _bg
    if _bg is None:
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        base = 13 + 9 * (1 - yy / H)
        glow = 26 * np.exp(-(((xx - W * 0.5) / (W * 0.55)) ** 2 + ((yy - H * 0.02) / (H * 0.62)) ** 2))
        img = np.stack([base + glow * 0.30 + 3, base + glow * 0.50 + 5, base + glow * 1.0 + 13], -1)
        img += np.random.default_rng(7).uniform(-0.5, 0.5, img.shape)
        _bg = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8), 'RGB')
    f = _bg.copy()
    return f if t is None else ImageChops.add(f, _glow(t))


# 游走柔光：(通道强度, x 周期/秒, y 周期/秒, 初相 x, 初相 y)
_BLOBS = [((10, 20, 44), 37.0, 29.0, 0.0, 1.3),      # 蓝
          ((40, 13, 16), 31.0, 41.0, 2.1, 0.4),      # 珊瑚
          ((6, 24, 22), 43.0, 23.0, 4.0, 2.6)]       # 青
_gy, _gx = np.mgrid[0:27, 0:48].astype(np.float32)


def _glow(t):
    field = np.zeros((27, 48, 3), np.float32)
    for (rgb, tx, ty, px, py) in _BLOBS:
        cx, cy = 0.5 + 0.40 * math.sin(2 * math.pi * t / tx + px), 0.5 + 0.40 * math.cos(2 * math.pi * t / ty + py)
        g = np.exp(-((_gx / 48 - cx) ** 2 + (_gy / 27 - cy) ** 2) / (2 * 0.30 ** 2))         # 中心处的亮度增量就是 rgb
        field += g[..., None] * np.array(rgb, np.float32)
    return Image.fromarray(np.clip(field, 0, 255).astype(np.uint8), 'RGB').resize((W, H), Image.BICUBIC)


def blit(frame, layer, x, y, alpha=1.0, anchor='lt'):
    """把 RGBA 图层贴到画面，可带透明度；anchor 形如 'lt' 'ct' 'cc' 'rb'。"""
    if alpha <= 0.004:
        return
    w, h = layer.size
    if anchor[0] == 'c':
        x -= w / 2
    elif anchor[0] == 'r':
        x -= w
    if len(anchor) > 1 and anchor[1] == 'c':
        y -= h / 2
    elif len(anchor) > 1 and anchor[1] == 'b':
        y -= h
    x, y = int(round(x)), int(round(y))
    if layer.mode == 'RGBA':
        mask = layer.getchannel('A')
        if alpha < 0.996:
            mask = mask.point([int(v * alpha) for v in range(256)])
    else:
        layer = layer.convert('RGB')
        mask = None if alpha >= 0.996 else Image.new('L', (w, h), int(255 * alpha))
    if x >= 0 and y >= 0 and x + w <= W and y + h <= H:
        frame.paste(layer, (x, y), mask)
    else:
        sx0, sy0, sx1, sy1 = max(0, -x), max(0, -y), min(w, W - x), min(h, H - y)
        if sx1 <= sx0 or sy1 <= sy0:
            return
        box = (sx0, sy0, sx1, sy1)
        frame.paste(layer.crop(box), (x + sx0, y + sy0), mask.crop(box))


def sblit(frame, layer, x, y, s=1.0, alpha=1.0, anchor='cc'):
    """带缩放的贴图（弹出动画用）。"""
    if s <= 0.01:
        return
    if abs(s - 1.0) > 0.003:
        layer = layer.resize((max(1, int(layer.size[0] * s)), max(1, int(layer.size[1] * s))), Image.BICUBIC)
    blit(frame, layer, x, y, alpha, anchor)


# ---------- 文字 ----------
@lru_cache(maxsize=None)
def font(size, weight='r'):
    fn = {'r': 'msyh.ttc', 'b': 'msyhbd.ttc', 'l': 'msyhl.ttc', 'm': 'consola.ttf', 'mb': 'consolab.ttf'}[weight]
    return ImageFont.truetype('C:/Windows/Fonts/' + fn, int(size))


@lru_cache(maxsize=1024)
def text_layer(text, size, color, weight='r', pad=8):
    f = font(size, weight)
    l, t, r, b = f.getbbox(text)
    im = Image.new('RGBA', (r - l + 2 * pad, b - t + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((pad - l, pad - t), text, font=f, fill=tuple(color) + (255,))
    return im


@lru_cache(maxsize=512)
def rrect(w, h, r, fill=None, outline=None, ow=2):
    """圆角矩形（2 倍超采样后缩回，边缘抗锯齿）。"""
    k = 2
    im = Image.new('RGBA', (w * k, h * k), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle([0, 0, w * k - 1, h * k - 1], radius=r * k, fill=fill, outline=outline, width=ow * k)
    return im.resize((w, h), Image.LANCZOS)


@lru_cache(maxsize=512)
def rmask(w, h, r):
    return rrect(w, h, r, (255, 255, 255, 255)).getchannel('A')


@lru_cache(maxsize=512)
def chip(text, size=30, fg=TEXT, bg=None, outline=None, weight='r', padx=22, pady=12, radius=14, ow=2):
    t = text_layer(text, size, fg, weight)
    im = rrect(t.size[0] + 2 * padx, t.size[1] + 2 * pady, radius, bg, outline, ow).copy()
    im.alpha_composite(t, (padx, pady))
    return im


@lru_cache(maxsize=64)
def _shadow(w, h, r, blur=26, spread=12):
    k = Image.new('L', (w + 2 * spread, h + 2 * spread), 0)
    ImageDraw.Draw(k).rounded_rectangle([spread, spread, spread + w, spread + h], radius=r, fill=190)
    k = k.filter(ImageFilter.GaussianBlur(blur))
    sh = Image.new('RGBA', k.size, (0, 0, 0, 255))
    sh.putalpha(k)
    return sh


def shadow(frame, x, y, w, h, r=16, alpha=0.9, dy=14):
    w, h = (w + 3) // 4 * 4, (h + 3) // 4 * 4
    blit(frame, _shadow(w, h, r), x - 12, y - 12 + dy, alpha)


_rs = {}


def fit(im, w, h, resample=Image.LANCZOS):
    """缩放并缓存（静态尺寸的图片每帧复用）。"""
    w, h = max(2, int(w)), max(2, int(h))
    key = (id(im), w, h, resample)
    if key not in _rs:
        if len(_rs) > 160:
            _rs.clear()
        _rs[key] = im.convert('RGB').resize((w, h), resample)
    return _rs[key]


def panel(frame, im, x, y, w, h, alpha=1.0, radius=16, shadow_a=0.85, border=None):
    """带投影的圆角图片。"""
    w, h = max(2, int(round(w))), max(2, int(round(h)))
    x, y = int(round(x)), int(round(y))
    if w < 8 or h < 8:
        return
    if shadow_a > 0:
        shadow(frame, x, y, w, h, radius, shadow_a * alpha)
    m = rmask(w, h, radius)
    src = fit(im, w, h)
    if alpha < 0.996:                    # 半透明：先和底图混合
        bg = _safe_crop(frame, x, y, w, h)
        if bg.size != (w, h):            # 面板有一部分在画面外：只混合露出来的那一块
            box = (max(0, -x), max(0, -y), max(0, -x) + bg.size[0], max(0, -y) + bg.size[1])
            src = src.copy()
            src.paste(Image.blend(bg, src.crop(box), alpha), box)
        else:
            src = Image.blend(bg, src, alpha)
    frame.paste(src, (x, y), m)
    if border:
        blit(frame, rrect(w, h, radius, None, border + (255,), 3), x, y, alpha)


# ---------- 配对连线 ----------
def lines(frame, segs, colors=None, alpha=1.0, width=2, dots=True, dot_r=3.5, grow=1.0, stagger=0.6):
    """segs: [((x1,y1),(x2,y2)), ...]；grow<1 时逐条生长并错峰出现。"""
    if not segs or alpha <= 0.004:
        return
    xs = [p[0] for s in segs for p in s]
    ys = [p[1] for s in segs for p in s]
    m = 12
    x0, y0 = max(int(min(xs)) - m, 0), max(int(min(ys)) - m, 0)
    x1, y1 = min(int(max(xs)) + m + 1, W), min(int(max(ys)) + m + 1, H)
    if x1 <= x0 or y1 <= y0:
        return
    k = 2
    ov = Image.new('RGBA', ((x1 - x0) * k, (y1 - y0) * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    n = len(segs)
    for i, (p1, p2) in enumerate(segs):
        g = grow if grow >= 1 else clamp01((grow * (1 + stagger) - i / n) / stagger)
        if g <= 0:
            continue
        q = (lerp(p1[0], p2[0], g), lerp(p1[1], p2[1], g))
        c = colors[i] if colors else LINE_A
        a = int(255 * 0.72)
        d.line([(p1[0] - x0) * k, (p1[1] - y0) * k, (q[0] - x0) * k, (q[1] - y0) * k], fill=c + (a,), width=width * k)
        if dots and g >= 1:
            for p in (p1, p2):
                cx, cy = (p[0] - x0) * k, (p[1] - y0) * k
                d.ellipse([cx - dot_r * k, cy - dot_r * k, cx + dot_r * k, cy + dot_r * k], fill=c + (255,))
    ov = ov.resize((x1 - x0, y1 - y0), Image.BOX)
    if alpha < 0.996:
        a = np.asarray(ov.getchannel('A'), dtype=np.float32) * alpha
        ov.putalpha(Image.fromarray(a.astype(np.uint8), 'L'))
    frame.paste(ov, (x0, y0), ov)


def _safe_crop(frame, x, y, w, h):
    return frame.crop((max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)))


@lru_cache(maxsize=4)
def _palette(n, h0=0.05, h1=0.60, s=0.95, v=1.0):
    import colorsys
    return [tuple(int(255 * c) for c in colorsys.hsv_to_rgb(lerp(h0, h1, i / max(n - 1, 1)), s, v)) for i in range(n)]


def rainbow(segs, colors=None):
    """按连线序号从暖色到冷色配色（成束时看起来是一道彩色的光带）。"""
    return list(_palette(len(segs)))


# ---------- 关键点 ----------
_DOTS = {}


def make_dots(key, w, h, pts, r=3.2, color=DOT, outline=(20, 24, 32, 230)):
    k = 2
    ov = Image.new('RGBA', (w * k, h * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    for x, y in pts:
        cx, cy = x * k, y * k
        d.ellipse([cx - (r + 0.9) * k, cy - (r + 0.9) * k, cx + (r + 0.9) * k, cy + (r + 0.9) * k], fill=outline)
        d.ellipse([cx - r * k, cy - r * k, cx + r * k, cy + r * k], fill=color + (255,))
    _DOTS[key] = ov.resize((w, h), Image.BOX)
    return _DOTS[key]


def dots(frame, layer, x, y, reveal=None, alpha=1.0):
    """reveal: 与图层同尺寸的 0~1 浮点遮罩（H×W），为空则整体显示。"""
    x, y = int(round(x)), int(round(y))
    a = np.asarray(layer.getchannel('A'), dtype=np.float32)
    if reveal is not None:
        a = a * reveal[..., None] if reveal.ndim == 3 else a * reveal
    if alpha < 0.996:
        a = a * alpha
    if a.max() < 1:
        return
    mask = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), 'L')
    frame.paste(layer, (x, y), mask)


# ---------- 界面镜头 ----------
_BD = {}


def _backdrop(key, view):
    """露出截图边缘时的垫底：把当前视野拉伸到整幅、虚化并压暗。按镜头位置粗粒度缓存（缓动中不必每帧重算）。"""
    if _BD.get('k') == key:
        return _BD['im']
    im = view.resize((W, H), Image.BILINEAR).filter(ImageFilter.GaussianBlur(34))
    im = ImageEnhance.Brightness(im).enhance(0.5)
    _BD['k'], _BD['im'] = key, im
    return im


def camera(frame, src, cx, cy, zoom, alpha=1.0):
    """把界面截图按镜头画满整幅：画面中心对准源图 (cx, cy)，zoom = 每个源像素占几个画面像素。亚像素平滑。
    镜头露出截图边缘时，露出部分用这张截图的虚化放大版垫底。"""
    vw, vh = W / zoom, H / zoom
    fx0, fy0 = cx - vw / 2, cy - vh / 2
    sx0, sy0 = max(fx0, 0.0), max(fy0, 0.0)
    sx1, sy1 = min(fx0 + vw, float(src.size[0])), min(fy0 + vh, float(src.size[1]))
    if sx1 <= sx0 or sy1 <= sy0:
        return
    x, y = (sx0 - fx0) * zoom, (sy0 - fy0) * zoom
    xi, yi = int(round(x)), int(round(y))
    ox, oy = (xi - x) / zoom, (yi - y) / zoom
    ox = min(max(ox, -sx0), src.size[0] - sx1)          # 贴到源图边缘时放弃亚像素补偿
    oy = min(max(oy, -sy0), src.size[1] - sy1)
    out_w, out_h = max(1, int(round((sx1 - sx0) * zoom))), max(1, int(round((sy1 - sy0) * zoom)))
    view = src.resize((out_w, out_h), Image.BICUBIC, box=(sx0 + ox, sy0 + oy, sx1 + ox, sy1 + oy))
    if xi <= 0 and yi <= 0 and xi + out_w >= W and yi + out_h >= H:
        blit(frame, view, xi, yi, alpha)
        return
    layer = _backdrop((id(src), xi // 12, yi // 12, out_w // 12, out_h // 12), view).copy()
    layer.paste(view, (xi, yi))
    blit(frame, layer, 0, 0, alpha)


DRIFT = 0.0015     # 界面镜头每秒推近 0.15%：镜头停在某个位置时画面仍在极缓慢地动


def cam_track(t, keys):
    """镜头关键帧 [(t, cx, cy, zoom), ...] 之间平滑插值；整体叠加一个极慢的推近（标注、光标都按同一镜头算，不会错位）。"""
    if t <= keys[0][0]:
        a = keys[0][1:]
    else:
        for (ta, *a), (tb, *b) in zip(keys, keys[1:]):
            if ta <= t <= tb:
                k = ease_in_out((t - ta) / (tb - ta))
                a = lerp(a[0], b[0], k), lerp(a[1], b[1], k), lerp(a[2], b[2], k)
                break
        else:
            a = keys[-1][1:]
    return a[0], a[1], a[2] * (1 + DRIFT * max(t - keys[0][0], 0.0))


def to_screen(cx, cy, zoom, px, py):
    """源图坐标 → 画面坐标（与 camera 同一镜头）。"""
    return (px - cx) * zoom + W / 2, (py - cy) * zoom + H / 2


# ---------- 光标与标注 ----------
@lru_cache(maxsize=1)
def _cursor():
    pts = [(0, 0), (0, 17), (4.2, 13.2), (7.2, 20.6), (9.7, 19.5), (6.6, 12.4), (12.2, 12.4)]
    k = 8
    im = Image.new('RGBA', (16 * k, 23 * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    P = [(x * k, y * k) for x, y in pts]
    d.polygon(P, fill=(255, 255, 255, 255))
    d.line(P + [P[0]], fill=(20, 24, 32, 255), width=int(1.5 * k), joint='curve')
    return im.resize((44, 62), Image.LANCZOS)


def cursor(frame, x, y, alpha=1.0):
    blit(frame, _cursor(), x - 3, y - 2, alpha)


def ripple(frame, x, y, k, color=(255, 255, 255)):
    """点击波纹，k 从 0 到 1。"""
    if k <= 0 or k >= 1:
        return
    r = (10 + 42 * ease_out(k)) * 2
    a = int(220 * (1 - k))
    k2 = 2
    ov = Image.new('RGBA', (130 * k2, 130 * k2), (0, 0, 0, 0))
    c = 65 * k2
    ImageDraw.Draw(ov).ellipse([c - r, c - r, c + r, c + r], outline=color + (a,), width=4 * k2)
    ov = ov.resize((130, 130), Image.LANCZOS)
    frame.paste(ov, (int(x) - 65, int(y) - 65), ov)


def leader(frame, tx, ty, px, py, color=BLUE, alpha=1.0, dot=7):
    """从标注 (px,py) 指向目标 (tx,ty) 的引线和小圆点。"""
    if alpha <= 0.004:
        return
    x0, y0, x1, y1 = int(min(tx, px)) - 12, int(min(ty, py)) - 12, int(max(tx, px)) + 13, int(max(ty, py)) + 13
    x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, W), min(y1, H)
    if x1 <= x0 or y1 <= y0:
        return
    k = 2
    ov = Image.new('RGBA', ((x1 - x0) * k, (y1 - y0) * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    d.line([(px - x0) * k, (py - y0) * k, (tx - x0) * k, (ty - y0) * k], fill=color + (230,), width=3 * k)
    cx, cy = (tx - x0) * k, (ty - y0) * k
    d.ellipse([cx - dot * k, cy - dot * k, cx + dot * k, cy + dot * k], fill=color + (255,))
    d.ellipse([cx - (dot + 5) * k, cy - (dot + 5) * k, cx + (dot + 5) * k, cy + (dot + 5) * k], outline=color + (160,), width=2 * k)
    ov = ov.resize((x1 - x0, y1 - y0), Image.BOX)
    if alpha < 0.996:
        ov.putalpha(ov.getchannel('A').point([int(v * alpha) for v in range(256)]))
    frame.paste(ov, (x0, y0), ov)


def callout(frame, text, tx, ty, px, py, alpha=1.0, color=BLUE, size=30, anchor='cc'):
    """带引线的标注：文字块中心在 (px,py)，指向 (tx,ty)。"""
    if alpha <= 0.004:
        return
    leader(frame, tx, ty, px, py, color, alpha)
    c = chip(text, size, TEXT, (18, 22, 30, 236), tuple(color) + (255,), 'b', 24, 13, 16, 3)
    blit(frame, c, px, py, alpha, anchor)


# ---------- 字幕 ----------
@lru_cache(maxsize=256)
def _sub(text):
    t = text_layer(text, 46, (255, 255, 255), 'r', pad=24)
    sh = Image.new('RGBA', t.size, (0, 0, 0, 255))
    sh.putalpha(t.getchannel('A').filter(ImageFilter.GaussianBlur(7)))
    return sh, t


def subtitle(frame, text, alpha, y=1004):
    if alpha <= 0.004:
        return
    sh, t = _sub(text)
    blit(frame, sh, W / 2, y, 0.9 * alpha, 'ct')
    blit(frame, t, W / 2, y, alpha, 'ct')


@lru_cache(maxsize=1)
def _bottom_shade():
    h = 300
    a = np.linspace(0, 215, h, dtype=np.float32)[:, None] ** 1.3 / 215 ** 1.3 * 215
    im = Image.new('RGBA', (W, h), (10, 12, 18, 255))
    im.putalpha(Image.fromarray(np.repeat(a, W, 1).astype(np.uint8), 'L'))
    return im


def bottom_shade(frame, alpha=1.0):
    blit(frame, _bottom_shade(), 0, H - 300, alpha)
