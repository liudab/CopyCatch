'use strict';
/* Tauri 2 桥：用 preload 完全同形的 window.api 复刻 Electron 沙箱桥，
   使 renderer/app.js 与 backdrop.js 零改动运行。

   与 Electron 版的差异（有意）：
   - macOS 不提供 captureBackdrop 的实现（Rust 侧返回 null）：磨砂用系统 vibrancy
     （apply_vibrancy），零截屏零调度；backdrop.js 拿到 null 即保持实底。
     Windows 走 Rust 截屏链（src/backdrop.rs，GDI + WDA_EXCLUDEFROMCAPTURE）。
   - mediaUrl 按平台取协议形态：macOS/WKWebView 用 media://localhost/，
     Windows/WebView2 用 http://media.localhost/（Rust 侧两种都解析）。
   - 标题栏双击最大化：Electron 靠 -webkit-app-region 的原生行为，Tauri 的
     data-tauri-drag-region 不自带双击最大化，这里补一个桥内监听。

   约定：本文件必须在 app.js / backdrop.js 之前加载（index.html 已调整顺序）。 */
(function () {
  if (!window.__TAURI__ || !window.__TAURI__.core) {
    // 非 Tauri 环境（浏览器预览）：不装桥，app.js 自带预览桩会接管
    return;
  }
  var invoke = window.__TAURI__.core.invoke;
  var listen = window.__TAURI__.event.listen;

  // 真实平台（Electron 的 process.platform 同值）：不能写死 'darwin'，
  // 否则 Windows 会被 index.html 误加 html.mac-vibrancy（半透明雾面却无系统磨砂）。
  var ua = (navigator.userAgent || '') + ' ' + (navigator.platform || '');
  var platform = /Windows/i.test(ua) ? 'win32' : (/Mac OS X|Macintosh|MacIntel/i.test(ua) ? 'darwin' : 'linux');
  var mediaBase = platform === 'win32' ? 'http://media.localhost/' : 'media://localhost/';

  // 缩放词表：单一来源在 Rust（get_zoom_presets）。渲染层要求同步 API，
  // 所以先用本地副本，启动后向 Rust 校验一次，不一致就以 Rust 为准。
  var zoomPresets = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4];
  try {
    invoke('get_zoom_presets').then(function (v) {
      if (Array.isArray(v) && v.length && String(v) !== String(zoomPresets)) {
        console.warn('[桥] 缩放词表与 Rust 不一致，改用 Rust 值：', v);
        zoomPresets = v.slice();
      }
    }).catch(function () { /* 保持本地副本 */ });
  } catch (e) { /* 忽略 */ }

  window.api = {
    platform: platform,

    selectSource: function (kind) { return invoke('select_source', { kind: kind }); },
    runDetection: function (opts) { return invoke('run_detection', { opts: opts }); },
    runDbOp: function (opts) { return invoke('run_db_op', { opts: opts }); },
    stopDetection: function () { return invoke('stop_detection'); },
    readResults: function (p) { return invoke('read_results', { path: p }); },
    openPath: function (p) { return invoke('open_path', { path: p }); },

    // 进度事件：payload 已是去掉 id/type 的协议行（与 Electron 版字段一致）
    onProgress: function (cb) {
      listen('progress', function (e) { cb(e.payload); });
    },

    // media 协议：绝对路径 → percent-encoded 送入自定义协议（形态按平台）
    mediaUrl: function (p) {
      return mediaBase + encodeURIComponent(String(p));
    },

    readTextFile: function (p) { return invoke('read_text_file', { path: p }); },
    writeTextFile: function (p, t) { return invoke('write_text_file', { path: p, text: t }); },
    saveConfigPath: function (p) { return invoke('save_config_path', { path: p || null }); },

    windowAction: function (action) { return invoke('window_action', { action: action }); },
    getWindowState: function () { return invoke('window_state'); },
    onWindowState: function (cb) {
      listen('window-state', function (e) { cb(e.payload); });
    },
    getZoom: function () { return invoke('zoom', { value: null }); },
    setZoom: function (z) { return invoke('zoom', { value: z }); },
    getZoomPresets: function () { return zoomPresets.slice(); },

    getAppearance: function () { return invoke('get_appearance'); },
    setTransparency: function (on) { return invoke('set_transparency', { on: !!on }); },

    // 透明磨砂截屏链（Windows，Phase 2）：与 preload 同形。
    // Rust 侧任何失败都返回 null → backdrop.js 不加 backdrop-ready，雾面退回实底。
    captureBackdrop: function (reason) { return invoke('capture_backdrop', { reason: reason || 'refresh' }); },
    onBackdropMove: function (cb) { listen('backdrop-move', function (e) { cb(e.payload); }); },
    onBackdropRefresh: function (cb) { listen('backdrop-refresh', function (e) { cb(e.payload); }); },
  };

  // 标题栏双击最大化（仅 Tauri 侧需要；操作区/按钮不触发）
  document.addEventListener('DOMContentLoaded', function () {
    var bar = document.getElementById('app-topbar');
    if (!bar) return;
    bar.addEventListener('dblclick', function (e) {
      if (e.target.closest('button, input, select, textarea, a, .pop-menu, .topbar-actions, .winctl')) return;
      invoke('window_action', { action: 'toggle-maximize' }).catch(function () { /* 忽略 */ });
    });
  });
})();
