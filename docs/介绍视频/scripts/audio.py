# -*- coding: utf-8 -*-
"""音轨合成。旁白按时间线拼到 48 kHz 立体声轨上；配乐是用正弦波现场合成的柔和铺底
（本机没有可用音源，也不联网下载），旁白出现时自动压低（闪避）。输出：
  工作目录/mix.wav            配音版：旁白 + 配乐
  工作目录/mix_novoice.wav    无配音版：仅配乐（配字幕看）
  工作目录/audio_onsets.json  每句旁白的实际起声时刻（质检时和画面对照用）
  python audio.py
"""
import io
import json
import os
import wave

import numpy as np
from scipy.ndimage import maximum_filter1d, uniform_filter1d
from scipy.signal import resample_poly

import timeline
from common import FPS, WORK
from tts import read_wav

SR = 48000
CHORD_DUR, XFADE = 9.0, 3.0                      # 每个和弦的时长 / 相邻和弦交叉淡化（秒）
CHORDS = [                                       # D 大调，各声部 MIDI 音高；温暖、不抢戏
    (50, 57, 61, 66),                            # Dmaj7
    (47, 57, 62, 66),                            # Bm7
    (43, 50, 54, 59),                            # Gmaj7
    (45, 52, 57, 61),                            # A
]
MUSIC_RMS = 10 ** (-29 / 20)                     # 配乐整体响度（RMS）
NOVOICE_RMS = 10 ** (-25 / 20)                   # 无配音版配乐略响
DUCK = 0.62                                      # 旁白出现时配乐压低的比例（约 -8 dB）
DRIVE = 10 ** (3.5 / 20)                         # 旁白先提升 3.5 dB 再平滑限幅，整体更响、不失真


def midi(m):
    return 440.0 * 2 ** ((m - 69) / 12)


def total_samples(scenes):
    return int(round(scenes[-1]['end'] * FPS)) * SR // FPS


def narration_track(scenes, n):
    """所有句子按 t0 摆到位；返回 (单声道轨, [{id, t0, onset}])。"""
    track = np.zeros(n, np.float32)
    onsets = []
    for sc in scenes:
        for i, s in enumerate(sc['sents']):
            k = 's%02d_%d' % (sc['index'], i)
            x, sr = read_wav(os.path.join(WORK, 'tts', k + '.trim.wav'))
            x = resample_poly(x, SR, sr).astype(np.float32)
            pos = int(round(s['t0'] * SR))
            end = min(n, pos + len(x))
            track[pos:end] += x[:end - pos]
            voiced = np.flatnonzero(np.abs(x) > 0.02)
            onsets.append(dict(id=k, scene=sc['id'], t0=s['t0'],
                               onset=round(s['t0'] + (voiced[0] / SR if len(voiced) else 0), 4)))
    return track, onsets


def music(n, seed=3):
    """铺底配乐：每个和弦一组正弦声部，左右声部轻微失谐做出宽度，叠一个低八度的根音。"""
    L = np.zeros(n, np.float64)
    R = np.zeros(n, np.float64)
    seg = int((CHORD_DUR + XFADE) * SR)
    t = np.arange(seg) / SR
    ramp = np.sin(np.linspace(0, np.pi / 2, int(XFADE * SR)))            # 等功率交叉淡化
    for ci, start in enumerate(range(0, n, int(CHORD_DUR * SR))):
        k = min(seg, n - start)                                          # 最后一个和弦可能被总时长截短
        env = np.ones(seg)
        env[:len(ramp)] = ramp
        env[-len(ramp):] = np.cos(np.linspace(0, np.pi / 2, len(ramp)))
        env *= 0.9 + 0.1 * np.sin(2 * np.pi * 0.05 * t + ci)              # 很慢的呼吸
        rng = np.random.default_rng(seed * 1000 + ci)
        for vi, m in enumerate(CHORDS[ci % len(CHORDS)]):
            f = midi(m)
            for det, dst in ((-0.0013, L), (0.0013, R)):
                ph = rng.uniform(0, 2 * np.pi, 3)
                ff = f * (1 + det)
                v = (np.sin(2 * np.pi * ff * t + ph[0])
                     + 0.30 * (0.7 + 0.3 * np.sin(2 * np.pi * 0.09 * t + ph[1])) * np.sin(2 * np.pi * 2 * ff * t + ph[1])
                     + 0.08 * np.sin(2 * np.pi * 3 * ff * t + ph[2]))
                dst[start:start + seg] += (env * v * (0.55 if vi == 0 else 0.42))[:k]
        fb = midi(CHORDS[ci % len(CHORDS)][0] - 12)
        b = 0.5 * np.sin(2 * np.pi * fb * t) * env
        L[start:start + seg] += b[:k]
        R[start:start + seg] += b[:k]
    out = np.stack([L, R], 1)
    tt = np.arange(n) / SR
    return out * (1 + 0.12 * np.sin(2 * np.pi * 0.03 * tt))[:, None]


