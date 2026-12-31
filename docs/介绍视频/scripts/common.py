# -*- coding: utf-8 -*-
"""公共路径。中间产物默认放系统临时目录（帧文件有几百 MB，不进仓库）。"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                                   # docs/介绍视频
ASSETS = os.path.join(ROOT, 'assets')
WORK = os.environ.get('CC_VID_WORK') or os.path.join(os.environ.get('TEMP', '.'), 'cc_vid', 'work')
OUT_MP4 = os.path.join(ROOT, 'CopyCatch_介绍视频.mp4')
OUT_MP4_NOVOICE = os.path.join(ROOT, 'CopyCatch_介绍视频_无配音.mp4')
FPS = 30
W, H = 1920, 1080
BLENDER = r'C:\Program Files\Blender Foundation\Blender 4.2\blender.exe'
