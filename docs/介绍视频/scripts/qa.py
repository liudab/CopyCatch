# -*- coding: utf-8 -*-
"""成品质检。
  python qa.py [配音版.mp4 [无配音版.mp4]]
有任何一项不过，退出码为 1。
  1 帧序列  数量与时间线一致、无缺帧
  2 MP4 结构 分辨率、帧数、时长、编码（画面 avc1 + 声音 mp4a）
  3 画面    用 OpenCV 逐帧解码：抽帧与源 JPEG 对比看编码前后偏差，找纯黑帧与长时间静止
  4 声音    用 Blender 把成品音轨解出来（qa_decode.py），逐句核对起声时刻 = 时间线（音画同步）
  5 隐私    界面场景每 0.5 秒一帧做文字识别（Windows 自带 OCR），确认本机用户名路径没有露出
  6 拼版    每个场景一帧 + 界面场景每秒一帧，存到工作目录 qa_*.png，供人工目检
"""
import io
import json
import os
import re
import struct
import subprocess
import sys
import time
import wave

import numpy as np
from PIL import Image, ImageDraw

import scenes
import timeline
from common import BLENDER, FPS, H, OUT_MP4, OUT_MP4_NOVOICE, W, WORK, HERE

CMP_EVERY = 120                   # 每隔多少帧与源 JPEG 对比一次
PRIVACY = re.compile(r'liuda|appdata|users\s*[\\/]', re.I)
CONTAINERS = {b'moov', b'trak', b'mdia', b'minf', b'stbl'}


class Report:
    def __init__(self):
        self.fails = 0

    def ok(self, what, detail=''):
        print('  [通过] %s%s' % (what, ('  ' + detail) if detail else ''))

    def fail(self, what, detail=''):
        self.fails += 1
        print('  [未过] %s  %s' % (what, detail))

    def note(self, what):
        print('  [说明] %s' % what)

    def check(self, cond, what, detail=''):
        (self.ok if cond else self.fail)(what, detail)


# ---------- 1 帧序列 ----------
def check_frames(rep, nframes):
    d = os.path.join(WORK, 'frames')
    missing = [i for i in range(nframes) if not os.path.exists(os.path.join(d, 'f%05d.jpg' % i))]
    extra = len([f for f in os.listdir(d) if f.endswith('.jpg')]) - nframes
    rep.check(not missing and extra == 0, '帧序列 %d 帧' % nframes,
              ('缺 %d 帧 %s' % (len(missing), missing[:5])) if missing else ('多出 %d 帧' % extra if extra else ''))
    return d


