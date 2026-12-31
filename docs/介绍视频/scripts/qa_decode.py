# -*- coding: utf-8 -*-
"""质检用：在 Blender 里用自带的 audaspace 把成品 MP4 的音轨解成 PCM，写成 WAV
（本机没有 ffmpeg 命令行，OpenCV 又只能解画面）。由 qa.py 调用：
  blender.exe -b --factory-startup --python qa_decode.py -- <成品.mp4> <输出.wav>
"""
import sys
import wave

import aud
import bpy
import numpy as np

argv = sys.argv[sys.argv.index('--') + 1:]
mp4, wav_out = argv[0], argv[1]
snd = aud.Sound.file(mp4)
rate, ch = snd.specs
a = np.asarray(snd.data(), dtype=np.float32).reshape(-1, int(ch))
with wave.open(wav_out, 'wb') as w:
    w.setnchannels(int(ch))
    w.setsampwidth(2)
    w.setframerate(int(rate))
    w.writeframes((np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes())
print('DECODE_DONE', wav_out, a.shape, int(rate), 'Hz')
