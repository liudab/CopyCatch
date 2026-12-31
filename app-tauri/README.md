# CopyCatch 桌面壳（Tauri 2 · macOS + Windows）

> 与 `app/`（Electron 壳）**并存**：两者共用同一份 Python 引擎与同一套
> `ui/`（renderer）代码，输出同构。macOS 用本壳；**Windows 自 2026-12-29 起
> 也切到本壳**（Phase 1 功能全量对齐 + Phase 2 透明磨砂链已落地），Electron 壳保留作回退。

## 为什么另做一个壳

内部评估结论（Rust 重写评估，未随仓库公开）：本项目算力全在 OpenCV C++ / numpy / CUDA 里，
Rust 化的意义在**分发与进程模型**（D 形态），不在算法。实测收益：

| 指标 | Electron 44 | Tauri 2 | 变化 |
|---|---|---|---|
| `.app` 体积 | 509 MB | **222 MB** | −56% |
| `.dmg` 体积 | 200 MB | **90 MB** | −55% |
| 常驻内存（空闲） | 410 MB / 4 进程 | **97 MB / 1 进程** | −76% |
| 页面就绪（M2，热） | 334–355 ms | 291–413 ms | 持平（无优势） |
| 壳初始化 | —（Chromium 启动） | 218–250 ms | — |

结论：**包体与内存是真实收益；启动速度没有可测优势**（Electron 44 已很快）。
剩下 222 MB 的主体是 Python 引擎 onedir（218 MB），换壳不动它。

## 结构

```
app-tauri/
  src/main.rs        Rust 后端：IPC 命令、常驻 server 客户端、media 协议、vibrancy
  ui/                renderer（从 app/renderer 复制）+ tauri-bridge.js
  tauri.conf.json    窗口（无边框/透明/隐藏到 show）、bundle、macOS 配置
  build-mac.sh       一键：cargo 构建 → ditto 拷引擎 → ad-hoc 签名 → dmgbuild 出 DMG
```

### UI 为何能零改动

`ui/tauri-bridge.js` 用 `window.__TAURI__.core.invoke/listen` 造出与 Electron
preload **完全同形**的 `window.api`，所以 `app.js` / `backdrop.js` / `style.css`
原样复用。仅两处平台差异：

1. **拖拽区**：WKWebView 不支持 `-webkit-app-region: drag`（实测
   `CSS.supports` 为 false）→ `#app-topbar` 加 `data-tauri-drag-region`。
2. **磨砂**：不提供 `captureBackdrop`（backdrop.js 首行检测不到即整体停用），
   改用原生 `NSVisualEffectView`（`window-vibrancy` 的 under-window 材质），
   渲染层 `html.mac-vibrancy` 把雾面转半透明露出系统磨砂 —— **零截屏、零调度**，
   天然满足「不许闪烁」的硬约束。

### 引擎进程模型（与 Electron 版对齐）

- 常驻 `copycatch_server`：stdin/stdout JSON-lines（ready / 请求 / 带 id 进度 / result）。
- POSIX 下 `process_group(0)` 派生 → 退出/停止时 `kill(-pid, SIGTERM)` 整组收尸
  （RANSAC 池的 multiprocessing 子进程同组）。
- **崩溃韧性**：App 被 SIGKILL 后管道关闭，server 读 stdin 得 EOF 自行退出，
  实测无孤儿进程。
- 降级链：server 不可用/启动连续失败 → 单次 spawn 引擎（与 Electron 旧路径等价）。

### media 协议

`media://localhost/<percent-encoded 绝对路径>`，Rust 直接读盘并按扩展名给
Content-Type（`register_uri_scheme_protocol("media", ...)`）。

## 构建（macOS）

```bash
# 依赖：rustup（建议 RUSTUP_DIST_SERVER=https://rsproxy.cn）、Xcode CLT、
#       node（tauri CLI 走 npx）、uv venv + dmgbuild
cd app-tauri && ./build-mac.sh
# 产物：target/release/bundle/macos/CopyCatch.app
#       ../dist_app/CopyCatch-1.0.0-tauri-mac-arm64.dmg
```

