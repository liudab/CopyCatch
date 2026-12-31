# -*- coding: utf-8 -*-
"""配音：逐句调用本机语音合成，裁掉首尾静音、统一音量，并记录逐词时间。"""
import io
import json
import os
import subprocess
import wave

import numpy as np

import narration

SR = 48000           # 输出采样率
T_sr = 16000         # 合成采样率（16 kHz 时逐词时间与音频严格对齐）
LEAD, TAIL = 0.05, 0.14          # 句首 / 句尾保留的静音（秒）
TARGET_RMS = 10 ** (-20 / 20)    # 每句按有声部分的 RMS 归一


def read_wav(path):
    w = wave.open(path)
    x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    return x, w.getframerate()


def write_wav(path, x, sr):
    w = wave.open(path, 'wb')
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(sr)
    w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
    w.close()


def resample(x, sr_from, sr_to):
    if sr_from == sr_to:
        return x
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(sr_to, sr_from)
    return resample_poly(x, sr_to // g, sr_from // g).astype(np.float32)


def sentences():
    """所有句子展平：(id, 场景 id, 句序号, say 文本)。"""
    for si, (sid, _title, sents) in enumerate(narration.SCENES):
        for i, s in enumerate(sents):
            yield 's%02d_%d' % (si, i), sid, i, s['say']


def run(work):
    tts_dir = os.path.join(work, 'tts')
    os.makedirs(tts_dir, exist_ok=True)
    items = [dict(id=k, text=text, voice=narration.VOICE, rate=narration.RATE) for k, _sid, _i, text in sentences()]
    with io.open(os.path.join(work, 'lines.json'), 'w', encoding='utf-8') as f:
        json.dump(items, f, ensure_ascii=False)
    here = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                        os.path.join(here, 'tts.ps1'), '-Dir', work], capture_output=True)
    out = (r.stdout + b'\n' + r.stderr).decode('gbk', errors='replace')   # 控制台是 GBK
    if r.returncode != 0:
        raise RuntimeError('tts.ps1 failed:\n' + out)

    out = {}
    for k, _sid, _i, text in sentences():
        raw, sr = read_wav(os.path.join(tts_dir, k + '.wav'))
        voiced = np.where(np.abs(raw) > 0.012)[0]
        a = max(0, voiced[0] - int(LEAD * sr))
        b = min(len(raw), voiced[-1] + int(TAIL * sr))
        x = raw[a:b]
        rms = np.sqrt(np.mean(x[np.abs(x) > 0.012] ** 2))
        x = x * (TARGET_RMS / max(rms, 1e-6))
        x = np.clip(x, -0.98, 0.98)
        # 首尾 8 ms 淡入淡出，避免爆音
        n = int(0.008 * sr)
        x[:n] *= np.linspace(0, 1, n)
        x[-n:] *= np.linspace(1, 0, n)
        write_wav(os.path.join(tts_dir, k + '.trim.wav'), x, sr)
        cut = a / sr
        tokens = []
        with io.open(os.path.join(tts_dir, k + '.wav.log'), encoding='utf-8') as f:
            for line in f:
                p = line.rstrip('\n').split('\t')
                if len(p) >= 3:
                    tokens.append([round(float(p[0]) / 1000 - cut, 4), int(p[1]), p[2]])
        out[k] = dict(text=text, dur=round(len(x) / sr, 4), tokens=tokens)
    with io.open(os.path.join(work, 'tts.json'), 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False)
    return out


if __name__ == '__main__':
    import sys
    from common import WORK
    res = run(WORK)
    print('sentences:', len(res), 'speech total %.1f s' % sum(v['dur'] for v in res.values()))
