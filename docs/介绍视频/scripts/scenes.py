# -*- coding: utf-8 -*-
"""分镜。每个场景一个函数 (frame, sc, t)：t 是场景内的局部时间（秒），sc 是 timeline 里该场景的字典。
画面里用到的配对连线、重复区域都来自引擎真实输出（assets/matches.json）。"""
import json
import math
import os

import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFilter, ImageOps

import timeline
from common import ASSETS, W, H
from vis import *
from shapes import *


def C(sc, si, marker, off=0.0):
    """场景内局部时间：说到第 si 句的 marker 时的时刻。"""
    return timeline.cue(sc, si, marker, off) - sc['start']


def pop(t, t0, dur=0.45):
    return ease_out_back(seg(t, t0, dur))


# ---------- 素材 ----------
_IM = {}
with open(os.path.join(ASSETS, 'matches.json'), encoding='utf-8') as _f:
    MATCH = json.load(_f)


def A(name):
    if name not in _IM:
        _IM[name] = Image.open(os.path.join(ASSETS, name)).convert('RGB')
    return _IM[name]


FIG3, FIG8 = 'Fig3_文献对比图.jpg', 'Fig8_局部复用_裁剪拼图.png'


class Placed:
    """一张图在画面上的摆放位置，负责源图坐标 → 画面坐标。"""

    def __init__(self, im, x, y, w, h=None):
        self.im = im
        self.x, self.y, self.w = x, y, w
        self.s = w / im.size[0]
        self.h = h if h is not None else im.size[1] * self.s

    def pt(self, px, py):
        return self.x + px * self.s, self.y + py * self.s

    def rect(self, x0, y0, x1, y1):
        a, b = self.pt(x0, y0), self.pt(x1, y1)
        return a[0], a[1], b[0], b[1]

    def draw(self, f, alpha=1.0, radius=14, shadow_a=0.8):
        panel(f, self.im, self.x, self.y, self.w, self.h, alpha, radius, shadow_a)


def pair_segs(m, PA, PB, swap=False):
    out = []
    for x1, y1, x2, y2 in m['sample']:
        if swap:
            x1, y1, x2, y2 = x2, y2, x1, y1
        out.append((PA.pt(x1, y1), PB.pt(x2, y2)))
    return out


def demo_tag(f):
    blit(f, text_layer('演示数据', 22, (122, 138, 166)), 28, 1036, 0.85)


def headline(f, label, title, t0, t):
    k = ease_out(seg(t, t0, 0.5))
    blit(f, text_layer(label, 32, BLUE, 'b'), 120, 62 + (1 - k) * 12, k)
    blit(f, text_layer(title, 60, TEXT, 'b'), 120, 102 + (1 - k) * 12, k)


TAB_NAMES = ['找细节点', '配对', '看队形', '验像素']


def tabs(f, appear, active):
    w, h, gap = 250, 58, 18
    x0 = (W - 4 * w - 3 * gap) / 2
    for i, n in enumerate(TAB_NAMES):
        k = appear[i]
        if k <= 0:
            continue
        x, on = x0 + i * (w + gap), i == active
        blit(f, rrect(w, h, 29, BLUE + (255,) if on else (255, 255, 255, 16), None if on else (255, 255, 255, 46), 2), x, 62 - (1 - min(k, 1)) * 16, min(k, 1))
        blit(f, text_layer(str(i + 1), 26, (16, 35, 63) if on else MUTED, 'b'), x + 34, 62 + h / 2, min(k, 1), 'lc')
        blit(f, text_layer(n, 30, TEXT if on else MUTED, 'b' if on else 'r'), x + 66, 62 + h / 2, min(k, 1), 'lc')


def pair_far(k=1.0):
    """第二～四步的固定机位：左原图，右新图。"""
    return Placed(A(FIG3), 96 - (1 - k) * 50, 236, 740), Placed(A(FIG8), 1084 + (1 - k) * 50, 287, 740)


def pair_labels(f, PA, PB, alpha=1.0):
    blit(f, chip('图 A · 原图', 26, MUTED, None, (255, 255, 255, 44), padx=14, pady=7), PA.x, PA.y - 14, alpha, 'lb')
    blit(f, chip('图 B · 新图', 26, MUTED, None, (255, 255, 255, 44), padx=14, pady=7), PB.x, PB.y - 14, alpha, 'lb')


def crop_pair():
    m = MATCH['crop']
    pa, pb = np.array(m['poly_a'], float), np.array(m['poly_b'], float)
    return m, pa.min(0), pa.max(0), pb.min(0), pb.max(0)


def ghost(f, kk, alpha):
    """把原图上的那一块，按搬法贴到新图里的位置（半透明）。kk 0→1 为飞行进度。"""
    a, b = A(FIG3), A(FIG8)
    PA, PB = pair_far(1)
    _, a0, a1, b0, b1 = crop_pair()
    piece = a.crop((int(a0[0]), int(a0[1]), int(a1[0]) + 1, int(a1[1]) + 1))
    sx, sy = PA.pt(a0[0], a0[1])
    ex, ey = PB.pt(b0[0], b0[1])
    w = lerp(PA.w * (a1[0] - a0[0] + 1) / a.size[0], PB.w * (b1[0] - b0[0] + 1) / b.size[0], kk)
    h = lerp(PA.h * (a1[1] - a0[1] + 1) / a.size[1], PB.h * (b1[1] - b0[1] + 1) / b.size[1], kk)
    panel(f, piece, lerp(sx, ex, kk), lerp(sy, ey, kk), w, h, alpha, 8, 0.9)


@lru_cache(maxsize=2)
def warped_a():
    """原图 A 按搬法（单应矩阵）贴到新图 B 的坐标系之后的样子。"""
    im = cv2.imdecode(np.fromfile(os.path.join(ASSETS, FIG3), np.uint8), cv2.IMREAD_COLOR)
    Hm = np.array(MATCH['crop']['matrix'], np.float64)
    w, h = A(FIG8).size
    return Image.fromarray(cv2.cvtColor(cv2.warpPerspective(im, Hm, (w, h), flags=cv2.INTER_CUBIC), cv2.COLOR_BGR2RGB))


# ---------- 开场 / 结尾 ----------
@lru_cache(maxsize=1)
def _scrim():
    x = np.arange(W, dtype=np.float32)[None, :]
    a = np.clip(1 - x / (W * 0.66), 0, 1) ** 1.2 * 0.9
    im = Image.new('RGBA', (W, H), (8, 10, 16, 255))
    im.putalpha(Image.fromarray(np.repeat((a * 255).astype(np.uint8), H, 0), 'L'))
    return im


def constellation(f, t, t0, dur, alpha=0.42):
    m = MATCH['scale']
    PA = Placed(A(m['a']), -620, -200, 1800)
    PB = Placed(A(m['b']), 760, 260, 1800)
    segs = pair_segs(m, PA, PB)
    lines(f, segs, rainbow(segs), alpha, 2, dot_r=3, grow=ease_in_out(seg(t, t0, dur)))


