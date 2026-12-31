# -*- mode: python ; coding: utf-8 -*-
# CopyCatch 常驻引擎服务打包配置：--onefile 单 exe（P0-C）
# 入口 copycatch_server.py（P0-B 常驻 JSON-lines 服务），进程内 import copycatch_engine。
# 排除项与 copycatch_engine.spec 一致：不含 torch（exe 版 KNN 走精确 numpy GEMM），
# 需要 GPU 时用 python 直跑 copycatch_server.py（开发态 GUI 路径）。
# 构建：python -m PyInstaller copycatch_server.spec --noconfirm
#       -> dist/copycatch_server.exe（GUI server 路径第 2 优先级）
# 体积裁剪说明见 copycatch_server_onedir.spec（同一套规则）。
import os

ROOT = os.path.abspath(SPECPATH)
DROP_FAISS = os.environ.get('CC_SPEC_NO_FAISS') == '1'

# server 在进程内 import copycatch_engine 再由其导入算法/模型/特征模块；
# 显式列出避免条件导入/延迟导入漏包。
hidden = ['fitz', 'PIL', 'PIL.ExifTags',
          'copycatch_engine', 'selfdup_detect',
          'cc_library', 'cc_model', 'cc_config', 'cc_features',
          'cc_perf', 'cc_diskcache']
excludes = ['torch', 'torchvision', 'matplotlib', 'scipy', 'pandas',
            'tkinter', 'IPython', 'jupyter', 'lxml', 'fontTools']
if DROP_FAISS:
    excludes += ['faiss']
else:
    hidden += ['faiss', 'faiss.contrib']

# AI 生成鉴定（2026-12-28）：C2PA 验签库 c2pa-python 的 Rust DLL（~25 MB）按包内相对
# 位置 c2pa/libs 收集（c2pa/lib.py 按 __file__ 旁的 libs/ 找）；它的 Python 层只用
# 标准库，cryptography/requests/certifi 不会进包。像素模型用的 onnxruntime 默认不进包
# （体积预算 +50 MiB 以内）：CC_SPEC_ORT=1 才带。
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs
hidden += ['cc_forensic_ids', 'cc_forensic_wm', 'cc_forensic_ai',
          'cc_excel_forensics']   # 数据核查（Excel 数值痕迹；纯标准库+numpy）
# c2pa 可能没装（macOS 构建机当前未装）：装了就收集动态库，没装就跳过——
# 运行时惰性导入自然退化为"库不可用"，不能因此让整个打包失败。
try:
    import c2pa as _c2pa_probe  # noqa: F401
    hidden += ['c2pa']
    _binaries = collect_dynamic_libs('c2pa')
except Exception as _e:  # noqa: BLE001
    print(f'[spec] c2pa 未安装/不可用，跳过动态库收集：{type(_e).__name__}: {_e}')
    _binaries = []
_datas = []
if os.environ.get('CC_SPEC_ORT') == '1':
    _d, _b, _h = collect_all('onnxruntime')
    _datas += _d
    _binaries += _b
    hidden += _h
else:
    # cc_forensic_ai 在函数里惰性 import onnxruntime，PyInstaller 的字节码扫描会
    # 跟进去（实测三个包各多带 36 MB）；默认显式排除，运行时惰性导入自然退化为"未安装"
    excludes.append('onnxruntime')
       # 可选依赖：缺失时 cc_library 退 numpy 暴力

a = Analysis(
    [os.path.join(ROOT, 'copycatch_server.py')],
    pathex=[ROOT],
    binaries=_binaries,
    datas=_datas,
    hiddenimports=hidden,
    excludes=excludes,
    noarchive=False,
    optimize=1,
)
# 二进制级裁剪：按**文件名**匹配（PIL 的 preinit 会忽略 ImportError）。
# OpenCV 的 FFmpeg 视频 DLL 是 hook 无条件带进来的，引擎只用 imdecode 读静态图。
_DROP_BIN_NAMES = ('opencv_videoio_ffmpeg',      # 视频 IO，引擎从不使用
                   'PIL/_avif', 'PIL/_webp',      # 图片解码走 cv2.imdecode
                   'PIL/_imagingcms', 'PIL/_imagingmath', 'PIL/_imagingtk')


def _drop_bin(path):
    norm = str(path).replace(chr(92), '/')
    base = norm.rsplit('/', 1)[-1]
    return any(norm.startswith(p) or base.startswith(p.rsplit('/', 1)[-1])
               for p in _DROP_BIN_NAMES)


a.binaries = [e for e in a.binaries if not _drop_bin(e[0])]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='copycatch_server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,          # stdin/stdout JSON-lines 协议，必须保留控制台
    disable_windowed_traceback=False,
)