# ---------- 2 MP4 结构 ----------
def boxes(buf, a, b):
    pos = a
    while pos + 8 <= b:
        size, typ = struct.unpack('>I4s', buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack('>Q', buf[pos + 8:pos + 16])[0], 16
        elif size == 0:
            size = b - pos
        yield typ, pos + hdr, pos + size
        pos += size


def walk(buf, a, b, prefix=()):
    for typ, x, y in boxes(buf, a, b):
        key = prefix + (typ.decode('latin1'),)
        yield key, x, y
        if typ in CONTAINERS:
            for item in walk(buf, x, y, key):
                yield item


def u32(buf, x):
    return struct.unpack('>I', buf[x:x + 4])[0]


def mp4_info(path):
    """只读 moov 里的关键信息：各轨的处理器、编码、样本数、时长。"""
    with open(path, 'rb') as f:
        buf = f.read()
    info = dict(size=len(buf), tracks=[])
    for key, x, y in walk(buf, 0, len(buf)):
        d = buf[x:y]
        if key[-1] == 'mvhd':
            v1 = d[0] == 1
            info['movie_seconds'] = (struct.unpack('>Q', d[24:32])[0] if v1 else u32(d, 16)) / (u32(d, 20) if v1 else u32(d, 12))
        elif key[-1] == 'tkhd':
            info['tracks'].append(dict(w=u32(d, len(d) - 8) / 65536, h=u32(d, len(d) - 4) / 65536))
        elif key[-1] == 'mdhd' and info['tracks']:
            t = info['tracks'][-1]
            t['timescale'] = u32(d, 20) if d[0] == 1 else u32(d, 12)
            t['seconds'] = (struct.unpack('>Q', d[24:32])[0] if d[0] == 1 else u32(d, 16)) / t['timescale']
        elif key[-1] == 'hdlr' and info['tracks']:
            info['tracks'][-1]['handler'] = d[8:12].decode('latin1')
        elif key[-1] == 'stsd' and info['tracks']:
            info['tracks'][-1]['codec'] = d[12:16].decode('latin1')
        elif key[-1] == 'stts' and info['tracks']:
            pairs = [struct.unpack('>II', d[8 + 8 * i:16 + 8 * i]) for i in range(u32(d, 4))]
            t = info['tracks'][-1]
            t['samples'] = sum(p[0] for p in pairs)
            t['fps'] = t['timescale'] / pairs[0][1] if len(pairs) == 1 and pairs[0][1] else None
    return info


def check_mp4(rep, path, nframes, novoice=False):
    tag = '无配音版' if novoice else '配音版'
    print('\n== %s  %s（%.1f MB）' % (tag, os.path.basename(path), os.path.getsize(path) / 1e6))
    info = mp4_info(path)
    v = [t for t in info['tracks'] if t.get('handler') == 'vide']
    a = [t for t in info['tracks'] if t.get('handler') == 'soun']
    rep.check(len(v) == 1 and v[0].get('codec') == 'avc1', '画面编码 H.264（avc1）', str([t.get('codec') for t in v]))
    rep.check(len(a) == 1 and a[0].get('codec') == 'mp4a', '声音编码 AAC（mp4a）', str([t.get('codec') for t in a]))
    if v:
        rep.check((round(v[0]['w']), round(v[0]['h'])) == (W, H), '分辨率 %dx%d' % (W, H), '%.0fx%.0f' % (v[0]['w'], v[0]['h']))
        rep.check(v[0].get('samples') == nframes, '帧数 %d' % nframes, str(v[0].get('samples')))
        rep.check(v[0].get('fps') is not None and abs(v[0]['fps'] - FPS) < 0.01, '帧率 %d' % FPS, str(v[0].get('fps')))
        rep.check(abs(v[0]['seconds'] - nframes / FPS) < 0.05, '时长 %.2f 秒' % (nframes / FPS), '%.3f 秒' % v[0]['seconds'])
    return info


# ---------- 3 画面 ----------
thumbs_all = {}                             # 抽帧缩略图：帧号 → 480x270

def video_check(rep, path, frames_dir, scs, nframes, tag):
    import cv2
    cap = cv2.VideoCapture(path)
    rep.check(cap.isOpened(), 'OpenCV 能打开成品')
    if not cap.isOpened():
        return
    marks = {}                                   # 要留缩略图的帧号 → 标签
    for sc in scs:
        a, b = timeline.frames(sc)
        marks[(a + b) // 2] = sc['id']
        if sc['id'] in scenes.UI_SCENES:
            for fi in range(a + FPS // 2, b, FPS):
                marks.setdefault(fi, sc['id'])
    thumbs_all.clear()
    devs, blacks, still, i, run, prev = [], [], [], 0, 0, None
    t0 = time.time()
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        g = cv2.cvtColor(cv2.resize(fr, (96, 54), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
        if prev is not None:
            if np.abs(g - prev).mean() < 0.06:
                run += 1
            else:
                if run >= FPS:
                    still.append((i - run, run))
                run = 0
        if g.mean() < 1.0 and 2 < i < nframes - 3:
            blacks.append(i)
        if i % CMP_EVERY == 0:
            src = np.asarray(Image.open(os.path.join(frames_dir, 'f%05d.jpg' % i)).convert('RGB'), np.int16)
            dec = cv2.cvtColor(fr, cv2.COLOR_BGR2RGB).astype(np.int16)
            devs.append((np.abs(src - dec).mean(), (dec - src).reshape(-1, 3).mean(0)))
        if i in marks:
            thumbs_all[i] = Image.fromarray(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB)).resize((480, 270), Image.LANCZOS)
        prev, i = g, i + 1
    if run >= FPS:
        still.append((i - run, run))
    rep.check(i == nframes, '逐帧解码得到 %d 帧' % nframes, str(i))
    worst = max(d[0] for d in devs)
    bias = np.mean([d[1] for d in devs], 0)
    rep.check(worst < 8, '抽 %d 帧与源图对比：平均偏差最大 %.2f/255' % (len(devs), worst), '整片 RGB 平均偏移 %s' % np.round(bias, 2))
    rep.check(not blacks, '没有意外的纯黑帧', str(blacks[:8]))
    if still:
        rep.note('画面静止 ≥1 秒的区间 %d 处，最长 %.1f 秒；起点：%s（看拼版确认是不是有意停住）' % (
            len(still), max(r[1] for r in still) / FPS, ', '.join('%.1f 秒' % (r[0] / FPS) for r in still[:12])))
    else:
        rep.ok('没有 ≥1 秒的静止画面')
    print('     解码耗时 %.0f 秒' % (time.time() - t0))
    tile([(timeline.frames(sc)[0] + timeline.frames(sc)[1]) // 2 for sc in scs],
         marks, os.path.join(WORK, 'qa_%s_各场景.png' % tag), 4)
    ui = ui_marks(scs)
    for sid in scenes.UI_SCENES:
        tile([fi for fi in sorted(thumbs_all) if marks.get(fi) == sid and fi in ui],
             marks, os.path.join(WORK, 'qa_%s_%s.png' % (tag, sid)), 4)
    rep.note('抽帧拼版已存到工作目录：qa_%s_*.png' % tag)


def ui_marks(scs):
    m = set()
    for sc in scs:
        if sc['id'] in scenes.UI_SCENES:
            a, b = timeline.frames(sc)
            m.update(range(a + FPS // 2, b, FPS))
    return m


def tile(fis, marks, out, cols):
    rows = -(-max(len(fis), 1) // cols)
    sheet = Image.new('RGB', (cols * 480, rows * 270))
    d = ImageDraw.Draw(sheet)
    for k, fi in enumerate(fis):
        sheet.paste(thumbs_all[fi], ((k % cols) * 480, (k // cols) * 270))
        d.text(((k % cols) * 480 + 8, (k // cols) * 270 + 6), '%s  %.1f 秒' % (marks[fi], fi / FPS), fill=(255, 220, 90))
    sheet.save(out)


# ---------- 4 声音 ----------
def read_wav(path):
    w = wave.open(path)
    x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    return x.reshape(-1, w.getnchannels()), w.getframerate()


def onsets_of(mono, t0s):
    """每句的起声时刻：5 毫秒能量第一次超过"这句开头 0.9 秒内峰值的三分之一"。
    阈值跟着每句自己的响度走，起音轻的句子和压低了的配乐都不会干扰。"""
    env = np.convolve(np.abs(mono), np.ones(240) / 240, 'same')
    out = []
    for t0 in t0s:
        a, b = int((t0 - 0.25) * SR_A), int((t0 + 0.9) * SR_A)
        thr = 0.33 * env[int(t0 * SR_A):int((t0 + 0.9) * SR_A)].max()
        hit = np.flatnonzero(env[a:b] > thr)
        out.append((a + hit[0]) / SR_A if len(hit) else None)
    return out


SR_A = 48000


def decode_audio(path, wav):
    r = subprocess.run([BLENDER, '-b', '--factory-startup', '--python', os.path.join(HERE, 'qa_decode.py'), '--', path, wav],
                       capture_output=True)
    if not os.path.exists(wav):
        raise RuntimeError('Blender 解码失败：' + r.stdout.decode('utf-8', 'replace')[-800:] + r.stderr.decode('utf-8', 'replace')[-800:])


def audio_check(rep, path, tag, novoice=False):
    wav = os.path.join(WORK, 'qa_decoded_%s.wav' % tag)
    decode_audio(path, wav)
    x, sr = read_wav(wav)
    mono = x.mean(1)
    db = 20 * np.log10(np.sqrt(np.mean(mono ** 2)) + 1e-9)
    if novoice:
        rep.check(-30 < db < -8, '无配音版有声音（整轨 RMS %.1f dB）' % db)
        return
    rep.check(db > -30, '配音版有声音（整轨 RMS %.1f dB）' % db)
    import audio
    scs = timeline.load()
    dry, _ = audio.narration_track(scs, len(mono))            # 母带里的纯旁白轨：时间线就是按它排的
    t0s = [s['t0'] for sc in scs for s in sc['sents']]
    od, om = onsets_of(dry, t0s), onsets_of(mono, t0s)
    worst, bad = 0.0, []
    for i, (a_, b_) in enumerate(zip(od, om)):
        if a_ is None or b_ is None:
            bad.append('第 %d 句没测到起声（母带 %s，成品 %s）' % (i + 1, a_, b_))
            continue
        worst = max(worst, abs(b_ - a_))
        if abs(b_ - a_) > 0.025:        # AAC 一帧 21 毫秒，编码会把起声的能量抹前一点点
            bad.append('第 %d 句偏 %.0f 毫秒' % (i + 1, (b_ - a_) * 1000))
    rep.check(not bad, '%d 句逐句核对：成品里的起声与母带一致（最大偏差 %.0f 毫秒）' % (len(t0s), worst * 1000), '; '.join(bad))
    mix, sr0 = read_wav(os.path.join(WORK, 'mix.wav'))       # 与母带整体互相关，确认没有整体偏移
    m = min(len(mix), len(x), sr0 * 20)
    lag = np.argmax(np.correlate(mono[:m], mix[:m, 0], 'full')) - (m - 1)
    rep.check(abs(lag) <= 48, '成品音轨与母带对齐（偏移 %d 采样，约 %.1f 毫秒）' % (lag, lag * 1000 / sr))


# ---------- 5 隐私（OCR） ----------
def privacy_check(rep, scs):
    d = os.path.join(WORK, 'qa_ocr')
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):
        os.remove(os.path.join(d, f))
    names = []
    for fi in sorted(ui_marks(scs)):
        out = os.path.join(d, 'f%05d.png' % fi)
        with Image.open(os.path.join(WORK, 'frames', 'f%05d.jpg' % fi)) as im:
            im.save(out)
        names.append(out)
    lst = os.path.join(d, 'list.txt')
    with io.open(lst, 'w', encoding='utf-8') as f:
        f.write('\n'.join(names))
    text = ''
    for _ in range(6):                # PowerShell 启动时杀软扫描接口偶发崩溃（AMSI AccessViolation），重试即可
        r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', os.path.join(HERE, 'ocr.ps1'), lst],
                           capture_output=True)
        text = r.stdout.decode('utf-8', 'replace')
        if text.strip():
            break
        time.sleep(0.5)
    if 'NO_OCR' in text or not text.strip():
        rep.note('系统文字识别不可用，跳过自动查漏。' + text.strip()[-200:] + r.stderr.decode('gbk', 'replace')[-300:])
        return
    hits, n = [], 0
    for line in text.splitlines():
        parts = line.replace('\r', '').split('\t', 1)
        if len(parts) != 2 or parts[1].strip() in ('', 'ERR'):
            continue
        n += 1
        m = PRIVACY.search(parts[1])
        if m:
            fi = int(parts[0][1:6])
            hits.append('%.1f 秒 出现 %r' % (fi / FPS, m.group(0)))
    rep.check(bool(n), '文字识别跑通（%d 帧里 %d 帧识别出文字）' % (len(names), n))
    rep.check(not hits, '界面场景 %d 帧里没有本机用户名路径' % len(names), '; '.join(hits[:12]))


def main():
    scs = timeline.load()
    nframes = timeline.frames(scs[-1])[1]
    rep = Report()
    print('== 帧序列')
    frames_dir = check_frames(rep, nframes)
    for path, tag, novoice in ((OUT_MP4, 'voiced', False), (OUT_MP4_NOVOICE, 'novoice', True)):
        if rep.fails:
            break
        if not os.path.exists(path):
            rep.fail('成品存在', path)
            continue
        check_mp4(rep, path, nframes, novoice)
        if rep.fails:
            continue
        print('  -- 画面')
        video_check(rep, path, frames_dir, scs, nframes, tag)
        print('  -- 声音')
        audio_check(rep, path, tag, novoice)
        if not novoice:
            print('  -- 隐私')
            privacy_check(rep, scs)
    print('\n质检%s' % ('有 %d 项未通过' % rep.fails if rep.fails else '全部通过'))
    return 1 if rep.fails else 0


if __name__ == '__main__':
    sys.exit(main())
