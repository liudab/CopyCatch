# -*- coding: utf-8 -*-
"""时间线：由配音时长推出每个场景、每一句、每个短语 / 关键词的起止时刻。画面和音轨都以它为准。"""
import io
import json
import os

import narration
from common import WORK, FPS

LEAD, GAP, TAIL = 0.9, 0.42, 0.9      # 场景起播留白 / 句间停顿 / 场景收尾（秒）
_P = '，；：。！？'


def split_phrases(sub):
    """按标点把一句字幕切成短语，标点留在上一个短语末尾。"""
    out, cur = [], ''
    for ch in sub:
        cur += ch
        if ch in _P:
            out.append(cur.strip())
            cur = ''
    if cur.strip():
        out.append(cur.strip())
    def short(p):                       # 按显示宽度衡量：汉字算 1，西文算 0.55
        return sum(1 if ord(c) > 0x2E7F else 0.55 for c in p.strip(_P + ' ')) < 6.5

    merged = []                         # 太短的短语并进相邻短语（避免字幕一闪而过）
    for p in out:
        if merged and short(merged[-1]):
            merged[-1] += p
        else:
            merged.append(p)
    if len(merged) > 1 and short(merged[-1]):
        last = merged.pop()
        merged[-1] += last
    return merged


def _token_time(tokens, pos, total=0, dur=0.0):
    """说到第 pos 个字（相对句首）的时刻。没有逐词时间（例如换成了真人配音）时按字数比例估计。"""
    if not tokens:
        return dur * pos / max(total, 1)
    best = None
    for tk in tokens:
        if tk[1] <= pos:
            best = tk
        else:
            break
    return (best or tokens[0])[0]


def build():
    with io.open(os.path.join(WORK, 'tts.json'), encoding='utf-8') as f:
        tts = json.load(f)
    t, scenes = 0.0, []
    for si, (sid, title, sents) in enumerate(narration.SCENES):
        start, cur, infos = t, t + LEAD, []
        for i, s in enumerate(sents):
            tt = tts['s%02d_%d' % (si, i)]
            say, toks = s['say'], tt['tokens']
            phrases, off, delta = [], 0, len(say) - len(s['sub'])   # say 与 sub 等长差（只在句首中英写法上不同）
            for p in split_phrases(s['sub']):
                core = p.strip(_P + ' ')
                off = s['sub'].find(core, off)          # 短语在整句里的起点
                pos = off + delta
                if say[pos:pos + 2] != core[:2]:        # 对不上就退化为顺序查找
                    pos = max(say.find(core[:2], off), 0)
                phrases.append([p, round(cur + _token_time(toks, pos, len(say), tt['dur']), 4)])
                off += len(core)
            infos.append(dict(t0=round(cur, 4), dur=tt['dur'], sub=s['sub'], say=say, phrases=phrases,
                              tokens=[[round(cur + tk[0], 4), tk[1], tk[2]] for tk in toks]))
            cur += tt['dur'] + GAP
        end = cur - GAP + TAIL
        scenes.append(dict(id=sid, title=title, index=si, start=round(start, 4), end=round(end, 4), sents=infos))
        t = end
    return scenes


def save(scenes):
    with io.open(os.path.join(WORK, 'timeline.json'), 'w', encoding='utf-8') as f:
        json.dump(scenes, f, ensure_ascii=False)


def load():
    with io.open(os.path.join(WORK, 'timeline.json'), encoding='utf-8') as f:
        return json.load(f)


def cue(sc, si, marker, offset=0.0):
    """场景 sc 第 si 句里，说到 marker 时的绝对时刻（可加偏移）。"""
    s = sc['sents'][si]
    pos = s['say'].find(marker)
    assert pos >= 0, 'marker not found: %r in %r' % (marker, s['say'])
    return _token_time(s['tokens'], pos) + offset


def frames(sc):
    """场景占用的全局帧号 [a, b)。相邻场景共享边界帧，由后一个场景负责。"""
    return int(round(sc['start'] * FPS)), int(round(sc['end'] * FPS))


def fmt(t):
    return '%d:%05.2f' % (int(t // 60), t - int(t // 60) * 60)


if __name__ == '__main__':
    sc = build()
    save(sc)
    for s in sc:
        print('%-11s %s - %s  (%.1fs)' % (s['id'], fmt(s['start']), fmt(s['end']), s['end'] - s['start']))
    print('total %s  frames %d' % (fmt(sc[-1]['end']), frames(sc[-1])[1]))
