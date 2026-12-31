# CopyCatch 学术图源核查（Electron GUI · 回退壳）

> **2026-12-29 起 Windows 默认壳是 Tauri 2 + Rust（`app-tauri/`）**，安装包也不再包含本壳。
> 本目录保留作**回退**（渲染层 `renderer/` 与 Tauri 壳共用同一份，改动仍需两边同步）。
> 新功能与打包请看 `app-tauri/README.md` 与 `installer/README.md`。

生物医学科研论文图片查重与取证桌面工具。

## 功能

| 页签 | 内容 |
|---|---|
| **图片间相似** | 文件内两两 + 跨文件比对：SIFT 同源对（内点/NCC/重叠比）与逐字节相同对；点开进入叠加视图——源区（蓝）/重复区（红）半透明多边形 + 每对特征点同色半透明连线，可拖拽/滚轮缩放 |
| **图片内重复** | 单图内部重复视野/拼贴（免分割，自动避开文字/底色/透明区），多簇逐个查看，同一套叠加视图 |
| **特征库查重** | 选择库目录后可「入库」（文件/目录，自动抽图，SHA 幂等）与「以图查重」（整图或局部裁剪）；精确重复（SHA-256）单列；终验通过的同源命中点开进入叠加视图（重复区域多边形+特征点连线），与实时检测同一套验证闸 |
| **取证标记** | ①**AI 生成鉴定三层证据**：标识层（C2PA 内容凭证解析+验签——OpenAI/Adobe/Google/Meta/微软出图自带，可信签名=「已确认」；国标 GB 45438 AIGC 隐式标识——国内出图平台的 Label/制作方/ProduceID；A1111/ComfyUI 出图参数块；生成器名）、水印层（SDXL 系 48 位隐形水印，**任意像素偏移的裁剪都能救回**）、像素层（可插拔 ONNX 模型，不内置，只作线索）；每图一个结论徽标：已确认 / 自带标识 / 可疑 / 疑似。②PS/编辑拼接痕迹（ELA、噪声残差、JPEG 重压缩曲线、编辑软件元数据、C2PA「签名后被改」）；③元数据异常。每条标记带分类、置信度、ID 芯片（实例 ID / ProduceID / 签发方）与证据图。全程离线 |

## 支持格式

- **图片**：jpg / jpeg / png / webp / gif（首帧）/ bmp / tif / tiff / jfif
- **文档**（自动抽取内嵌图片）：docx / pptx / xlsx / xlsm（zip 媒体流）、pdf
- **数据核查**（Excel 数值痕迹）：随机数与公式套用、**偏移参数**（整体加/减常数、固定步长漂移）、末位数字与精度异常；只报痕迹与置信级别，不下结论（口径与边界见 `docs/数据核查设计.md`）。
  UI：顶部「数据核查」复选框（默认勾选）+ 结果页「数据核查」页签 + 侧边栏列出被核查表格；设置页「数据核查默认值」可调样本量门槛与输出条数，完整阈值在设置页 TOML 的 `[excel]` 节。
  （PyMuPDF）、doc / ppt / xls（二进制流签名扫描，尽力抽取）

## 运行

```bash
cd app
npm install          # 已配置 npmmirror 镜像
npm start
```

### 检测引擎（P0：常驻服务 + 打包）

GUI 首次操作时懒启动**常驻引擎服务**，之后每次操作只发一行 JSON 请求，不再每次
spawn/解包。查找顺序：`../dist_onedir/copycatch_server/copycatch_server.exe`
（onedir，启动 ~0.2–0.3s，GUI 首选）→ `../dist/copycatch_server.exe`（onefile，
首次 ready ~1.6s）→ `python ../copycatch_server.py`（开发态）。服务崩溃会自动重启
一次，不可用时回退到旧的“每次 spawn 引擎”路径；`COPYCATCH_NO_SERVER=1` 可禁用。
协议见 `copycatch_server.py` 头注释。

`../dist/copycatch_engine.exe`（onefile，PC CPU/不含 torch）仍保留为回退路径，
可由当前源码重建；需要 GPU（torch CUDA 精确 KNN）时用 `python copycatch_engine.py
--device auto` 直跑（见 ALGORITHM.md §7）。特征库 CLI：`--db <库目录> --index
<路径>` 入库、`--db <库目录> --db-query <图> --top-k N` 以图查重（架构与扩展性见
ALGORITHM.md §11）。

`copycatch_server.py` 内可直接透传引擎 argv（`--modes/--device/--db-*` 等），
GUI 的 `run-detection` / `run-db-op` 全部走它。

重新打包（仓库根目录）：

```bash
# ① 引擎 onefile 回退版
python -m PyInstaller copycatch_engine.spec --noconfirm
# ② 常驻 server onefile
python -m PyInstaller copycatch_server.spec --noconfirm
# ③ 常驻 server onedir（GUI 首选；分发需带整个目录）
python -m PyInstaller copycatch_server_onedir.spec --noconfirm --distpath dist_onedir --workpath build_onedir_server
```

或从 `app/`：`npm run build-engine` / `npm run build-server` /
`npm run build-server-onedir`。onedir 目录约 239MiB（含 cv2/faiss，压缩后可分发），
升级时需整目录替换；onefile 约 86MiB。

