# -*- coding: utf-8 -*-
"""一键重建介绍视频。
  python build.py                  配音 → 时间线 → 渲染 → 音轨 → 编码 → 质检
  python build.py --from encode    从某一步开始：tts | timeline | render | audio | encode | qa
  python build.py --skip qa        跳过某几步（逗号分隔）
  python build.py clean            删掉工作目录里的帧序列和解码产物（几百 MB，成品已编好之后可以删）
改了什么就从哪一步开始：改旁白 → tts；只改画面 → render；只改配乐 → audio。
"""
import os
import shutil
import subprocess
import sys
import time

import audio
import render
import timeline
import tts
from common import BLENDER, FPS, HERE, OUT_MP4, OUT_MP4_NOVOICE, WORK

STEPS = ['tts', 'timeline', 'render', 'audio', 'encode', 'qa']


def run(name, fn):
    t0 = time.time()
    print('\n==== %s' % name, flush=True)
    fn()
    print('---- %s 完成，%.0f 秒' % (name, time.time() - t0), flush=True)


def encode(mp4, wav):
    n = timeline.frames(timeline.load()[-1])[1]
    if os.path.exists(mp4):
        os.remove(mp4)
    subprocess.run([BLENDER, '-b', '--factory-startup', '--python', os.path.join(HERE, 'encode.py'), '--',
                    mp4, os.path.join(WORK, 'frames'), wav, str(n)], check=True)
    if not os.path.exists(mp4) or os.path.getsize(mp4) < 1e6:
        raise RuntimeError('编码失败，没有生成 ' + mp4)


def clean():
    for d in ('frames', 'qa_ocr'):
        shutil.rmtree(os.path.join(WORK, d), ignore_errors=True)
    for f in os.listdir(WORK):
        if f.startswith(('qa_decoded', 'preview_', 'frame_')):
            os.remove(os.path.join(WORK, f))
    print('已清理', WORK)


def main(argv):
    if argv and argv[0] == 'clean':
        return clean()
    start = STEPS[0]
    skip = set()
    i = 0
    while i < len(argv):
        if argv[i] == '--from':
            start = argv[i + 1]
            i += 2
        elif argv[i] == '--skip':
            skip |= set(argv[i + 1].split(','))
            i += 2
        else:
            raise SystemExit(__doc__)
    todo = STEPS[STEPS.index(start):]
    for step in todo:
        if step in skip:
            continue
        if step == 'tts':
            run('配音合成', lambda: tts.run(WORK))
        elif step == 'timeline':
            run('时间线', lambda: timeline.save(timeline.build()))
        elif step == 'render':
            run('逐帧渲染', render.main)
        elif step == 'audio':
            run('音轨合成', audio.main)
        elif step == 'encode':
            run('编码（Blender）', lambda: [encode(OUT_MP4, os.path.join(WORK, 'mix.wav')),
                                           encode(OUT_MP4_NOVOICE, os.path.join(WORK, 'mix_novoice.wav'))])
        elif step == 'qa':
            import qa
            if qa.main():
                raise SystemExit('质检未通过')
    print('\n成品：\n  %s\n  %s' % (OUT_MP4, OUT_MP4_NOVOICE))


if __name__ == '__main__':
    main(sys.argv[1:])