def intro(f, sc, t):
    constellation(f, t, 0.0, 5.5)
    blit(f, _scrim(), 0, 0)
    k = ease_out(seg(t, 0.25, 0.7))
    blit(f, text_layer('CopyCatch', 176, TEXT, 'b'), 130, 360 + (1 - k) * 36, k)
    k2 = ease_out(seg(t, C(sc, 0, '是') - 0.08, 0.5))
    blit(f, text_layer('给图片查重的桌面工具', 62, BLUE, 'b'), 140, 592 + (1 - k2) * 22, k2)
    x = 140
    for i, s in enumerate(['图内重复', '图间同源', '特征库以图查重', '取证标记']):
        kk = ease_out(seg(t, 3.2 + i * 0.15, 0.4))
        c = chip(s, 30, MUTED, (255, 255, 255, 14), (255, 255, 255, 52), padx=20, pady=10)
        blit(f, c, x, 706, kk)
        x += c.size[0] + 14


def outro(f, sc, t):
    constellation(f, t, -2.0, 6.0, 0.3)
    fade_black(f, 0.5)
    k = ease_out(seg(t, 0.15, 0.6))
    blit(f, text_layer('CopyCatch', 150, TEXT, 'b'), 960, 262 + (1 - k) * 30, k, 'ct')
    words = ['认得准', '藏不住', '说得清', '跑得动']
    marks = ['认得准', '藏不住', '说得清', '跑得动']
    layers = [text_layer(w_, 72, TEXT, 'b') for w_ in words]
    gap = 54
    total = sum(l.size[0] for l in layers) + gap * 3
    x = (W - total) / 2
    for i, l in enumerate(layers):
        kk = pop(t, C(sc, 0, marks[i]), 0.42)
        blit(f, l, x, 500, min(kk, 1), 'lt')
        if i < 3:
            blit(f, text_layer('·', 60, BLUE, 'b'), x + l.size[0] + gap / 2, 500, min(kk, 1), 'ct')
        x += l.size[0] + gap
    blit(f, text_layer('学术图源核查 · 图内重复 / 图间同源 / 特征库以图查重 / 取证标记', 32, MUTED), 960, 680, seg(t, 3.0, 0.5), 'ct')
    blit(f, text_layer('画面中的示例图与检测结果来自本机演示数据', 26, (110, 124, 150)), 960, 1004, 0.9, 'ct')


# ---------- 问题 ----------
def hue(img, deg):
    hsv = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2HSV).astype(np.int16)
    hsv[..., 0] = (hsv[..., 0] + deg // 2) % 180          # OpenCV 色相 0~180
    return Image.fromarray(cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB))


_TILE = {}


def tile(name):
    if name not in _TILE:
        _, a0, a1, _, _ = crop_pair()
        base = A(FIG3).crop((int(a0[0]), int(a0[1]), int(a1[0]) + 1, int(a1[1]) + 1)).resize((150, 128), Image.LANCZOS)
        if name == '翻转':
            im = ImageOps.mirror(base)
        elif name == '缩放':
            im = Image.new('RGB', (150, 128), BG)
            im.paste(base.resize((105, 90), Image.LANCZOS), (22, 19))
        else:
            im = hue(base, 150)
        c = rrect(160, 160, 16, (30, 38, 54, 255), None).copy()
        c.paste(im.resize((126, 108), Image.LANCZOS), (17, 10))
        c.alpha_composite(text_layer(name, 28, TEXT, 'b'), (80 - text_layer(name, 28, TEXT, 'b').size[0] // 2, 122))
        _TILE[name] = c
    return _TILE[name]


def problem(f, sc, t):
    a, b = A(FIG3), A(FIG8)
    k = ease_out(seg(t, 0.1, 0.7))
    PA = Placed(a, 110 - (1 - k) * 180, 236, 760)
    PB = Placed(b, 1050 + (1 - k) * 180, 293, 760)
    PA.draw(f, k)
    PB.draw(f, k)
    blit(f, chip('文献里的图', 30, TEXT, (18, 22, 30, 220), None, padx=20, pady=9), PA.x, PA.y + PA.h + 16, k)
    blit(f, chip('新稿里的图', 30, TEXT, (18, 22, 30, 220), None, padx=20, pady=9), PB.x, PB.y + PB.h + 16, k)
    # 提问
    tq = C(sc, 0, '图却') - 0.15
    kq = pop(t, tq)
    if kq > 0:
        sblit(f, text_layer('?', 190, BLUE, 'b'), 960, 410, kq, seg(t, tq, 0.25) * (1 - seg(t, C(sc, 1, '贴'), 0.4)), 'cc')
        blit(f, text_layer('这两张图，有关系吗？', 46, TEXT, 'b'), 960, 150, env(t, tq + 0.1, C(sc, 1, '贴') + 0.45, 0.35), 'ct')
    # 把一小块贴过去
    m, a0, a1, b0, b1 = crop_pair()
    th = C(sc, 1, '一小块') - 0.25
    rect_stroke(f, *PA.rect(a0[0], a0[1], a1[0], a1[1]), BLUE, seg(t, th, 0.3), 5, 8, ease_out(seg(t, th, 0.35)))
    t0 = C(sc, 1, '贴')
    if t >= t0 - 0.3:
        lift, land = ease_out(seg(t, t0 - 0.3, 0.3)), seg(t, t0 + 0.95, 0.45)
        kf = ease_in_out(seg(t, t0, 0.9))
        piece = a.crop((int(a0[0]), int(a0[1]), int(a1[0]) + 1, int(a1[1]) + 1))
        wa, ha = PA.w * (a1[0] - a0[0] + 1) / a.size[0], PA.h * (a1[1] - a0[1] + 1) / a.size[1]
        wb, hb = PB.w * (b1[0] - b0[0] + 1) / b.size[0], PB.h * (b1[1] - b0[1] + 1) / b.size[1]
        sx, sy = PA.pt(a0[0], a0[1])
        ex, ey = PB.pt(b0[0], b0[1])
        g = lerp(1, 1.1, lift * (1 - land))
        panel(f, piece, lerp(sx, ex, kf), lerp(sy, ey, kf) - 90 * math.sin(math.pi * kf),
              lerp(wa, wb, kf) * g, lerp(ha, hb, kf) * g, lift * (1 - land), 8, 0.95)
    rect_stroke(f, *PB.rect(b0[0], b0[1], b1[0], b1[1]), CORAL, seg(t, t0 + 0.95, 0.3), 5, 8)
    # 三种处理
    for i, (name, mk) in enumerate([('翻转', '翻转'), ('缩放', '缩放'), ('换色', '颜色')]):
        kk = pop(t, C(sc, 1, mk))
        if kk > 0:
            sblit(f, tile(name), 560 + i * 200, 792, kk, min(1, kk * 1.3), 'lt')
    kk = pop(t, C(sc, 1, '普通'))
    if kk > 0:
        sblit(f, chip('普通比对方法：对不上', 34, (255, 236, 240), (70, 22, 32, 238), CORAL + (255,), 'b', 26, 14, 18, 3), 1430, 872, kk, min(1, kk * 1.3), 'cc')


# ---------- 第一步 ----------
_KP = {}


def kps(PA):
    key = (int(PA.w), int(PA.h))
    if key not in _KP:
        im = cv2.imdecode(np.fromfile(os.path.join(ASSETS, FIG3), np.uint8), cv2.IMREAD_COLOR)
        mask = (cv2.cvtColor(im, cv2.COLOR_BGR2HSV)[..., 1] > 40).astype(np.uint8) * 255     # 有颜色的地方 ≈ 图像内容
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13)))
        dets = cv2.SIFT_create(nfeatures=4500, contrastThreshold=0.03).detect(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), mask)
        pts = np.array([d.pt for d in dets], np.float32)
        resp = np.array([d.response for d in dets], np.float32)
        w, h = key
        disp = pts * [PA.s, PA.s]
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        noise = cv2.GaussianBlur(np.random.default_rng(3).random((h, w), dtype=np.float32), (0, 0), 26)
        D = np.sqrt(((xx - w * 0.5) / (w * 0.62)) ** 2 + ((yy - h * 0.5) / (h * 0.62)) ** 2) + (noise - 0.5) * 0.5
        # 三个相隔较远的强关键点当"痣"
        order = np.argsort(-resp)
        pick = []
        for i in order:
            if all(np.linalg.norm(pts[i] - pts[j]) > 330 for j in pick):
                pick.append(i)
            if len(pick) == 3:
                break
        _KP[key] = dict(layer=make_dots(key, w, h, disp, 3.0), disp=disp, src=pts, D=D, pick=pick)
    return _KP[key]


