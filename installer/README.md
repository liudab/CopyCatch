# CopyCatch 学术图源核查 — Windows 安装包构建（Tauri 2 壳）

本目录用于生成 Windows x64 安装包（Inno Setup）：

- 产物：`dist_installer/CopyCatch-Setup-1.0.0-x64.exe`（实测 **150.8 MiB**）
- 构建脚本：`installer/build_installer.ps1`（staging + rcedit + ISCC）
- 安装脚本：`installer/CopyCatch.iss`（简体中文界面，Inno Setup 6；含 **WebView2 运行时检测**）
- 冒烟测试：`installer/test_installer.ps1`（静默安装 → 校验 → E2E 钩子跑真实检测 → 卸载）
- 安装包内使用说明：`installer/使用说明.txt`；图标：`installer/assets/CopyCatch.ico`

> 2026-12-29 起 Windows 壳从 Electron 换成 **Tauri 2 + Rust**（`app-tauri/`）；
> Electron 壳（`app/`）保留作回退，不再进安装包。

## 一键构建

```powershell
pwsh -File installer\build_installer.ps1
```

依赖（均为本机现有）：

- `app-tauri/target/release/copycatch.exe`（Tauri 壳；缺失时脚本会先跑 `npx tauri build --no-bundle`）
- `dist/copycatch_engine.exe`（onefile 引擎回退，CPU）
- `dist_onedir/copycatch_server/`（常驻引擎 server onedir，CPU；GUI 首选）
- Inno Setup 6（ISCC.exe）+ electron-builder 缓存里的 rcedit-x64.exe（可选：写中文产品名/版本资源）
- 目标机器需装 **Microsoft Edge WebView2 运行时**（Win11 自带；安装包会在安装前检测，缺失则提示并中止）

版本号取自 `app-tauri/tauri.conf.json` 的 `version`；`-VersionOverride 1.0.1` 可临时覆盖。
缺引擎产物时先在仓库根目录重建三个 PyInstaller 包（见 `app/README.md`）。

## 安装后的目录布局

```text
<安装目录>\                    （默认：%LOCALAPPDATA%\Programs\CopyCatch，免管理员）
  CopyCatch.exe                Tauri 2 壳（3.5 MiB；rcedit 写图标/版本/中文产品名）
  dist\copycatch_engine.exe     onefile 引擎回退
  dist_onedir\copycatch_server\ 常驻引擎（GUI 首选；首次操作懒启动）
  使用说明.txt / VERSION.txt
```

引擎与 `CopyCatch.exe` **同级**（不是 `resources\` 下）：Rust 侧 `search_roots()` 依次查
Tauri 资源目录 → exe 所在目录（及其 `resources\`）→ 仓库根（开发态）。

## 设计选择

- **Tauri 壳 + 内置 CPU 引擎**：安装包不含 Python / torch / CUDA；界面选 GPU 会自动回退 CPU。
  壳本身从 Electron 时代的 ~367 MiB 运行时降到 **3.5 MiB**（无 Chromium 运行时、无 locales、无 koffi）。
- **常驻 server onedir 优先 + onefile 引擎回退**：首次操作由 onedir server 处理（启动 ~0.2–0.3s，之后复用进程）；
  server 不可用时回退 onefile 引擎。安装包不含 `dist/copycatch_server.exe`（与 onedir 重复）。
- **WebView2 检测**：`[Code]` 的 `InitializeSetup`（本版 Inno Setup 6 是**返回 Boolean 的函数**，
  返回 False 即中止）查 HKLM/HKCU 的 `EdgeUpdate\Clients\{F3017226-…}\pv`；缺失时弹窗给出官方下载页。
- **按用户安装（最低权限，免 UAC）**：默认 `{autopf}\CopyCatch` → `%LOCALAPPDATA%\Programs\CopyCatch`；
  安装向导里可切“为所有用户安装”（触发 UAC，装到 Program Files）。
- **未做代码签名**：新机器首次运行可能弹 SmartScreen；正式分发建议签名安装包与 CopyCatch.exe。
- **用户数据不随卸载删除**：`%APPDATA%\com.bohan.copycatch\settings.json`（Tauri）、
  `%USERPROFILE%\.copycatch\featcache`；检测结果在 `%TEMP%\copycatch_<时间戳>`。
  首次启动会从 Electron 时代的 `%APPDATA%\CopyCatch\settings.json` 迁移 `zoomFactor`/`transparency`。

## 冒烟测试（静默安装 → 校验 → 已安装 GUI 跑真实检测 → 卸载）

```powershell
pwsh -File installer\test_installer.ps1
```

Tauri 壳在 Windows 上没有 Electron 的 CDP 端口，冒烟改用壳自带的 E2E 钩子
（`COPYCATCH_E2E` / `_INPUT` / `_OUT` / `_MODES` / `_DEVICE` / `_SMOKE`，与 `_bench/tauri_e2e_verify.py` 同源）。它会：

1. 静默安装到 `installer/_test_install`（`/VERYSILENT /DIR=... /TASKS="!desktopicon" /NOICONS`）；
2. 校验关键文件、exe 版本资源、**无 Electron 残留**（无 `resources\app`、无 `locales`）；
3. 验证安装目录内 onefile 引擎 `--help`；
4. 启动已安装 GUI，跑一次 `intra,forensic` 真实检测 + 命令冒烟（含 **磨砂 `backdrop-ready`** 与 `captureBackdrop` 载荷）；
5. 杀掉进程树确认无残留，再静默卸载并确认清理干净。

2026-12-29 实测：**16/16 PASS**（安装后 148 文件 / 366.4 MiB；`platform=win32`、dpr=2、磨砂就绪、卸载后 0 残留文件）。

## 手工验证要点

- 真实双击安装：中文向导、安装目录、开始菜单/桌面快捷方式、卸载项；首次启动能正常打开窗口并完成一次检测。
- 无 WebView2 的机器：安装向导应弹窗提示并中止（装完也起不来）。
- 透明磨砂：Tauri 壳用 Rust 直调 `SetWindowDisplayAffinity`（`app-tauri/src/backdrop.rs`），
  排障 `COPYCATCH_BACKDROP_DEBUG=<dir>`；若杀毒软件拦截屏幕截图接口，界面会自动退回实底观感。

## 构建日志

- `installer/build_installer.log`（ISCC 输出）
- `installer/test_install_inno.log`（安装日志）/ `test_install_smoke.json`（E2E 返回）/ `test_install_smoke.json.smoke`（命令冒烟）
