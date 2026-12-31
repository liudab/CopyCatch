# -*- coding: utf-8 -*-
"""用 Blender 自带的 FFmpeg 把帧序列和音轨编码成 MP4（本机没有独立的 ffmpeg，也不联网下载）。
由 build.py 调用，在 Blender 里运行：
  blender.exe -b --factory-startup --python encode.py -- <输出.mp4> <帧目录> <音轨.wav> <总帧数>
"""
import os
import sys

import bpy

argv = sys.argv[sys.argv.index('--') + 1:]
out, frames, wav, nframes = argv[0], argv[1], argv[2], int(argv[3])

scene = bpy.context.scene
scene.sequence_editor_create()
seqs = getattr(scene.sequence_editor, 'strips', None) or scene.sequence_editor.sequences
names = sorted(f for f in os.listdir(frames) if f.endswith('.jpg'))
assert len(names) == nframes, '帧数不符: %d != %d' % (len(names), nframes)
st = seqs.new_image(name='frames', filepath=os.path.join(frames, names[0]), channel=1, frame_start=1)
for name in names[1:]:
    st.elements.append(name)
seqs.new_sound(name='audio', filepath=wav, channel=2, frame_start=1)

r = scene.render
r.resolution_x, r.resolution_y, r.resolution_percentage = 1920, 1080, 100
r.fps = 30
scene.frame_start, scene.frame_end = 1, nframes
r.image_settings.file_format = 'FFMPEG'
r.ffmpeg.format = 'MPEG4'
r.ffmpeg.codec = 'H264'
r.ffmpeg.constant_rate_factor = 'HIGH'
r.ffmpeg.ffmpeg_preset = 'GOOD'
r.ffmpeg.gopsize = 30
r.ffmpeg.audio_codec = 'AAC'
r.ffmpeg.audio_bitrate = 192
r.ffmpeg.audio_mixrate = 48000
r.ffmpeg.audio_channels = 'STEREO'
scene.view_settings.view_transform = 'Standard'      # 不做任何色彩变换，JPEG 像素原样进视频
r.use_sequencer = True
r.use_compositing = False
r.filepath = out                                   # 以 .mp4 结尾时 Blender 不再改扩展名
bpy.ops.render.render(animation=True)
print('ENCODE_DONE', out)