def step1(f, sc, t):
    a = A(FIG3)
    t4 = C(sc, 0, '一共')
    tabs(f, [pop(t, t4 + i * 0.22 - 0.3, 0.4) for i in range(4)], 0 if t >= C(sc, 1, '第一步') else -1)
    k = ease_out(seg(t, 0.25, 0.6))
    PA = Placed(a, 560, 204 + (1 - k) * 26, 1063)
    PA.draw(f, k)
    kt = ease_out(seg(t, C(sc, 1, '第一步') + 0.02, 0.45))
    blit(f, text_layer('01', 30, BLUE, 'b'), 96, 192 - (1 - kt) * 16, kt)
    blit(f, text_layer('找细节点', 88, TEXT, 'b'), 96, 224 - (1 - kt) * 16, kt)
    notes = [(C(sc, 1, '第一步') + 0.25, C(sc, 2, '就像'), ('在图里找出', '有辨识度的小细节')),
             (C(sc, 2, '就像'), C(sc, 3, '它先'), ('就像认人', '先记住痣和疤')),
             (C(sc, 3, '它先'), C(sc, 3, '记住'), ('铺开成千上万个', '细节点')),
             (C(sc, 3, '记住'), None, ('记住每个点', '周围的样子'))]
    for t_on, t_off, lines_ in notes:
        blit(f, para(lines_, 40, MUTED), 100, 372, env(t, t_on, t_off, 0.25))
    if k < 1:
        return
    K = kps(PA)
    t_m, t_on = C(sc, 2, '痣'), C(sc, 3, '挑出')
    fade = 1 - seg(t, t_on + 0.3, 0.5)
    for j, i in enumerate(K['pick']):
        km = pop(t, t_m + j * 0.28, 0.4)
        if km > 0 and fade > 0:
            x, y = PA.x + K['disp'][i][0], PA.y + K['disp'][i][1]
            ring(f, x, y, (24 + 7 * j) * (1 + 0.07 * math.sin((t - t_m) * 6)), WARN, min(km, 1) * fade, 4)
            points(f, [(x, y)], 7, WARN, min(km, 1) * fade)
    if t >= t_on:
        R = lerp(0.0, 1.9, ease_in_out(seg(t, t_on, 2.3)))
        dots(f, K['layer'], PA.x, PA.y, np.clip((R - K['D']) / 0.12, 0, 1))
        blit(f, chip('细节点 · SIFT 特征', 26, TEXT, (18, 22, 30, 225), DOT + (255,), padx=16, pady=8), PA.x + PA.w - 16, PA.y + 14, seg(t, t_on + 0.4, 0.3), 'rt')
    kl = pop(t, C(sc, 3, '记住'), 0.5)
    if kl > 0:                                   # 放大镜：看清一个点周围的样子
        px, py = K['src'][K['pick'][0]]
        sx, sy = PA.pt(px, py)
        lx, ly = min(sx + 330, PA.x + PA.w - 150), min(max(sy + 230, PA.y + 160), PA.y + PA.h - 160)
        ov = OV(sx - 24, sy - 24, sx + 24, sy + 24)
        ov.d.polygon([ov.p(sx - 16, sy), ov.p(sx + 16, sy), ov.p(lx, ly)], fill=(255, 255, 255, 46))
        ov.commit(f, kl)
        lens(f, a, lx, ly, px, py, 116 * min(kl, 1.0), 5.0, min(kl, 1.0))
        ring(f, sx, sy, 20, WHITE, min(kl, 1.0), 3)


# ---------- 第二步 ----------
def step2(f, sc, t):
    tabs(f, [1] * 4, 1)
    k = ease_out(seg(t, 0.15, 0.6))
    PA, PB = pair_far(k)
    segs = pair_segs(MATCH['crop'], PA, PB)
    colors = rainbow(segs)
    g = ease_out(seg(t, C(sc, 1, '两两'), 2.0))
    if g > 0:
        lines(f, segs, colors, 1.0, 2, dots=False, grow=g)
    PA.draw(f, 0.93 * k)
    PB.draw(f, 0.93 * k)
    pair_labels(f, PA, PB, k)
    if k < 1:
        return
    kd = ease_out(seg(t, C(sc, 1, '细节点') - 0.35, 0.5))
    if g <= 0:
        points(f, [s[0] for s in segs], 2.8, DOT, kd)
        points(f, [s[1] for s in segs], 2.8, DOT, kd)
    elif g >= 1:
        points(f, [s[0] for s in segs] + [s[1] for s in segs], 2.8, DOT)
    tc = C(sc, 2, '会连出')
    if t >= tc:
        n = int(round(MATCH['crop']['inliers'] * ease_out(seg(t, tc, 1.5))))
        blit(f, chip('匹配 %d 对' % n, 40, TEXT, (18, 22, 30, 235), BLUE + (255,), 'b', 26, 14, 18, 3), 960, 172, seg(t, tc, 0.25), 'cc')
        blit(f, text_layer('（画面抽样画出 300 条）', 22, MUTED), 960, 216, seg(t, tc + 0.4, 0.3), 'ct')


