# -*- coding: utf-8 -*-
"""逐帧渲染驱动。全量渲染按场景多进程并行；预览可只渲染某个场景的几帧。

  python render.py                          全量渲染到工作目录 frames/（JPEG 序列）
  python render.py scene ui_batch,ui_library  只重渲指定场景（不清其它帧）
  python render.py preview <场景> 1.2,3.4    生成缩略图拼版 工作目录/preview_<场景>.png
  python render.py frame <场景> <秒> [输出]   渲染一帧全分辨率
"""
import math
import multiprocessing
import os
import sys
import time

from PIL import Image, ImageDraw

import scenes
import timeline
from common import FPS, H, W, WORK
from shapes import fade_black
from vis import bottom_shade, font, subtitle, background

FRAMES = os.path.join(WORK, 'frames')
FADE_IN, FADE_OUT = 0.4, 0.8


def subs(sc):
    """场景内所有短语展平为 (文字, 起, 止)，字幕比语音早 0.08 秒出现。"""
    if '_subs' not in sc:
        flat = [(p[0].rstrip('，；：。！？、 '), p[1]) for s in sc['sents'] for p in s['phrases']]
        sc['_subs'] = [(text, ta - 0.08, (flat[i + 1][1] if i + 1 < len(flat) else sc['end']) - 0.08)
                       for i, (text, ta) in enumerate(flat)]
    return sc['_subs']


DRIFT_Z = 0.025   # 非界面场景：整段缓慢推近或拉远 2.5%，并轻微横移，画面不会冻住


def drift(f, t, dur, direction):
    k = DRIFT_Z * (t / dur if direction > 0 else 1 - t / dur)
    vw, vh = W / (1 + k), H / (1 + k)
    x0 = min(max((W - vw) / 2 + direction * 14 * (t / dur - 0.5), 0.0), W - vw)
    y0 = (H - vh) / 2
    return f.resize((W, H), Image.BICUBIC, box=(x0, y0, x0 + vw, y0 + vh))


def frame_at(sc, t_abs):
    t = t_abs - sc['start']
    f = background(t_abs)
    scenes.SCENES[sc['id']](f, sc, t)
    sid = sc['id']
    if sid not in scenes.UI_SCENES:
        f = drift(f, t, sc['end'] - sc['start'], 1 if sc['index'] % 2 == 0 else -1)
    if sid in scenes.UI_SCENES:
        bottom_shade(f)
    if sid in scenes.DEMO_SCENES:
        scenes.demo_tag(f)
    if sid not in scenes.NO_SUB:
        for text, ta, tb in subs(sc):
            if ta <= t_abs < tb:
                subtitle(f, text, min(1.0, (t_abs - ta) / 0.12))
                break
    g = min(1.0, t_abs / FADE_IN, (sc['_total'] - t_abs) / FADE_OUT)
    if g < 1:
        fade_black(f, 1 - max(g, 0.0))
    return f


def _render_scene(sc):
    import cv2
    cv2.setNumThreads(1)
    a, b = timeline.frames(sc)
    for fi in range(a, b):
        frame_at(sc, fi / FPS).save(os.path.join(FRAMES, 'f%05d.jpg' % fi), quality=95, subsampling=0)
    return sc['id'], b - a


def _scene(sid):
    all_ = timeline.load()
    sc = [s for s in all_ if s['id'] == sid][0]
    sc['_total'] = all_[-1]['end']
    return sc


def main(only=None):
    """全量渲染；only 给出场景 id 列表时只重渲这些场景（不清其它帧）。"""
    all_ = timeline.load()
    for s in all_:
        s['_total'] = all_[-1]['end']
    os.makedirs(FRAMES, exist_ok=True)
    if not only:
        for old in os.listdir(FRAMES):
            os.remove(os.path.join(FRAMES, old))
    todo = [s for s in all_ if not only or s['id'] in only]
    t0 = time.time()
    done = 0
    with multiprocessing.Pool(min(len(todo), 14)) as pool:
        for sid, n in pool.imap_unordered(_render_scene, todo):
            done += n
            print('%-11s %4d 帧  累计 %d  %.0fs' % (sid, n, done, time.time() - t0), flush=True)
    print('frames:', done, 'in %.0fs' % (time.time() - t0), '->', FRAMES)


def preview(sid, times):
    sc = _scene(sid)
    thumbs = []
    for tt in times:
        im = frame_at(sc, sc['start'] + tt).resize((960, 540), Image.LANCZOS)
        ImageDraw.Draw(im).text((10, 8), '%s  t=%.2fs' % (sid, tt), font=font(24, 'b'), fill=(255, 220, 90))
        thumbs.append(im)
    cols = 2
    rows = math.ceil(len(thumbs) / cols)
    sheet = Image.new('RGB', (cols * 960, rows * 540))
    for i, im in enumerate(thumbs):
        sheet.paste(im, ((i % cols) * 960, (i // cols) * 540))
    out = os.path.join(WORK, 'preview_%s.png' % sid)
    sheet.save(out)
    print(out)


if __name__ == '__main__':
    if len(sys.argv) >= 4 and sys.argv[1] == 'preview':
        preview(sys.argv[2], [float(x) for x in sys.argv[3].split(',')])
    elif len(sys.argv) >= 4 and sys.argv[1] == 'frame':
        sc = _scene(sys.argv[2])
        out = sys.argv[4] if len(sys.argv) > 4 else os.path.join(WORK, 'frame_%s.png' % sys.argv[2])
        t0 = time.time()
        frame_at(sc, sc['start'] + float(sys.argv[3])).save(out)
        print(out, '%.0f ms' % ((time.time() - t0) * 1000))
    elif len(sys.argv) >= 3 and sys.argv[1] == 'scene':         # 只重渲指定场景，不清其它帧
        main(set(sys.argv[2].split(',')))
    else:
        main()