**不要**用 `tauri build --bundles dmg`：其 resources 拷贝会解引用 dylib 符号
链接（212M→336M），DMG 步骤用 Finder AppleScript 排图标（SSH 会话必超时
-1712）。`build-mac.sh` 用 `ditto` + `dmgbuild` 绕过这两点。

## 端到端验收（无 CDP 的测试钩子）

Tauri 在 macOS 没有 CDP，验收用环境变量门控的注入钩子（生产路径零影响）：

```bash
COPYCATCH_E2E=1 \
COPYCATCH_E2E_INPUT=/path/to/image.png \
COPYCATCH_E2E_OUT=/tmp/cc_e2e.json \
  CopyCatch.app/Contents/MacOS/CopyCatch
# /tmp/cc_e2e.json         → {ok, outdir, resultsPath}
# /tmp/cc_e2e.json.boot    → 页面就绪时刻/DPR/拖拽区/主题类
```

实测（M2）：`mirror_h` 用例 **3091 内点、NCC 1.0、transform_type=mirror_h**，
与 Electron 版同输入同结果。

## 构建与运行（Windows）

```powershell
# 依赖：rustup + MSVC Build Tools、WebView2 运行时（Win11 自带）、node（npx tauri）
cd app-tauri
npx tauri build --no-bundle        # 产物 target/release/copycatch.exe（3.6 MB）
# 引擎按 roots=[resource_dir, repo_root] 查找：仓库根的
#   dist_onedir/copycatch_server/copycatch_server.exe（常驻 server，首选）
#   dist/copycatch_engine.exe（单次 spawn 回退）
```

Windows 专属实现要点：

- **窗口动态创建**：`tauri.windows.conf.json` 把 conf 的 `windows` 置空，
  Rust 在 `setup` 里按 `settings.json` 的 `transparency` 建窗——`transparent`
  只能创建时决定，这样设置页的「透明磨砂」开关在 Windows 真实生效（重启后）。
- **设置迁移**：首次启动从 Electron 的 `%APPDATA%\CopyCatch\settings.json`
  （或 `copycatch`）搬 `zoomFactor` / `transparency`，两边 JSON 同形。
- **media 协议**：Windows/WebView2 走 `http://media.localhost/<encoded>`，
  桥按平台选形态；Rust 侧先在编码态截断 `?`/`#` 再解码（路径含 `#`/`?` 不再被误裁）。
- **平台口径**：`platform` 由 UA 推导（不再硬编码 `darwin`）；文件对话框含 `xlsm`；
  `open_path` 目录走 `explorer`、文件走 `cmd /c start`；`taskkill` 加
  `CREATE_NO_WINDOW`；并发拒绝返回 `{ok:false}`（与 Electron 一致，渲染层不抛）；
  标题栏双击最大化由桥补监听（`data-tauri-drag-region` 无原生双击行为）。
- **权限**：`capabilities/default.json`（`core:default` + `dialog:default`）。

## 端到端验收（Windows）

```powershell
python _bench/tauri_e2e_verify.py                       # 常驻 server 路径，32MP
python _bench/tauri_e2e_verify.py --modes intra `
  --input D:/CodeWork/copycatch/_bench/subset/图片2__000_图片_._.png `
  --expect ba5b5626ec8ece0d,4f53cda18c2baa0c `
  --env COPYCATCH_NO_SERVER=1                            # 单次 spawn 回退路径，1MP
