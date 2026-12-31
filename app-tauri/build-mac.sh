#!/usr/bin/env bash
# macOS 打包脚本（Tauri 壳 + Python onedir 引擎 + 签名 + DMG）
#
# 为什么不用 `tauri build --bundles dmg`：
#   ① Tauri 的 resources 拷贝用 fs::copy，会把 onedir 里的 dylib 符号链接
#      解引用成实体文件（212M → 336M）；改用 ditto（保链接）。
#   ② tauri 的 DMG 脚本用 Finder AppleScript 排图标，SSH/无交互会话必超时
#      （AppleEvent -1712）；改用 dmgbuild（纯 hdiutil + Python，已验证可用）。
#
# 用法（在 Mac 上）：./build-mac.sh
set -euo pipefail
cd "$(dirname "$0")"

ROOT="$(cd .. && pwd)"
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"

# 1) 编 Rust 壳并打 .app（不含引擎资源）
npx tauri build --bundles app

APP="target/release/bundle/macos/CopyCatch.app"
[ -d "$APP" ] || { echo "未找到 $APP"; exit 1; }

# 2) 引擎 onedir 用 ditto 拷入（保符号链接，避免体积膨胀）
rm -rf "$APP/Contents/Resources/dist_onedir"
ditto "$ROOT/dist_onedir" "$APP/Contents/Resources/dist_onedir"

# 3) ad-hoc 签名（无开发者证书时的标准做法；接收方首次打开需右键→打开）
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP" && echo "[签名] OK"

# 4) DMG（拖入 Applications 布局）
mkdir -p "$ROOT/dist_app"
cat > /tmp/dmg_settings_cc.py <<EOF
app = "$(pwd)/$APP"
volume_name = "CopyCatch"
format = "UDBZ"
files = [app]
symlinks = {"Applications": "/Applications"}
icon_locations = {"CopyCatch.app": (150, 140), "Applications": (400, 140)}
window_rect = ((300, 300), (560, 320))
default_view = "icon-view"
show_status_bar = False
show_toolbar = False
show_pathbar = False
icon_size = 96
text_size = 13
EOF
DMG="$ROOT/dist_app/CopyCatch-1.0.0-tauri-mac-arm64.dmg"
rm -f "$DMG"
"$ROOT/.venv/bin/dmgbuild" -s /tmp/dmg_settings_cc.py "CopyCatch" "$DMG"

echo "[完成] $DMG"
du -sh "$APP" "$DMG"