# ---------- 第三步 ----------
def step3(f, sc, t):
    tabs(f, [1] * 4, 2)
    PA, PB = pair_far(1)
    m, a0, a1, b0, b1 = crop_pair()
    segs = pair_segs(m, PA, PB)
    colors = rainbow(segs)
    t_ok = C(sc, 1, '翻转') + 1.0
    kg = seg(t, t_ok, 0.6)
    lines(f, segs, colors, lerp(1.0, 0.0, kg), 2, dots=False, grow=1)
    PA.draw(f, 0.93)
    PB.draw(f, 0.93)
    pair_labels(f, PA, PB)
    points(f, [s[0] for s in segs] + [s[1] for s in segs], 2.8, DOT, 1 - kg)
    kp = ease_out(seg(t, C(sc, 1, '搬法'), 0.6))
    for pts, col in [(m['poly_a'], BLUE), (m['poly_b'], CORAL)]:
        poly_outline(f, [PA.pt(*p) for p in pts] if col == BLUE else [PB.pt(*p) for p in pts], col, 5, kp, kp, fill=0)
    ka = ease_out(seg(t, C(sc, 1, '搬法') + 0.35, 0.6))
    for ca, cb in [((a0[0], a0[1]), (b0[0], b0[1])), ((a1[0], a0[1]), (b1[0], b0[1])),
                   ((a1[0], a1[1]), (b1[0], b1[1])), ((a0[0], a1[1]), (b0[0], b1[1]))]:
        arrow(f, PA.pt(*ca), PB.pt(*cb), TEXT, 0.75, 2.5, ka)
    k_ok = seg(t, t_ok, 0.4)
    for i, (n, mk) in enumerate([('平移', '平移'), ('缩放', '缩放'), ('旋转', '旋转'), ('镜像翻转', '或者')]):
        kk = pop(t, C(sc, 1, mk), 0.35)
        if kk <= 0:
            continue
        on = i == 0 and k_ok > 0
        c = chip(n, 34, (16, 35, 63) if on else TEXT, BLUE + (255,) if on else (30, 38, 54, 235), None if on else (255, 255, 255, 50), 'b' if on else 'r', 26, 12, 18)
        blit(f, c, 586 + [0, 152, 304, 456][i], 164, min(kk, 1) * lerp(1, 0.4 if i else 1, k_ok), 'lc')
    kk = ease_in_out(seg(t, t_ok, 0.8))
    if kk > 0:
        ghost(f, kk, 0.66 * seg(t, t_ok, 0.3))
        blit(f, chip('对上了：这一对只做了平移', 32, (14, 40, 30), OK + (255,), None, 'b', 24, 13, 18), 962, 760, pop(t, t_ok + 0.55), 'cc')


# ---------- 第四步 ----------
@lru_cache(maxsize=4)
def _stamp(text, color):
    t_ = text_layer(text, 96, color, 'b')
    im = rrect(t_.size[0] + 60, t_.size[1] + 20, 20, (10, 14, 12, 150), color + (255,), 8).copy()
    im.alpha_composite(t_, (30, 10))
    return im.rotate(8, expand=True, resample=Image.BICUBIC)


def step4_far(f, sc, t):
    PA, PB = pair_far(1)
    m, a0, a1, b0, b1 = crop_pair()
    kg = 1 - seg(t, 0.3, 0.6)
    segs = pair_segs(m, PA, PB)
    lines(f, segs, rainbow(segs), 0.25 * kg, 2, dots=False, grow=1)
    PA.draw(f, 0.93)
    PB.draw(f, 0.93)
    pair_labels(f, PA, PB)
    points(f, [s[0] for s in segs] + [s[1] for s in segs], 2.8, DOT, kg)
    ghost(f, 1.0, 0.66 * kg)
    kq = C(sc, 2, '清清楚楚')
    kp = ease_out(seg(t, kq, 0.9))
    PQA, PQB = [PA.pt(*p) for p in m['poly_a']], [PB.pt(*p) for p in m['poly_b']]
    poly_outline(f, PQA, BLUE, 6, kp, kp)
    poly_outline(f, PQB, CORAL, 6, kp, kp)
    ka = seg(t, kq + 0.6, 0.4)
    ca = (sum(p[0] for p in PQA) / len(PQA), sum(p[1] for p in PQA) / len(PQA))
    cb = (sum(p[0] for p in PQB) / len(PQB), sum(p[1] for p in PQB) / len(PQB))
    callout(f, '源区：被抄走的那一块', ca[0], ca[1], 430, 152, ka, BLUE)
    callout(f, '重复区：贴进新图的那一块', cb[0], cb[1], 1500, 152, ka, CORAL)


def step4(f, sc, t):
    tabs(f, [1] * 4, 3)
    z = ease_in_out(seg(t, C(sc, 1, '叠在一起'), 0.7)) * (1 - ease_in_out(seg(t, C(sc, 2, '并且'), 0.7)))
    if z > 0.004:
        WA, B = warped_a(), A(FIG8)
        box = (70, 46, 375, 310)
        S = 2.4
        w, h = (box[2] - box[0]) * S, (box[3] - box[1]) * S
        x1, x2, y1 = 198, 990, 212 + (1 - z) * 40
        cl, cr = fit(WA.crop(box), w, h), fit(B.crop(box), w, h)
        panel(f, cl, x1, y1, w, h, z, 16, 0.9)
        panel(f, cr, x2, y1, w, h, z, 16, 0.9)
        blit(f, text_layer('原图上的这一块', 30, MUTED), x1, y1 - 16, z, 'lb')
        blit(f, text_layer('新图里的这一块', 30, MUTED), x2, y1 - 16, z, 'lb')
        ts = C(sc, 1, '一处一处')
        if t >= ts:
            u = ease_in_out(seg(t, ts, 2.6))
            sy_ = y1 + u * h
            kl = min(seg(t, ts, 0.4), z * 1.0)
            kline = 1 - seg(t, ts + 2.6, 0.35)
            if kline > 0:
                ov = OV(x1, y1, x2 + w, y1 + h, k=1, pad=0)
                for x in (x1, x2):
                    ov.d.rectangle([x, y1, x + w, sy_], fill=(255, 255, 255, 16))
                    ov.d.rectangle([x, sy_ - 1.5, x + w, sy_ + 1.5], fill=(255, 255, 255, int(210 * kline)))
                ov.commit(f, z)
            px, py = 0.40 * (box[2] - box[0]), 0.40 * (box[3] - box[1]) + u * 0.2 * (box[3] - box[1])
            for x in (x1, x2):
                lens(f, WA.crop(box) if x == x1 else B.crop(box), x + 0.40 * w, min(max(sy_, y1 + 96), y1 + h - 96), px, py, 86, 2.0, kl)
        tm = C(sc, 2, '真的像')
        km = seg(t, tm, 0.9)
        if km > 0:
            c = chip('纹路相似度 %.3f' % (0.999 * ease_out(km)), 44, (14, 40, 30), OK + (255,), None, 'b', 30, 16, 22)
            blit(f, c, 960, 896, z * seg(t, tm, 0.25), 'cc')
            ks = pop(t, C(sc, 2, '才下结论'), 0.4)
            if ks > 0:
                sblit(f, _stamp('实锤', OK), x2 + w - 10, y1 + 40, ks, z * min(1, ks), 'rt')
    if z < 0.996:
        far = background().copy()
        step4_far(far, sc, t)
        f.paste(far, (0, 0), Image.new('L', (W, H), int(255 * (1 - z))))


