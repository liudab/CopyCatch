# -*- mode: python ; coding: utf-8 -*-
# CopyCatch 引擎打包配置：--onefile 单 exe
# 注意：排除 torch（体积 ~2.5GB）——exe 版 KNN 走 CPU FLANN；
#       需要 GPU 时用 python 直跑 copycatch_engine.py（--device auto）。
a = Analysis(
    ['copycatch_engine.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=['fitz', 'PIL', 'PIL.ExifTags', 'cc_library', 'cc_model',
                   'cc_config', 'cc_features',
                   'faiss', 'faiss.contrib'],
    excludes=['torch', 'torchvision', 'matplotlib', 'scipy', 'pandas',
              'tkinter', 'IPython', 'jupyter'],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='copycatch_engine',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,          # JSON-lines 进度走 stdout，必须保留控制台
    disable_windowed_traceback=False,
)