def duck_gain(voice, n):
    """旁白包络 → 配乐增益。先向前扩张再平滑，让配乐在开口前就已压低。"""
    e = np.abs(voice)
    e = uniform_filter1d(e, int(0.03 * SR))
    e = maximum_filter1d(e, int(0.30 * SR))
    e = uniform_filter1d(e, int(0.70 * SR))
    return 1 - DUCK * np.clip(e / 0.012, 0, 1)


def limit(x, ceil=0.85):
    """平滑限幅：按 50 ms 窗口取峰值得到所需增益，再平滑 30 ms，只在个别重音上起作用。"""
    peak = maximum_filter1d(np.abs(x).max(1), int(0.05 * SR))
    need = np.minimum(1.0, ceil / np.maximum(peak, 1e-9))
    g = uniform_filter1d(need, int(0.03 * SR))
    return np.clip(x * g[:, None], -ceil, ceil)


def to_rms(x, rms):
    cur = np.sqrt(np.mean(x.astype(np.float64) ** 2)) or 1.0
    return x * (rms / cur)


def finish(mix, n):
    """峰值归一到 -1 dBFS，首尾淡化，写出 16 位立体声。"""
    peak = np.abs(mix).max() or 1.0
    mix = mix * (10 ** (-1 / 20) / peak)
    fi, fo = int(0.4 * SR), int(2.0 * SR)
    mix[:fi] *= np.linspace(0, 1, fi)[:, None]
    mix[-fo:] *= np.linspace(1, 0, fo)[:, None] ** 1.5
    return (np.clip(mix, -1, 1) * 32767).astype(np.int16)


def write_stereo(path, pcm):
    w = wave.open(path, 'wb')
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(SR)
    w.writeframes(pcm.tobytes())
    w.close()


def main():
    scenes = timeline.load()
    n = total_samples(scenes)
    voice, onsets = narration_track(scenes, n)
    m = to_rms(music(n), MUSIC_RMS)
    g = duck_gain(voice, n)[:, None]
    voice_st = limit(np.stack([voice, voice], 1) * DRIVE)
    write_stereo(os.path.join(WORK, 'mix.wav'), finish(voice_st + m * g, n))
    write_stereo(os.path.join(WORK, 'mix_novoice.wav'), finish(m * (NOVOICE_RMS / MUSIC_RMS), n))
    with io.open(os.path.join(WORK, 'audio_onsets.json'), 'w', encoding='utf-8') as f:
        json.dump(onsets, f, ensure_ascii=False, indent=1)
    rms = lambda x: 20 * np.log10(np.sqrt(np.mean(np.asarray(x, np.float64) ** 2)) or 1e-9)
    print('时长 %.2fs  旁白 RMS %.1f dB  配乐 RMS %.1f dB  闪避区间占比 %.0f%%' % (
        n / SR, rms(voice), rms(m), 100 * np.mean(g < 0.9)))
    on = np.abs(voice) > 0.02
    print('旁白有声段 RMS %.1f dB → 限幅后 %.1f dB，限幅样本占比 %.1f%%' % (
        rms(voice[on]), rms(voice_st[on]), 100 * np.mean(np.abs(voice_st).max(1) >= 0.849)))


if __name__ == '__main__':
    main()