### Windows 安装包（Inno Setup）

见 `installer/README.md`：`pwsh -File installer\build_installer.ps1` 生成
`dist_installer\CopyCatch-Setup-<version>-x64.exe`（简体中文向导，默认按用户安装免 UAC；
内含 Electron 运行时 + koffi + `resources/app` + onedir server + onefile 回退引擎，CPU 版）。
冒烟：`pwsh -File installer\test_installer.ps1`（静默安装 → 校验 → 已安装 GUI 经 CDP 连跑两次检测 → 卸载）。

### 输出

结果写入临时目录（界面"打开结果目录"直达）：`results.json`（全部数据，
含每对重复的多边形坐标与 ≤300 对抽样特征点）、`media/`（统一 PNG 展示副本）、
`evidence/`（ELA/噪声残差证据图）。

## Agent / Skill 接入

给 coding agent 用的稳定入口（**只用标准库**，不改引擎输出）：

- `python copycatch_agent.py doctor` — 环境自检（引擎位置 / Python / 必需与可选依赖）
- `python copycatch_agent.py analyze --input <路径> --json` — 跑一次，产出
  `<outdir>/report.md`（人可读核查报告，主交付）+ `agent_summary.json`（面向 agent 的精简摘要）
- `query`（特征库以图查重）/ `library`（入库·列来源·详情·删除·校验，写操作需 `--confirm`）/
  `report`（只重生成报告）子命令、**退出码表**、引擎发现顺序、摘要字段：见 `agent/README.md`
- MCP（可选）：`pip install mcp` 后 `python copycatch_mcp.py`（stdio）；
  `--list-tools` / `--selftest` 不起服务即可自检
- 可分发 skill：`.agents/skills/copycatch-academic-integrity/`（SKILL.md + scripts + references）；
  `python agent/sync_skill.py --check` 校验 skill 内脚本副本与 `agent/` 源逐字节一致；
  `python .agents/skills/copycatch-academic-integrity/scripts/install_skill.py --list`
  查看可安装的 agent skills 目录（`--target` 指定、`--check` 校验已装副本）
- 依赖清单：`requirements.txt`（必需）/ `requirements-optional.txt`（faiss·c2pa·onnxruntime·mcp·torch）

口径：只产出**证据与痕迹**，不判定学术不端；桥默认 `--device cpu`（GPU 与 CPU 在压线边界簇上
结果可能不同）。验收：`perf_research/acceptance.py` 的 `step_agent()` 会比对「经桥」与
「直跑引擎」的 `results.json` 规范化摘要**逐位一致**，并校验退出码语义与 skill 副本同步。

## 性能参考

- 单图（1266×783）：三类检测 ~10s；5763×5600 大拼图 ~1-2min（32MP 热缓存 ~11s、
  冷 SIFT ~22s，见 ARCHITECTURE.md §10）
- 目录模式：图片对 >60 时自动 dHash 预筛；文档内嵌图多时（如几十张的
  pptx）相似比对对数按 O(n²) 增长，进度条实时显示
- **P0 后**：常驻 server 下库列表/详情/小图操作 ~0.1–0.2s（旧 onefile 每次
  spawn 约 2s）；1MP 检测 GPU 3.9s / 重建后 CPU exe 12.5s（旧 exe 15.9s）；
  32MP 冷跑峰值内存按可用内存自动降档（high 34GB / mid 24GB / low 12GB）
- **P1 后**：32MP 调参重跑 KNN 磁盘缓存省 ~2.4s（GPU 路径）；媒体解码 −0.31s/32MP 图；
  simil 多簇对 blur 复验 −0.26s/对；结果与改动前 canonical digest 逐位一致
- **P1 收尾后**：CPU/exe 路径也接入 KNN 磁盘缓存（1MP 首跑 ~11.6s → 同输入重跑 ~2.3s，
  热缓存下 exe 重复操作 1MP ~3.5s）；grow_region 位级等价优化；库投票向量化（大库 1.8–2.3×）；
  results.json 体积 −35%；所有结果与改动前 canonical digest 逐位一致
- exe 版 CPU；python 版可选 GPU（RTX 4080 实测图片内重复 44s）

## 已知边界

- **哪些能认、哪些认不了**（AI 生成鉴定，全程离线、不上传）：C2PA 凭证与国标 AIGC 标签
  属元数据——裁剪/重存/转格式会丢，丢了不等于不是 AI 生成；SDXL 隐形水印属像素——抗任意
  偏移的裁剪，抗不了任意比例缩放、JPEG 4:2:0（微信/多数社交平台）；SynthID（Google）与
  各厂商私有水印的检测器不开放，不在覆盖范围。像素模型只作线索：`models/<名>/manifest.json`
  + ONNX 权重放进去即启用（需 onnxruntime），选型用 `cc_aigc_eval.py` 评测后定
- 旧版 doc/ppt 二进制扫描只识别原始 JPEG/PNG 流，重编码过的内嵌图可能漏
- 取证标记是"线索"不是"结论"，请结合证据图人工复核
