# CopyCatch 介绍视频 · 制作脚本

成品（在上一级目录）：

| 文件 | 内容 |
|---|---|
| `../CopyCatch_介绍视频.mp4` | 配音版：旁白 + 配乐 + 字幕，1920×1080、30 帧、约 2 分 55 秒 |
| `../CopyCatch_介绍视频_无配音.mp4` | 同样的画面和字幕，只有配乐（适合现场自己讲解时当背景） |
| `../旁白.md` | 旁白稿，逐句带起声时刻和画面说明（由 `narration_doc.py` 生成） |

## 一键重建

```bash
cd docs/介绍视频/scripts
python build.py                  # 配音 → 时间线 → 渲染 → 音轨 → 编码 → 质检
python build.py --from render    # 从某一步开始：tts | timeline | render | audio | encode | qa
python build.py --skip qa        # 跳过某几步（逗号分隔）
python build.py clean            # 删掉中间产物（帧序列约 2 GB）
```

改了什么就从哪一步开始：

| 想改什么 | 改哪里 | 从哪一步重跑 |
|---|---|---|
| 旁白文字、语速、发音人 | `narration.py` | `--from tts` |
| 某个场景的画面、节奏、镜头 | `scenes.py` 里对应的函数（画面元素工具在 `vis.py` / `shapes.py`） | `--from render` |
| 配乐（和弦、响度、闪避深度） | `audio.py` | `--from audio` |
| 场景之间的留白、句间停顿 | `timeline.py` 顶部 `LEAD / GAP / TAIL` | `--from timeline` |
| 界面截图 | `../assets/ui_*.png`（1480×940 的窗口，2 倍缩放，2960×1880） | `--from render` |

只调一个场景时不必全量重渲：`python render.py scene ui_batch,ui_library` 只重渲指定场景；`python render.py preview <场景> 1.2,3.4` 出缩略图拼版，`python render.py frame <场景> <秒>` 出单帧全图。

## 流程

1. **配音** `tts.py` → `tts.ps1`：`narration.py` 里每一句交给 Windows 自带语音（`Microsoft Huihui Desktop`）在本机合成，不上传。为了拿到逐词时间，合成用 16 kHz，并记录 `SpeakProgress` 事件（高采样率下事件里的时间会和音频对不上）。之后裁掉首尾静音、统一音量，得到 `tts/<句号>.trim.wav` 和 `tts.json`（每句时长 + 逐词时间）。
2. **时间线** `timeline.py`：由每句时长推出场景、句子、短语、关键词的起止时刻，写成 `timeline.json`。画面动画和字幕都用 `C(场景, 句号, 关键词)` 取"说到这个词的时刻"来触发，所以换语速、改文字后画面会自动跟着对齐。
3. **渲染** `render.py` + `scenes.py`：逐帧合成 1920×1080，14 个场景并行，输出 JPEG 序列。界面镜头是把 2 倍缩放的截图做亚像素平滑的推拉（`vis.camera`），截图里带本机用户名的路径用 `mask_path` 遮掉。为了讲解停顿时画面不像一张死图：非界面场景整段缓慢推近或拉远 2.5% 并轻微横移（`render.drift`），背景叠三团缓慢游走的彩色柔光（`vis.background(t)`），界面镜头每秒极慢推近 0.15%（`vis.DRIFT`）。
4. **音轨** `audio.py`：旁白按时间线摆到 48 kHz 立体声轨上，提升 3.5 dB 后做平滑限幅；配乐是正弦波现场合成的铺底（D 大调四个和弦循环，左右轻微失谐），旁白出现时自动压低约 8 dB。
5. **编码** `encode.py`：在 Blender 里用自带的 FFmpeg 把帧序列和音轨编成 MP4（H.264 + AAC）。本机没有独立的 ffmpeg，脚本也没联网下载。
6. **质检** `qa.py`：见下文。

中间产物默认在 `%TEMP%\cc_vid\work`（可用环境变量 `CC_VID_WORK` 改）。

## 依赖

- Python 3.12：numpy、Pillow、scipy、opencv-python
- Blender 4.2（路径写在 `common.py` 的 `BLENDER`）：编码，以及质检时把成品音轨解出来
- PowerShell 5.1 + Windows 中文语音（SAPI）
- 质检的可选步骤用 Windows 自带文字识别（`ocr.ps1`）；系统没有 OCR 语言包时会自动跳过

## 质检查什么

`python qa.py` 对两个成品各跑一遍，任何一项不过退出码为 1：

- 帧序列数量和时间线一致、不缺帧
- MP4 结构：1920×1080、5262 帧、30 帧/秒、时长 175.4 秒，画面 `avc1`（H.264）、声音 `mp4a`（AAC）
- 用 OpenCV 逐帧解码：抽帧与源图对比（编码前后的颜色偏差）、找意外的纯黑帧和 ≥1 秒的静止画面（成片里不应有）
- 用 Blender 把成品里的音轨解出来，31 句逐句核对成品里的起声与母带一致（音画同步，容差一帧 AAC ≈ 21 毫秒），并和母带互相关确认没有整体偏移
- 界面场景每 0.5 秒抽一帧做文字识别，确认没有出现本机用户名路径
- 抽帧拼版存到工作目录 `qa_*.png`，供人工目检

## 素材来源（`../assets`）

- `ui_*.png`：Electron 界面的真实截图，1480×940 的实底窗口、2 倍缩放，用 CDP 驱动真实界面拍得（不重新跑检测，直接载入已有结果）。其中 `ui_batch_similar_scrolled`、`ui_detail_crop`、`ui_library_query_ready` 是做视频时补拍的，为了让"点开的卡片"和"叠加视图"是同一对图、以及检索结果在点检索之后才出现。补拍脚本是 `capture/cap_detail.mjs`、`capture/cap_lib.mjs`（`node 脚本.mjs`，输出到脚本开头的 `OUT` 目录）；其余截图沿用学术汇报 PPT 的截图流水线。
- `Fig*.png`：演示图，来自公开撤稿通报里的对比图及其派生图（镜像、旋转、缩放、换色、裁剪拼图）。
- `matches.json`：引擎对这组演示图的真实输出里挑出的 5 组配对——两端的文件名、单应矩阵、内点数、NCC、重叠区域多边形、判定，以及最多 300 条配对样本坐标。画面上的配对线、结论和数字都来自这里，不是画的示意图。

## 已知限制

- 配音是系统语音，偏机械。想换成真人配音：把 `tts/<句号>.trim.wav` 换成同名文件（单声道 WAV），再把 `tts.json` 里对应句子的 `tokens` 清成 `[]`，然后 `python build.py --from timeline`——没有逐词时间时会按字数比例估计每个词的时刻。
- 配乐是程序合成的铺底，不是真正的音乐；换成自己的音乐时把 `audio.py` 的 `music()` 换成读音频文件即可。