# ---------- 三种结论 ----------
def verdict(f, sc, t):
    headline(f, '三种结论', '队形、像素两道关，只给三种结论', 0.1, t)
    cards = [('实锤', OK, '队形和像素都对上', '判定复制，框出抄了哪一块', C(sc, 0, '实')),
             ('可疑', WARN, '队形对得上，像素不太像', '不下结论，交给人复核', C(sc, 0, '可疑')),
             ('排除', CORAL, '队形或像素对不上', '不算复制，不冤枉', C(sc, 0, '排除'))]
    for i, (name, col, d1, d2, tc) in enumerate(cards):
        kk = pop(t, tc - 0.05, 0.45)
        if kk <= 0:
            continue
        x, y, w, h = 120 + i * 580, 292 + (1 - min(kk, 1)) * 36, 520, 340
        blit(f, rrect(w, h, 26, (30, 38, 54, 255), col + (210,), 3), x, y, min(1, kk * 1.2))
        blit(f, text_layer(name, 80, col, 'b'), x + 44, y + 38, min(1, kk))
        blit(f, text_layer(d1, 36, TEXT, 'b'), x + 44, y + 154, min(1, kk))
        blit(f, text_layer(d2, 30, MUTED), x + 44, y + 212, min(1, kk))
    kk = pop(t, C(sc, 1, '冤枉') - 0.15, 0.45)
    if kk > 0:
        c = chip('评测：28 组长得像但不是抄的图，0 组被冤枉（本机 93 例评测集）', 32, TEXT, (18, 22, 30, 235), OK + (255,), 'b', 28, 16, 20, 3)
        sblit(f, c, 960, 724, kk, min(1, kk * 1.3), 'cc')


# ---------- 不怕洗图 ----------
CASES = [('mirror', False, '水平翻转', (1, '水平')), ('rotate', False, '旋转 90°', (1, '旋转')),
         ('scale', False, '缩放 + 压缩', (1, '缩小')), ('recolor', True, '通道换色', (1, '换')), ('crop', False, '局部贴图', (2, '只贴'))]
_CASE = {}


def case_geo(i):
    if i not in _CASE:
        key, swap, _, _ = CASES[i]
        m = MATCH[key]
        ia, ib = A(m['a']), A(m['b'])
        if swap:
            ia, ib = ib, ia
        s = min(700 / ia.size[0], 500 / ia.size[1], 700 / ib.size[0], 500 / ib.size[1])
        PA = Placed(ia, 500 - ia.size[0] * s / 2, 545 - ia.size[1] * s / 2, ia.size[0] * s)
        PB = Placed(ib, 1420 - ib.size[0] * s / 2, 545 - ib.size[1] * s / 2, ib.size[0] * s)
        _CASE[i] = (m, PA, PB)
    return _CASE[i]


def draw_case(f, i, dt, alpha, placeholder=False):
    key, swap, label, _ = CASES[i]
    m, PA, PB = case_geo(i)
    ia, ib = PA.im, PB.im
    t_lines = {'mirror': 0.62, 'rotate': 0.7, 'scale': 0.75, 'recolor': 0.68, 'crop': 0.45}[key]
    g = 0.0 if placeholder else ease_out(seg(dt, t_lines, 0.7))
    segs = pair_segs(m, PA, PB, swap)
    if g > 0:                                   # 连线画在图片下层，中间露出彩色的光带
        lines(f, segs, rainbow(segs), alpha, 2, dots=False, grow=g)
    under = 0.93 if g > 0 else 1.0              # 有连线时图片略透明
    aB = alpha * under
    pa = 1.0 if placeholder else ease_out(seg(dt, 0, 0.3))
    PA.draw(f, alpha * pa * under)
    if placeholder:                             # 还没说到它：先淡淡地放着
        PB.draw(f, alpha * 0.22)
        blit(f, chip('处理过的图', 34, MUTED, (18, 22, 30, 200), None, padx=24, pady=12), 1420, 545, alpha, 'cc')
    elif key == 'mirror':                       # 水平翻转过来
        sx = lerp(1, -1, ease_in_out(seg(dt, 0, 0.55)))
        bw = max(2, int(round(PB.w * abs(sx))))
        imgB = fit(ia, bw, PB.h)
        imgB = ImageOps.mirror(imgB) if sx < 0 else imgB
        panel(f, imgB, 1420 - bw / 2, PB.y, bw, PB.h, aB, 14, 0.8)
    elif key == 'rotate':                       # 转 90°
        th = 90 * ease_in_out(seg(dt, 0, 0.6))
        rot = ia.rotate(-th, expand=True, resample=Image.BICUBIC, fillcolor=BG) if th > 0.5 else ia
        rw, rh = rot.size[0] * PA.s, rot.size[1] * PA.s
        panel(f, rot, 1420 - rw / 2, 545 - rh / 2, rw, rh, aB, 14, 0.8)
    elif key == 'scale':                        # 缩到 70% 再压缩
        q = lerp(1, PB.w / PA.w, ease_in_out(seg(dt, 0, 0.6)))
        panel(f, ia, PB.x, PB.y, PA.w * q, PA.h * q, aB, 10, 0.8)
        if dt > 0.5:
            PB.draw(f, aB * seg(dt, 0.5, 0.25), 10, 0)
    elif key == 'recolor':                      # 换色：直接淡入
        panel(f, ia, PB.x, PB.y, PB.w, PB.h, aB, 14, 0.8)
        PB.draw(f, aB * seg(dt, 0, 0.6), 14, 0)
    else:
        PB.draw(f, aB * seg(dt, 0, 0.4))
    if g > 0:
        points(f, [s_[0] for s_ in segs] + [s_[1] for s_ in segs], 2.8, DOT, alpha * ease_out(seg(dt, t_lines, 0.5)))
    ks = seg(dt, t_lines + 0.25, 0.2)
    if ks > 0:
        c = chip('内点 %s · NCC %.3f' % (format(m['inliers'], ','), m['ncc']), 34, TEXT, (18, 22, 30, 238), OK + (255,), 'b', 26, 13, 18, 3)
        blit(f, c, 960, 862, alpha * ks, 'cc')