```

脚本起真实窗口 → 注入一次真实检测 → 与 acceptance 基线**逐位比对 canonical 摘要**
→ 命令冒烟（窗口状态/缩放/外观/读写文本/readResults/media 真往返/window-state 事件/
progress 计数/stopDetection）。2026-12-29 实测：32MP `925740b37644ad1c` /
`7b20cab246124782`、1MP `ba5b5626ec8ece0d` / `4f53cda18c2baa0c` **两条路径都逐位等于基线**；
media 图片加载成功（5763×5600）；progress 39/40 条；dpr=2（4K@200%）。

## 透明磨砂截屏链（Windows，Phase 2 已落地）

`src/backdrop.rs`（`#[cfg(windows)]`）1:1 移植 `app/main.js` 的
`capture-backdrop` / `backdrop-move` / `backdrop-refresh`：

- **截屏**：GDI `BitBlt`（`SRCCOPY | CAPTUREBLT`）+ `GetDIBits`（32bpp 自上而下）。
  **实测不需要 DXGI/WGC**：`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 在 GDI
  路径上确实生效——两次抓图做窗口区域差分：排除路径窗口区是明亮桌面（均值 RGB
  236/239/239、近黑 0%），不排除对照是我们自己的深色 UI（21/26/36），**无黑块**。
- **几何全用物理像素自算**：`EnumDisplaySettingsW` 取显示器真实像素与原点（不受进程
  DPI 感知影响）+ `GetClientRect`/`ClientToScreen` 取窗口内容区；外扩 `900×scaleFactor`
  物理像素、缩略图限宽 2560、半分辨率 JPEG78、`PAD_IMG=360`、`physPerImgPx=capW/imgW`。
  4K@200% 实测：窗口物理 440,86 / 2960×1880（=1480×940 逻辑 ×2），
  `appliedCss.x = (capX−winX)/dpr = −760` 逐位符合 `docs/UI复现说明.md` §10。
- **节流与防自激**：进行中互斥 + 1200ms 冷却 + 拖动静默门 800ms（单线程 debounce，
  无轮询）；`refresh`/`move` 按"边界真实变化"过滤（合成事件丢弃）；**无 focus 触发器**，
  失焦（`WindowEvent::Focused(false)`）force 刷新；被拒的尝试不占冷却。
- **降级链**：任何一环失败（几何/截屏/JPEG/未透明）→ 返回 `null` → 渲染层不加
  `backdrop-ready`，雾面退回实底。
- **排障**：`COPYCATCH_BACKDROP_DEBUG=<dir>` 落 `backdrop_meta.json` / `backdrop.jpg` /
  `backdrop_log.jsonl`（渲染层另写 `applied.json`）；`COPYCATCH_BACKDROP_NO_EXCLUDE=1`
  关掉排除属性做对照差分。

### 验收（真机 4K@200%）

```powershell
python _bench/tauri_e2e_verify.py --env COPYCATCH_BACKDROP_DEBUG=<dir>   # 功能 + 磨砂冒烟
python _bench/tauri_frosted_shot.py --wait 7                            # 整屏截图人工核对
```

2026-12-29 实测：基线摘要逐位一致；`captureBackdrop` 返回 1280×720 / `physPerImgPx=3`；
渲染层 `backdrop-ready=true`、画布 2000×1440、CSS 偏移 −760/−583；空闲 7s 只截 1 次（init）。

## 已知差距 / 未做

| 项 | 状态 |
|---|---|
| Windows 透明磨砂（LabPan 截屏链） | **已实现**（见上）；未做 DXGI/WGC——实测 GDI + WDA 足够 |
| 窗口缩放取读 | Tauri 无 zoom 读取 API，读侧返回设置值（本应用缩放仅由下拉驱动，可接受） |
| Ctrl+滚轮缩放 | 未接（Tauri 无 zoom-changed 事件） |
| Windows 打包 | Phase 3 待做：沿用 `installer/` 的 Inno Setup 流水线换 staging 源 + WebView2 检测；当前只有 `--no-bundle` 的 exe |
| DMG 图标排布 | dmgbuild 布局（150,140）/（400,140），与 Finder 手工版观感一致 |
| 开发者签名/公证 | ad-hoc（`--sign -`）；对外分发需 Apple Developer ID + notarize |
