# -*- mode: python ; coding: utf-8 -*-
# CopyCatch 常驻引擎服务打包配置：--onedir 目录版（P0-C，GUI 首选路径）
# 入口 copycatch_server.py；启动不再每次解包 ~100MB，ready 从 ~2s 降到 ~0.2s。
# 构建：python -m PyInstaller copycatch_server_onedir.spec --noconfirm \
#           --distpath dist_onedir --workpath build_onedir_server
#       -> dist_onedir/copycatch_server/copycatch_server.exe
# 分发时整个 dist_onedir/copycatch_server/ 目录一起打包（可压缩）。
#
# 体积裁剪（2026-11-24 审计实测，onedir 282.58 MiB 起）：
#   默认生效（低风险，共约 -48.3 MiB / -17%）：
#     · 剔除 opencv 的 FFmpeg 视频 DLL        -30.9 MiB  引擎只用 imdecode 读静态图
#     · excludes 掉 lxml / fontTools          -8.8 MiB   只被 pymupdf 的 subset_fonts 间接引用
#     · 剔除 PIL 重型插件二进制                 -8.6 MiB  引擎只用 PIL 读 JPEG 的 EXIF
#   可选（默认不做，安全但牺牲库检索速度）：
#     CC_SPEC_NO_FAISS=1                      -64.5 MiB  库检索退化为 numpy 分块暴力
#                                                         （结果逐位一致，大库更慢）
#   未做：换 opencv-python-headless 仅省 0.4 MiB（cv2.pyd 主体相同），不值得改动依赖。
import os

ROOT = os.path.abspath(SPECPATH)
DROP_FAISS = os.environ.get('CC_SPEC_NO_FAISS') == '1'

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
    [],
    exclude_binaries=True,
    name='copycatch_server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    console=True,          # stdin/stdout JSON-lines 协议，必须保留控制台
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='copycatch_server',
)