def robust(f, sc, t):
    headline(f, '不怕洗图', '处理过的图，也认得出', 0.1, t)
    cues = [C(sc, *c[3]) for c in CASES]
    idx = max([i for i, c in enumerate(cues) if t >= c] or [0])
    names = [c[2] for c in CASES]
    layers = [chip(n, 30, TEXT if i == idx else MUTED, BLUE + (255,) if i == idx else (255, 255, 255, 14), None if i == idx else (255, 255, 255, 46), 'b' if i == idx else 'r', 22, 11, 18) for i, n in enumerate(names)]
    gap = 14
    x = (W - sum(l.size[0] for l in layers) - gap * 4) / 2
    for i, l in enumerate(layers):
        blit(f, l, x, 190, 1 if t >= cues[i] else 0.55)
        x += l.size[0] + gap
    k_in = seg(t, cues[idx], 0.3)
    draw_case(f, idx, t - cues[idx], k_in if idx else seg(t, 0.2, 0.4), placeholder=(idx == 0 and t < cues[0]))
    if idx and k_in < 1:
        draw_case(f, idx - 1, t - cues[idx - 1], 1 - k_in)
    kk = pop(t, C(sc, 1, '都'), 0.4)
    if kk > 0 and idx == 3:
        blit(f, chip('都认得出', 44, (14, 40, 30), OK + (255,), None, 'b', 30, 14, 22), 1420, 256, min(kk, 1), 'cc')


# ---------- 界面镜头工具 ----------
def hl(f, cam, srect, color, alpha=1.0, k=1.0, width=5):
    cx, cy, z = cam
    x0, y0 = to_screen(cx, cy, z, srect[0], srect[1])
    x1, y1 = to_screen(cx, cy, z, srect[2], srect[3])
    rect_stroke(f, x0, y0, x1, y1, color, alpha, max(2, int(width * z)), 10 * z, k)


def tgt(cam, x, y):
    return to_screen(cam[0], cam[1], cam[2], x, y)


def _rect(cam, srect):
    a, b = tgt(cam, *srect[:2]), tgt(cam, *srect[2:])
    return a[0], a[1], b[0], b[1]


