# -*- coding: utf-8 -*-
"""PPT 代码 QA：估算文本溢出、文本框重叠、越界与最小字号。
与 lib.js 的 em()/lines()/LH 用同一套字宽规则（CJK = 1 em，拉丁 ≈ 0.53–0.6 em，微软雅黑行高 1.32 em）。
用法: python qa_check.py <deck.pptx>
"""
import sys
from pptx import Presentation

SW, SH = 13.333, 7.5


def em(cp):
    if cp == 32:
        return 0.3
    if cp >= 0x2E80 or 0x2460 <= cp <= 0x24FF or 0xFF00 <= cp <= 0xFFEF:
        return 1
    if 0x2000 <= cp <= 0x2BFF:
        return 1
    if 0x370 <= cp <= 0x4FF:
        return 0.62
    if cp < 0x80:
        ch = chr(cp)
        return 0.6 if ch.isupper() or ch.isdigit() else 0.53 if ch.islower() else 0.3
    return 0.62


def lines(t, fs, lim, bold):
    n, cur = 1, 0.0
    for ch in t:
        a = em(ord(ch)) * fs * (1.05 if bold else 1)
        if cur + a > lim:
            n, cur = n + 1, a
        else:
            cur += a
    return n


def para_fmt(p, default=12):
    for r in p.runs:
        if r.font.size is not None:
            return r.font.size.pt, r.font.name, bool(r.font.bold)
    if p.font.size is not None:
        return p.font.size.pt, p.font.name, bool(p.font.bold)
    return default, p.font.name, bool(p.font.bold)


def need_h(tf, w_in, minsize):
    ml = tf.margin_left.inches if tf.margin_left is not None else 0.1
    mr = tf.margin_right.inches if tf.margin_right is not None else 0.1
    mt = tf.margin_top.inches if tf.margin_top is not None else 0.05
    mb = tf.margin_bottom.inches if tf.margin_bottom is not None else 0.05
    avail = (w_in - ml - mr) * 72 * 0.95
    total, maxlines, single = 0.0, 0, 0
    for p in tf.paragraphs:
        txt = ''.join(r.text for r in p.runs)
        size, fname, bold = para_fmt(p)
        minsize[0] = min(minsize[0], size)
        n = lines(txt, size, avail, bold) if txt else 1
        lh = 1.2 if fname == 'Consolas' else 1.32
        total += n * size * lh + (p.space_after.pt if p.space_after else 0)
        maxlines += n
        single = max(single, n)
    return total / 72 + mt + mb, maxlines


def main(path):
    prs = Presentation(path)
    issues = 0
    for si, slide in enumerate(prs.slides, 1):
        texts, pics, frames = [], 0, []
        for sh in slide.shapes:
            x, y = sh.left / 914400, sh.top / 914400
            w, h = sh.width / 914400, sh.height / 914400
            if x < -0.01 or y < -0.01 or x + w > SW + 0.02 or y + h > SH + 0.01:
                print(f'[S{si:02d}] 越界 {sh.shape_type} ({x:.2f},{y:.2f},{w:.2f},{h:.2f})'); issues += 1
            if sh.shape_type == 13:
                pics += 1
            if getattr(sh, 'has_text_frame', False) and sh.text_frame.text.strip():
                ms = [99]
                nh, nl = need_h(sh.text_frame, w, ms)
                over = nh - h
                if over > 0.04:
                    print(f'[S{si:02d}] 溢出 +{over:.2f}in ({x:.2f},{y:.2f},{w:.2f}x{h:.2f}) {nl}行 {ms[0]:.1f}pt | {sh.text_frame.text[:26]!r}'); issues += 1
                if ms[0] < 12:
                    print(f'[S{si:02d}] 字号 {ms[0]:.1f}pt | {sh.text_frame.text[:26]!r}'); issues += 1
                texts.append((x, y, w, h, sh.text_frame.text[:18].replace('\n', ' ')))
            elif sh.has_table:
                tbl = sh.table
                rh = [r.height / 914400 for r in tbl.rows]
                worst = 0.0
                for ri, r in enumerate(tbl.rows):
                    for ci, c in enumerate(r.cells):
                        ms = [99]
                        cw = tbl.columns[ci].width / 914400
                        nh, _ = need_h(c.text_frame, cw, ms)
                        worst = max(worst, nh - rh[ri])
                        if ms[0] < 12:
                            print(f'[S{si:02d}] 表格字号 {ms[0]:.1f}pt'); issues += 1
                if worst > 0.04:
                    print(f'[S{si:02d}] 表格行高不足 +{worst:.2f}in'); issues += 1
                frames.append((x, y, w, sum(rh), 'table'))
            elif sh.has_chart:
                frames.append((x, y, w, h, 'chart'))
        for a in texts:
            for b in texts:
                if a is b:
                    continue
                ix = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
                iy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
                if ix > 0.03 and iy > 0.03 and a[4] < b[4]:
                    print(f'[S{si:02d}] 文本重叠 ({ix*iy:.2f}sq) {a[4]!r} × {b[4]!r}'); issues += 1
        for a in texts:
            for f in frames:
                ix = min(a[0] + a[2], f[0] + f[2]) - max(a[0], f[0])
                iy = min(a[1] + a[3], f[1] + f[3]) - max(a[1], f[1])
                if ix > 0.05 and iy > 0.05:
                    print(f'[S{si:02d}] 文本压在 {f[4]} 上 ({ix*iy:.2f}sq) {a[4]!r}'); issues += 1
        print(f'S{si:02d}: 文本框 {len(texts)} 图片 {pics} 表/图 {len(frames)}')
    print('问题数:', issues)


if __name__ == '__main__':
    main(sys.argv[1])