@lru_cache(maxsize=1)
def _folder():
    im = rrect(372, 64, 14, (30, 38, 54, 250), WARN + (200,), 2).copy()
    k = 4
    ic = Image.new('RGBA', (44 * k, 34 * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(ic)
    d.rounded_rectangle([2 * k, 8 * k, 42 * k, 33 * k], radius=4 * k, fill=WARN + (255,))
    d.polygon([(2 * k, 8 * k), (2 * k, 4 * k), (14 * k, 4 * k), (18 * k, 8 * k)], fill=WARN + (255,))
    im.alpha_composite(ic.resize((44, 34), Image.LANCZOS), (16, 15))
    im.alpha_composite(text_layer('文件夹（图片 + PDF / PPT）', 28, TEXT), (70, 14))
    return im


# ---------- 界面：批量分析 ----------
def ui_batch(f, sc, t):
    E, P, R = A('ui_empty.png'), A('ui_progress_a.png'), A('ui_batch_similar.png')
    t1, t_drop = 2.55, 5.95
    t_click = C(sc, 1, '点一下') + 0.62
    t_prog, t_res = t_click + 0.18, 9.05
    end = sc['end'] - sc['start']
    cam = None
    if t < t_prog:
        cam = cam_track(t, [(0, 1480, 940, 0.575), (t1, 1480, 940, 0.60), (t1 + 0.6, 1300, 620, 0.95),
                            (C(sc, 1, '点一下'), 1300, 620, 0.95), (C(sc, 1, '点一下') + 0.5, 1949, 620, 0.95)])
        camera(f, E, *cam)
        kh = seg(t, t_drop, 0.25) * (1 - seg(t, t_prog - 0.3, 0.25))
        hl(f, cam, (1230, 450, 2260, 650), BLUE, kh, ease_out(kh), 4)
    elif t < t_res:
        k = seg(t, t_prog, 0.35)
        cam = cam_track(t, [(t_prog, 1949, 620, 0.95), (t_prog + 0.7, 1483, 832, 0.66), (t_res, 1483, 832, 0.66)])
        camera(f, E, 1949, 620, 0.95, 1 - k)
        camera(f, P, *cam, k)
        mask_path(f, cam, PATH_RECT_PROG)
        p = ease_in_out(seg(t, t_prog + 0.35, 1.5))
        x0, y0 = tgt(cam, 32, 112)
        x1, y1 = tgt(cam, 2924, 126)
        ov = OV(x0, y0, x1, y1, k=1, pad=0)
        ov.d.rectangle([x0, y0, x1, y1], fill=(34, 40, 54, 255))
        n = 12
        for j in range(n):                      # 蓝→绿渐变的进度条
            if p * n > j:
                xa, xb = lerp(x0, x1, j / n), lerp(x0, x1, min(j + 1, p * n) / n)
                ov.d.rectangle([xa, y0, xb, y1], fill=tuple(int(lerp(BLUE[c], OK[c], j / (n - 1))) for c in range(3)) + (255,))
        ov.commit(f, k)
    else:
        k = seg(t, t_res, 0.4)
        cam = cam_track(t, [(t_res, 1480, 980, 0.60), (end, 1480, 960, 0.652)])
        camera(f, P, 1483, 832, 0.66, 1 - k)
        camera(f, R, *cam, k)
        mask_path(f, cam)
        ka = seg(t, C(sc, 1, '两两'), 0.35)
        hl(f, cam, (566, 190, 740, 242), BLUE, ka, ease_out(ka), 5)
        callout(f, '19 张图两两比对的结果', *tgt(cam, 653, 216), 250, 330, ka, BLUE, 30)
        kb = seg(t, C(sc, 1, '比对'), 0.35)
        callout(f, '每张卡片：两边的缩略图 + 来源文件', *tgt(cam, 2530, 830), 1300, 232, kb, WARN, 30)
    # 光标：拖文件夹 → 点"开始检测"（位置都写成源图坐标，随镜头走）
    t_drag0 = C(sc, 1, '文件夹')
    t_go = C(sc, 1, '点一下')
    kc = seg(t, 3.2, 0.3) * (1 - seg(t, t_prog, 0.25))
    if kc > 0 and t < t_prog + 0.01 and cam:
        if t < t_drop:
            kd = ease_in_out(seg(t, t_drag0, t_drop - t_drag0))
            x, y = tgt(cam, lerp(2142, 1738, kd), lerp(1041, 490, kd))
            if t >= t_drag0 - 0.3:
                blit(f, _folder(), x + 22, y - 76, min(seg(t, t_drag0 - 0.3, 0.25), 1) * kc)
        else:
            km = ease_in_out(seg(t, t_go, 0.5))
            x, y = tgt(cam, lerp(1738, 2842, km), lerp(490, 148, km))
        ripple(f, x + 6, y + 4, seg(t, t_click, 0.5))
        ripple(f, *tgt(cam, 1744, 494), seg(t, t_drop, 0.5))
        cursor(f, x, y, kc)


# ---------- 界面：结果与叠加视图 ----------
PATH_RECT = (404, 126, 1104, 176)             # 工具栏里的来源路径（带本机用户名，视频里遮掉）
PATH_RECT_PROG = (400, 214, 1110, 272)        # 检测进行中：工具栏整体下移后的路径位置


def mask_path(f, cam, rect=PATH_RECT, label=r'…\demo_batch'):
    x0, y0 = tgt(cam, *rect[:2])
    x1, y1 = tgt(cam, *rect[2:])
    if x1 < 0 or x0 > W or y1 < 0 or y0 > H or x1 - x0 < 6 or y1 - y0 < 6:
        return
    z = cam[2]
    blit(f, rrect(int(x1 - x0), int(y1 - y0), max(2, int(6 * z)), (20, 24, 34, 255)), x0, y0, 1)
    blit(f, text_layer(label, max(8, int(26 * z)), (122, 136, 164)), x0 + 16 * z, (y0 + y1) / 2, 1, 'lc')


def ui_detail(f, sc, t):
    R, S, D = A('ui_batch_similar.png'), A('ui_batch_similar_scrolled.png'), A('ui_detail_crop.png')
    card = (2139, 798, 2908, 1310)             # "p1_img0 ⟷ Fig8_局部复用_裁剪拼图.png" 这张卡片
    t_scroll = C(sc, 0, '卡片')
    t_zoom, t_click, t_d = C(sc, 1, '点开'), C(sc, 1, '点开') + 0.9, C(sc, 1, '点开') + 1.1
    t_side, t_eye = C(sc, 1, '并排'), C(sc, 1, '一眼')
    ks_ = seg(t, t_scroll, 0.35)
    camR = cam_track(t, [(0, 1480, 900, 0.66), (t_scroll, 1480, 1060, 0.66), (t_scroll + 0.45, 1480, 1000, 0.66), (t_zoom, 1480, 1000, 0.66), (t_zoom + 0.6, 2000, 1054, 1.0)])
    camD = cam_track(t, [(t_d, 1480, 860, 0.66), (t_side, 1480, 860, 0.66), (t_side + 0.8, 1480, 850, 0.70), (t_eye, 1480, 850, 0.70), (t_eye + 0.9, 1160, 790, 0.86)])
    k = seg(t, t_d, 0.4)
    if k < 1:                                  # 结果列表：先下滑，再推近到那张卡片
        camera(f, R, *camR, (1 - ks_) * (1 - k))
        camera(f, S, *camR, ks_ * (1 - k))
        mask_path(f, camR)
        kh = seg(t, t_scroll + 0.35, 0.3)
        hl(f, camR, card, BLUE, kh * (1 - k) * (1 - seg(t, t_click, 0.3)), ease_out(kh), 5)
    if k > 0:                                  # 叠加视图
        camera(f, D, *camD, k)
        ka = seg(t, t_side + 0.25, 0.35)
        callout(f, '内点 1066 · NCC 1.0 · 双闸通过', *tgt(camD, 1900, 100), 1330, 150, ka, OK, 28)
        kb = seg(t, C(sc, 1, '画'), 0.35)
        callout(f, '源区：被抄走的那一块', *tgt(camD, 300, 813), 360, 830, kb, BLUE, 30)
        callout(f, '重复区：贴进新图的那一块', *tgt(camD, 2023, 760), 1440, 820, kb, CORAL, 30)
    kcur = seg(t, t_zoom - 0.15, 0.25) * (1 - seg(t, t_click + 0.3, 0.25))
    if kcur > 0:
        c = tgt(camR, 2523, 1054)
        c0 = tgt(camR, 2400, 1500)              # 从卡片下方滑上来
        km = ease_in_out(seg(t, t_zoom + 0.1, 0.75))
        x, y = lerp(c0[0], c[0], km), lerp(c0[1], c[1], km)
        ripple(f, x + 6, y + 4, seg(t, t_click, 0.5))
        cursor(f, x, y, kcur)


# ---------- 界面：取证标记 ----------
def ui_forensic(f, sc, t):
    F = A('ui_forensic_tall.png')
    t1, t2 = C(sc, 0, '反复'), C(sc, 0, '编辑')
    t3 = C(sc, 1, '不是')
    cam = cam_track(t, [(0, 1480, 935, 0.58), (t1 - 0.3, 1480, 900, 0.60), (t1 + 0.5, 1500, 1300, 0.72), (t2 - 0.2, 1500, 1300, 0.72), (t2 + 0.45, 1500, 760, 0.80)])
    camera(f, F, *cam)
    mask_path(f, cam)
    ka = seg(t, t1 + 0.5, 0.35) * (1 - seg(t, t2 - 0.3, 0.3))
    hl(f, cam, (574, 1336, 827, 1502), WARN, ka, ease_out(ka), 4)
    callout(f, 'ELA 误差图：反复压缩留下的痕迹', *tgt(cam, 840, 1420), 1240, 790, ka, WARN, 30)
    kb = seg(t, t2 + 0.45, 0.35) * (1 - seg(t, t3 - 0.1, 0.3))
    callout(f, '元数据里的软件标记', *tgt(cam, 900, 505), 1000, 700, kb, WARN, 30)
    kc = seg(t, t3, 0.4)
    if kc > 0:
        fade_black(f, 0.66 * kc)
        blit(f, text_layer('线索，不是结论', 96, TEXT, 'b'), 960, 360, kc, 'ct')
        blit(f, text_layer('取证标记只提示可疑，最后要人来复核', 44, MUTED), 960, 500, kc, 'ct')
        blit(f, chip('AI 生成 / 编辑拼接 / 元数据异常', 32, TEXT, (30, 38, 54, 255), WARN + (255,), 'b', 28, 15, 20, 3), 960, 640, kc, 'cc')


# ---------- 界面：特征库 ----------
def ui_library(f, sc, t):
    L0, LQ, L1 = A('ui_library_search_empty.png'), A('ui_library_query_ready.png'), A('ui_library_query_scaled.png')
    srcs = [(22, 420, 554, 624), (22, 638, 554, 844), (22, 856, 554, 1062), (22, 1074, 554, 1278)]
    t_in, t_q, t_go, t_hit, t_file = (C(sc, 1, '存进去') - 1.25, C(sc, 1, '以后'), C(sc, 1, '查') + 0.05,
                                      C(sc, 1, '最像'), C(sc, 1, '出自'))
    t_res = t_go - 0.45
    end = sc['end'] - sc['start']
    cam = cam_track(t, [(0, 1480, 940, 0.575), (t_in - 0.3, 1480, 940, 0.60), (t_in + 0.35, 1067, 748, 0.90), (t_q, 1067, 748, 0.90),
                        (t_q + 0.6, 1483, 832, 0.65), (t_res, 1483, 832, 0.65), (t_res + 0.5, 1483, 960, 0.65), (t_hit, 1483, 960, 0.65),
                        (t_hit + 0.6, 1000, 740, 1.0), (t_file, 1000, 740, 1.0), (t_file + 0.6, 1000, 1292, 1.0), (end, 1000, 1292, 1.0)])
    k, kr = seg(t, t_q, 0.4), seg(t, t_go, 0.4)      # 选中查询图 / 点"检索"之后结果才出现
    camera(f, L0, *cam, 1 - k)
    camera(f, LQ, *cam, k * (1 - kr))
    camera(f, L1, *cam, kr)
    mask_path(f, cam, (106, 122, 482, 170), r'…\cc_lib')
    kt = seg(t, C(sc, 0, '一种'), 0.35) * (1 - seg(t, t_in - 0.35, 0.3))
    hl(f, cam, (576, 22, 706, 76), BLUE, kt, ease_out(kt), 4)
    callout(f, '换到「特征库」页签', *tgt(cam, 641, 49), 900, 150, kt, BLUE, 30)
    for i, r in enumerate(srcs):                  # 四个来源依次亮起
        ki = ease_out(seg(t, t_in + 0.25 + i * 0.28, 0.3)) * (1 - seg(t, t_q - 0.1, 0.25))
        hl(f, cam, r, BLUE, ki, ki, 4)
    ks = seg(t, C(sc, 1, '存进去'), 0.35) * (1 - seg(t, t_q - 0.1, 0.25))
    callout(f, '已入库：4 个来源 · 15 张图', *tgt(cam, 170, 200), 760, 150, ks, OK, 30)
    kq = seg(t, C(sc, 1, '一张图'), 0.35) * (1 - seg(t, t_go + 0.5, 0.3))
    hl(f, cam, (600, 196, 1290, 282), BLUE, kq, ease_out(kq), 4)
    callout(f, '选它当查询图', *tgt(cam, 920, 282), 560, 330, kq, BLUE, 30)
    card1, card2 = (610, 462, 1365, 1010), (610, 1018, 1365, 1566)
    if t >= t_hit:
        kf = seg(t, t_hit + 0.4, 0.3) * (1 - seg(t, t_file, 0.3))
        focus(f, _rect(cam, card1), 0.5 * kf)
        hl(f, cam, card1, OK, kf, 1, 5)
        callout(f, '最像的几张，按相似度排好', *tgt(cam, 760, 922), 1560, 300, kf, OK, 30)
    if t >= t_file:
        kf = seg(t, t_file + 0.4, 0.3)
        focus(f, _rect(cam, card2), 0.5 * kf)
        hl(f, cam, card2, OK, kf, 1, 5)
        callout(f, '来自哪个来源、哪个文件', *tgt(cam, 780, 1402), 1560, 760, kf, OK, 30)
    kcur = seg(t, t_q + 0.8, 0.25) * (1 - seg(t, t_go + 0.9, 0.3))
    if kcur > 0:                                 # 光标从查询图移到"检索"
        km = ease_in_out(seg(t, t_q + 1.0, 0.8))
        x, y = tgt(cam, lerp(920, 2850, km), lerp(300, 240, km))
        ripple(f, x + 6, y + 4, seg(t, t_go, 0.5))
        cursor(f, x, y, kcur)


# ---------- 性能与平台 ----------
@lru_cache(maxsize=64)
def mixed(parts, size, color):
    """中西文混排的一行字：parts = [(文字, 字重), ...]，等宽字体只用于西文。"""
    layers = [text_layer(txt, size, color, wgt) for txt, wgt in parts]
    im = Image.new('RGBA', (sum(l.size[0] for l in layers) - 16 * (len(layers) - 1), max(l.size[1] for l in layers)), (0, 0, 0, 0))
    x = 0
    for l in layers:
        im.alpha_composite(l, (x, 0))
        x += l.size[0] - 16
    return im


def stat_tile(f, x, t, t0, label, sub, k_num):
    k = ease_out(seg(t, t0, 0.5))
    blit(f, rrect(820, 300, 26, (30, 38, 54, 255), (255, 255, 255, 40), 2), x, 248 + (1 - k) * 30, k)
    blit(f, text_layer(label, 34, MUTED), x + 44, 284, k)
    blit(f, text_layer('≈ 0', 108, TEXT, 'b'), x + 40, 336, k * 0.22)
    blit(f, text_layer(sub, 28, MUTED), x + 44, 486, k)
    ov = OV(x + 44, 462, x + 776, 470, k=1, pad=0)
    ov.d.rectangle([x + 44, 462, x + 776, 470], fill=(255, 255, 255, 26))
    ov.d.rectangle([x + 44, 462, x + 44 + 732 * ease_out(k_num), 470], fill=BLUE + (255,))
    ov.commit(f, k)


def perf(f, sc, t):
    headline(f, '跑得动', '速度与平台', 0.1, t)
    t1, t2 = C(sc, 0, '一张') + 0.1, C(sc, 0, '十八') - 0.1
    for x, t0, label, unit, n, sub, tc, dur in [(120, 0.25, '一张 32MP 大图', '秒', 40, '实测 37 秒', t1, 1.4),
                                                 (980, 0.4, '18 张图两两比对', '分钟', 3, '实测 3 分 19 秒', t2, 1.2)]:
        kn = seg(t, tc, dur)
        stat_tile(f, x, t, t0, label, sub, kn)
        if kn > 0:
            blit(f, text_layer('≈ %d %s' % (max(1, round(n * ease_out(kn))), unit), 108, TEXT, 'b'), x + 40, 336, 1)
    for i, (name, mk) in enumerate([('Windows 桌面版', 'Windows'), ('macOS 桌面版', 'Mac'), ('命令行 / 批处理', '命令行')]):
        kk = pop(t, C(sc, 1, mk), 0.4)
        if kk > 0:
            blit(f, chip(name, 36, TEXT, (30, 38, 54, 255), BLUE + (255,), 'b', 30, 16, 22, 3), 120 + i * 450, 628, min(kk, 1))
    kc = seg(t, C(sc, 1, '命令行'), 1.3)
    if kc > 0:
        k0 = ease_out(seg(t, C(sc, 1, '命令行') - 0.1, 0.4))
        blit(f, rrect(1680, 128, 20, (12, 15, 22, 255), (255, 255, 255, 40), 2), 120, 770, k0)
        parts = [('copycatch_engine.py --input ', 'm'), ('图库目录', 'r'), (' --outdir ', 'm'), ('结果目录', 'r')]
        shown, rest = [], int(len(''.join(p[0] for p in parts)) * kc)
        for txt, wgt in parts:
            if rest <= 0:
                break
            shown.append((txt[:rest], wgt))
            rest -= len(txt)
        if shown:
            blit(f, mixed(tuple(shown), 36, (150, 214, 255)), 164, 812, k0)


SCENES = {'intro': intro, 'problem': problem, 'step1': step1, 'step2': step2, 'step3': step3, 'step4': step4,
          'verdict': verdict, 'robust': robust, 'ui_batch': ui_batch, 'ui_detail': ui_detail, 'ui_forensic': ui_forensic,
          'ui_library': ui_library, 'perf': perf, 'outro': outro}
UI_SCENES = {'ui_batch', 'ui_detail', 'ui_forensic', 'ui_library'}
DEMO_SCENES = {'problem', 'step1', 'step2', 'step3', 'step4', 'robust'} | UI_SCENES
NO_SUB = {'outro'}
