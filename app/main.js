'use strict';
const { app, BrowserWindow, ipcMain, dialog, shell, protocol, net, screen, desktopCapturer, Menu } = require('electron');
const { spawn, spawnSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

// 平台抽象：win32 = LabPan 截屏磨砂 + taskkill 收尸；darwin = 原生 vibrancy
// 磨砂 + 进程组收尸；其余平台按实底窗口 / 普通 kill 走通用路径。
const IS_WIN = process.platform === 'win32';
const IS_MAC = process.platform === 'darwin';
const EXE_EXT = IS_WIN ? '.exe' : '';

const ROOT = path.dirname(__dirname);            // 仓库根；打包后 = Contents/Resources
const ENGINE_PY = path.join(ROOT, 'copycatch_engine.py');
const ENGINE_EXE = path.join(ROOT, 'dist', 'copycatch_engine' + EXE_EXT);
// 常驻引擎服务（P0-B）：优先 onedir，其次 onefile，开发态回落 python 脚本
const SERVER_ONEDIR_EXE = path.join(ROOT, 'dist_onedir', 'copycatch_server', 'copycatch_server' + EXE_EXT);
const SERVER_EXE = path.join(ROOT, 'dist', 'copycatch_server' + EXE_EXT);
const SERVER_PY = path.join(ROOT, 'copycatch_server.py');
const SERVER_START_TIMEOUT = 20000;              // ready 等待上限（首次含导入成本）
const SERVER_MAX_FAILURES = 2;                   // 连续启动失败 N 次后本会话放弃 server

let win = null;
let runningChild = null;

// 常驻 server 状态：首次操作懒启动；崩溃/超时由下次请求重启或回退旧 spawn
let serverProc = null;
let serverReady = false;
let serverStarting = null;                       // 启动中的 Promise<boolean>
let serverOutBuf = '';                           // stdout 行缓冲
let serverErrTail = '';                          // stderr 尾部（错误时附给用户）
let serverFailures = 0;
let serverDisabled = process.env.COPYCATCH_NO_SERVER === '1';
let pendingReq = null;                           // 挂起请求 { id, outdir, settle }
let reqSeq = 0;

// media:// 协议：安全地把本地图片/证据图喂给 renderer（file:// 在
// contextIsolation 下受跨源限制，自定义协议最干净）
protocol.registerSchemesAsPrivileged([
  { scheme: 'media', privileges: { stream: true, standard: false, supportFetchAPI: true } },
]);

function engineCommand(device) {
  if (fs.existsSync(ENGINE_EXE)) return { cmd: ENGINE_EXE, prefix: [] };
  const py = process.env.COPYCATCH_PY || (IS_WIN ? 'python' : 'python3');
  return { cmd: py, prefix: [ENGINE_PY] };
}

// ---------------------------------------------------------------- 显示缩放（预设档）
// 词表与校验区间是单一来源（渲染层的下拉从 preload 的 getZoomPresets 取同一份，
// 不再各写一份——两份必然漂移）。持久化在 userData/settings.json，原子写。
const ZOOM_PRESETS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4];
const ZOOM_MIN = 0.5;
const ZOOM_MAX = 4;

function settingsPath() {
  return path.join(app.getPath('userData'), 'settings.json');
}

function validZoom(v) {
  return (typeof v === 'number' && Number.isFinite(v) && v >= ZOOM_MIN && v <= ZOOM_MAX)
    ? v : 1;   // 越界/坏值一律回落 100%，绝不抛
}

function loadSettings() {
  try {
    const d = JSON.parse(fs.readFileSync(settingsPath(), 'utf-8'));
    return {
      zoomFactor: validZoom(d.zoomFactor),
      // 透明磨砂窗口（LabPan 方案）：窗口透明性只能在创建时决定，改设置需重启
      transparency: d.transparency !== false,
    };
  } catch {
    return { zoomFactor: 1, transparency: true };
  }
}

function saveSettings(patch) {
  const next = { ...loadSettings(), ...patch };
  const f = settingsPath();
  fs.mkdirSync(path.dirname(f), { recursive: true });
  const tmp = f + '.tmp';                       // 原子写：断电不丢整份设置
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2), 'utf-8');
  fs.renameSync(tmp, f);
}

// ---------------------------------------------------------------- 窗口（无边框）
// frame:false —— 标题栏由顶栏兼任（整条可拖拽、双击最大化）；菜单栏不显示但不删
// （autoHideMenuBar，保住 Ctrl+R / F12 这类人工恢复手段）。窗口三键与缩放下拉
// 的真身在下面两条闭集合 IPC 通道里，渲染层只能点名、不能传任意参数。

// ------------------------------------------------ 透明磨砂背景层（LabPan 方案）
// 「透过窗口看到桌面并被模糊」= transparent 窗口 + 主进程截取窗口背后的桌面，
// 磨砂 100% 由 CSS blur 自绘（不用系统 Acrylic/Mica——失焦会被 Windows 降级）。
// 截屏时必须把自己窗口从捕获中排除：Electron 的 setContentProtection 走
// WDA_MONITOR（截屏里留黑块，不能用），因此经 koffi 直调
// SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)。koffi 不可用 / 截屏失败 /
// 设置关闭时整层停用，渲染层雾面退回实底（降级链，见 style.css）。
let winTransparent = false;

let setDisplayAffinity = null;
if (IS_WIN) {
  try {
    const koffi = require('koffi');
    const user32 = koffi.load('user32.dll');
    const fn = user32.func('bool __stdcall SetWindowDisplayAffinity(int64_t hwnd, uint32_t affinity)');
    setDisplayAffinity = (affinity) => {
      if (!win || win.isDestroyed()) return false;
      const buf = win.getNativeWindowHandle();
      const hwnd = buf.length === 4 ? BigInt(buf.readUInt32LE()) : buf.readBigInt64LE();
      return fn(hwnd, affinity);
    };
  } catch { setDisplayAffinity = null; }   // 预编译缺失等：背景层停用，主流程不受影响
}

const WDA_NONE = 0x00;
const WDA_EXCLUDEFROMCAPTURE = 0x11;
const BACKDROP_MARGIN_PX = 900;            // 截屏向四周扩展的物理像素（拖动时有像素可平移）
const BACKDROP_SETTLE_MS = 70;             // 等 DWM 应用排除属性（LabPan §3.1）
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 最近一次截屏的几何（显示器物理坐标系），拖动平移换算用
let lastCapture = null;
// 截屏节流：进行中互斥 + 最小间隔。getSources 在部分机器上带适配器重试
// （一次 1~3s），没有节流时"截屏→系统事件→再截屏"会自激成周期性闪烁。
let captureInFlight = false;
let lastCaptureDoneAt = 0;
const CAPTURE_MIN_INTERVAL_MS = 1200;

ipcMain.handle('capture-backdrop', async (_e, reason) => {
  bdLog('capture-invoked', { reason: reason || null,
    inFlight: captureInFlight, sinceLast: Date.now() - lastCaptureDoneAt,
    dragging: !!dragEndTimer });
  if (dragEndTimer) { bdLog('capture-rejected-dragging', null); return null; }
  if (!win || win.isDestroyed() || !winTransparent || !setDisplayAffinity) return null;
  if (captureInFlight || Date.now() - lastCaptureDoneAt < CAPTURE_MIN_INTERVAL_MS) return null;
  captureInFlight = true;
  try {
    setDisplayAffinity(WDA_EXCLUDEFROMCAPTURE);
    await sleep(BACKDROP_SETTLE_MS);       // 等 DWM 应用排除属性（LabPan §3.1）
    let out = null;
    try {
      // 坐标在排除生效后、紧贴采样时刻读取：读早了拖动刚停时窗口还在动，
      // 截图与坐标错位（用户实测"坐标不对应"的根因之一）
      const bounds = win.getBounds();      // DIP
      const display = screen.getDisplayMatching(bounds);
      const sf = display.scaleFactor;
      // 物理像素尺寸 = bounds(DIP) × scaleFactor。display.size 与 bounds 同为
      // DIP（4K@200% 实测 size=1920×1080、sf=2）——此前误当物理值用，裁剪与
      // 缩放系数整体差 2 倍，截图被拉伸铺进窗口，即"坐标不对应"的根因。
      const physW = Math.round(display.bounds.width * sf);
      const physH = Math.round(display.bounds.height * sf);
      const winX = Math.round((bounds.x - display.bounds.x) * sf);
      const winY = Math.round((bounds.y - display.bounds.y) * sf);
      const winW = Math.round(bounds.width * sf);
      const winH = Math.round(bounds.height * sf);
      const m = Math.round(BACKDROP_MARGIN_PX * sf);
      const capX = Math.max(0, winX - m);
      const capY = Math.max(0, winY - m);
      const capW = Math.min(physW, winX + winW + m) - capX;
      const capH = Math.min(physH, winY + winH + m) - capY;
      if (capW <= 0 || capH <= 0) return null;

      // 缩略图上限 2560px：getSources 缩到请求尺寸，够模糊层用，显著缩短
      // 单次截屏耗时（4K 屏全尺寸在部分机器带适配器重试要 1~3s）
      const thumbW = Math.min(physW, 2560);
      const thumbH = Math.max(1, Math.round(physH * thumbW / physW));
      const sources = await desktopCapturer.getSources({
        types: ['screen'],
        thumbnailSize: { width: thumbW, height: thumbH },
      });
      // 严格匹配显示器：display_id 对不上时只在"仅一个候选"时回落——
      // 多屏回落到 sources[0]（主屏）会把整张图截错屏（坐标错位根因之二）
      let src = sources.find((s) => s.display_id === String(display.id)) || null;
      if (!src && sources.length === 1) src = sources[0];
      if (!src) return null;

      const ts = src.thumbnail.getSize();
      if (ts.width < 2 || ts.height < 2) return null;   // DXGI 不可用等：空缩略图，走降级
      // 缩略图与真实物理尺寸不完全一致时按实际比例补偿裁剪坐标
      const kx = ts.width / physW;
      const ky = ts.height / physH;
      let shot = src.thumbnail.crop({
        x: Math.round(capX * kx), y: Math.round(capY * ky),
        width: Math.max(1, Math.round(capW * kx)), height: Math.max(1, Math.round(capH * ky)),
      });
      // 半分辨率 + JPEG78（LabPan §3.1 性能压缩：背景反正要模糊，画质损失不可见）
      shot = shot.resize({ width: Math.max(1, Math.round(shot.getSize().width / 2)) });
      const imgSize = shot.getSize();
      const jpegB64 = shot.toJPEG(78).toString('base64');

      // 采样后再读一次窗口位置：截的是静态桌面，"窗口此刻在哪"才是要贴的位置
      // （读早了，采样 1~2 秒内挪过窗口就会带着旧坐标错位）
      const bEnd = win.getBounds();
      const winXNow = Math.round((bEnd.x - display.bounds.x) * sf);
      const winYNow = Math.round((bEnd.y - display.bounds.y) * sf);

      // 磨砂层外扩：渲染层画布四周再延 PAD_IMG 图像素，窗口贴屏幕边/刚拖完时
      // 模糊层仍铺满窗口、边缘不淡出（几何同步外扩）。physPerImgPx 动态算：
      // 缩略图被限宽后裁剪图与物理像素不再是恒定 2:1。
      const PAD_IMG = 360;
      const physPerImgPx = capW / imgSize.width;

      // 排障落盘（LabPan LABPAN_CAPTURE_DEBUG 同款）：JPEG + 几何元数据，
      // 用于核对"截到的图"与"窗口在显示器上的位置"是否精确对应
      if (process.env.COPYCATCH_BACKDROP_DEBUG) {
        try {
          const dir = process.env.COPYCATCH_BACKDROP_DEBUG;
          fs.mkdirSync(dir, { recursive: true });
          fs.writeFileSync(path.join(dir, 'backdrop_meta.json'), JSON.stringify({
            at: new Date().toISOString(),
            display: {
              id: display.id, boundsDIP: display.bounds,
              sizePhys: { width: physW, height: physH },   // = bounds × scaleFactor
              sizeElectron: display.size,                  // 实测与 bounds 同为 DIP
              scaleFactor: sf,
            },
            windowBoundsDIP: bounds,
            captureRectPhys: { x: capX, y: capY, w: capW, h: capH },
            windowPosPhys: { x: winX, y: winY },
            sourceDisplayId: src.display_id, sourceMatched: src.display_id === String(display.id),
            thumbSize: ts, sources: sources.map((s) => s.display_id),
            imageAfterResize: imgSize, windowPosPhysAfterSample: { x: winXNow, y: winYNow },
          }, null, 2));
          fs.writeFileSync(path.join(dir, 'backdrop.jpg'), Buffer.from(jpegB64, 'base64'));
        } catch { /* 排障写盘失败不影响主流程 */ }
      }

      lastCapture = {
        displayOriginX: display.bounds.x, displayOriginY: display.bounds.y,
        scaleFactor: sf, capX, capY,
        bx: bEnd.x, by: bEnd.y, bw: bEnd.width, bh: bEnd.height,
      };
      out = {
        dataUrl: 'data:image/jpeg;base64,' + jpegB64,
        imgW: imgSize.width, imgH: imgSize.height, padImg: PAD_IMG,
        physPerImgPx,
        // 有效捕获区（外扩后，显示器物理像素），渲染层画布与此一一对应
        capX: capX - PAD_IMG * physPerImgPx,
        capY: capY - PAD_IMG * physPerImgPx,
        capW: capW + PAD_IMG * physPerImgPx * 2,
        capH: capH + PAD_IMG * physPerImgPx * 2,
        // 真实（未外扩）捕获区与显示器边界：渲染层覆盖度判定用——窗口仍在
        // 真实区内 = 纯平移已精确，无需重截（免闪烁）；贴屏幕边一侧的外侧
        // 本就无桌面，合成延伸即正确内容，不算覆盖不足
        realCapX: capX, realCapY: capY, realCapW: capW, realCapH: capH,
        dispX: 0, dispY: 0, dispW: physW, dispH: physH,
        winX: winXNow, winY: winYNow,
        debugDir: process.env.COPYCATCH_BACKDROP_DEBUG || null,
      };
    } finally {
      setDisplayAffinity(WDA_NONE);        // 恢复（失败无害：属性本来就该是 NONE）
    }
    return out;                            // 静默失败 null：渲染层保持实底（降级链）
  } catch (err) {
    bdLog('capture-error', { message: err && err.message });
    return null;
  } finally {
    captureInFlight = false;
    lastCaptureDoneAt = Date.now();
    // 截屏期间发生的真实变化（拖动/缩放）补发一次刷新，渲染层冷却会自动隔开
    if (refreshQueued) {
      const reason = refreshQueued;
      refreshQueued = false;
      bdLog('refresh-queued-flush', { reason });
      if (win && !win.isDestroyed() && winTransparent) {
        win.webContents.send('backdrop-refresh', reason);
      }
    }
  }
});

// 拖动中不重截屏：只把窗口的显示器物理坐标原样推给渲染层，换算 CSS 偏移
// 由渲染层用自己实测的 devicePixelRatio 完成（主进程不猜 dpr——zoom 档变化
// 时主进程的 scaleFactor×zoomFactor 推断可能与真实 dpr 漂移，实测更准）。
// 只转发"真实位移"：截屏的排除属性切换会引发无位移的合成 move/moved 事件，
// 不滤掉会自激成周期性重截（用户实测约 3 秒闪一次，冷却只是限速、滤因才断链）。
let lastMoveBounds = null;
// 拖动静默门：最后一次真实移动后 800ms 内一律拒绝截屏。慢速拖动中 350ms 的
// 微停顿会骗过渲染层静默期（实测：拖动中每 ~3s 闪一次 = 微停顿截屏+冷却到期
// 的周期），真实拖动结束只能由这个计时器判定并补一次截屏。
const DRAG_IDLE_MS = 800;
let dragEndTimer = null;
function noteRealMovement() {
  if (dragEndTimer) clearTimeout(dragEndTimer);
  dragEndTimer = setTimeout(() => {
    dragEndTimer = null;
    requestBackdropRefresh('drag-end');
  }, DRAG_IDLE_MS);
}
function sendBackdropMove() {
  if (!win || win.isDestroyed() || !winTransparent || !lastCapture) return;
  const b = win.getBounds();
  if (lastMoveBounds && lastMoveBounds.x === b.x && lastMoveBounds.y === b.y) {
    bdLog('move-dropped-synthetic', null);
    return;
  }
  lastMoveBounds = { x: b.x, y: b.y };
  noteRealMovement();
  bdLog('move-forwarded', { x: b.x, y: b.y });
  const sf = lastCapture.scaleFactor;
  win.webContents.send('backdrop-move', {
    winX: Math.round((b.x - lastCapture.displayOriginX) * sf),
    winY: Math.round((b.y - lastCapture.displayOriginY) * sf),
  });
}

// 背景重截时机（LabPan §3.4）：拖动停止 / 缩放停止 / 聚焦 / 缩放档变化。
// 同样按"真实变化"过滤：与上次截屏时边界相同 = 合成事件，忽略（断自激链）；
// 截屏进行中的真实变化先挂起，截完补发一次。禁止任何周期轮询（§8 红线）。
let refreshQueued = false;
// 触发链日志：排障自激循环用（COPYCATCH_BACKDROP_DEBUG 开启时追加 jsonl）
function bdLog(kind, info) {
  if (!process.env.COPYCATCH_BACKDROP_DEBUG) return;
  try {
    const dir = process.env.COPYCATCH_BACKDROP_DEBUG;
    fs.mkdirSync(dir, { recursive: true });
    fs.appendFileSync(path.join(dir, 'backdrop_log.jsonl'),
      JSON.stringify({ at: Date.now(), kind, ...info }) + '\n');
  } catch { /* 日志失败不影响主流程 */ }
}
// 重截请求：reason ∈ drag-end / resize / zoom。渲染层按"覆盖度"决定是否真截
// （窗口仍在已截区域内 + 缩放未变 = 纯平移已精确，不截屏不闪烁）。
// 没有任何 focus 触发器——重新聚焦重截即点击闪烁的来源（用户实测没必要）。
function requestBackdropRefresh(reason, force) {
  if (!win || win.isDestroyed() || !winTransparent) return;
  if (!force && lastCapture) {
    const b = win.getBounds();
    if (b.x === lastCapture.bx && b.y === lastCapture.by
        && b.width === lastCapture.bw && b.height === lastCapture.bh) {
      bdLog('refresh-dropped-synthetic', { reason, bounds: b });
      return;
    }
  }
  bdLog('refresh-accepted', { reason, force: !!force });
  if (captureInFlight) { refreshQueued = reason || 'drag-end'; return; }
  win.webContents.send('backdrop-refresh', reason || 'drag-end');
}

function createWindow() {
  const current = loadSettings();
  // 窗口尺寸必须服从工作区（DIP 单位）：高 DPI 屏（如 200% 缩放）逻辑桌面
  // 可能只有 ~960×540，固定 1480×940 会把右上角控件顶到屏幕外。窗口与最小
  // 尺寸都按工作区收窄，并居中 —— 保证缩放/三键永远可见。
  const wa = screen.getPrimaryDisplay().workAreaSize;
  const width = Math.min(1480, Math.max(640, wa.width - 16));
  const height = Math.min(940, Math.max(480, wa.height - 16));
  // 透明磨砂：win32 走 LabPan 截屏自绘（backdrop.js），darwin 走系统原生
  // vibrancy（渲染层 html.mac-vibrancy 雾面降半透明露出系统磨砂，零截屏零闪烁）
  winTransparent = current.transparency && (IS_WIN || IS_MAC);
  win = new BrowserWindow({
    width, height,
    minWidth: Math.min(1080, width),
    minHeight: Math.min(720, height),
    center: true,
    frame: false,
    autoHideMenuBar: true,
    transparent: winTransparent,           // 透明磨砂：窗口透出桌面
    backgroundColor: winTransparent ? '#00000000' : '#0f1218',   // 实底模式防闪白
    ...(IS_MAC ? { vibrancy: 'under-window', visualEffectState: 'active' } : {}),
    show: false,                           // 首帧画完再显示，透明模式避免开局闪桌面
    title: 'CopyCatch 学术图源核查',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,   // preload 仅用 ipcRenderer/contextBridge，可全沙箱
      zoomFactor: current.zoomFactor,   // 页面加载前就生效，不先渲 100% 再跳档
    },
  });
  win.once('ready-to-show', () => win.show());
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));

  // 最大化状态推送：双击标题栏这类不经按钮的路径，图标也不会慢半拍
  const pushWinState = () => {
    if (win && !win.isDestroyed()) {
      win.webContents.send('window-state', { maximized: win.isMaximized() });
    }
  };
  win.on('maximize', pushWinState);
  win.on('unmaximize', pushWinState);

  // 透明磨砂背景层的事件驱动刷新（'move' 在 Windows 上拖动中连续触发）。
  // 仅 win32：mac 用系统 vibrancy，无截屏无重截调度，全部事件休眠。
  // 注意没有 'focus' 触发器：截屏过程（排除属性切换）本身可能引发焦点事件，
  // 会自激成"截屏→focus→再截屏"周期循环（用户实测约 3 秒闪一下）。
  // 重新聚焦的刷新由渲染层用 blur→focus 状态沿判定，见 backdrop.js。
  if (IS_WIN) {
    win.on('move', sendBackdropMove);
    win.on('moved', () => requestBackdropRefresh('drag-end'));
    win.on('resized', () => requestBackdropRefresh('resize'));
    // 失焦截屏（主刷新机制）：OS 级窗口失焦才触发——渲染层元素焦点变化
    // （点按钮/输入框）不会到这里。force 绕过"边界未变=合成事件"过滤：
    // 失焦刷新的目的是新鲜度，位置没变也要截（桌面背后可能已变）。
    win.on('blur', () => requestBackdropRefresh('blur', true));
    if (win.webContents) {
      // Ctrl+滚轮改缩放：dpr 变了，强制重截（边界没变也必须重截）
      win.webContents.on('zoom-changed', () => requestBackdropRefresh('zoom', true));
    }
  }
}

const WINDOW_ACTIONS = new Set(['minimize', 'toggle-maximize', 'close']);

ipcMain.handle('window-action', (_e, action) => {
  if (!WINDOW_ACTIONS.has(action)) {
    throw new Error(`未知的窗口动作：${String(action)}`);   // 闭集合：只能点名
  }
  if (!win || win.isDestroyed()) return false;
  if (action === 'minimize') win.minimize();
  else if (action === 'toggle-maximize') win.isMaximized() ? win.unmaximize() : win.maximize();
  else win.close();
  return true;
});

ipcMain.handle('window-state', () => ({
  maximized: !!(win && !win.isDestroyed() && win.isMaximized()),
}));

// 透明磨砂开关（设置页）：窗口透明性只能在创建时决定，这里只持久化，重启生效
ipcMain.handle('get-appearance', () => ({ transparency: winTransparent }));
ipcMain.handle('set-transparency', (_e, on) => {
  saveSettings({ transparency: !!on });
  return true;
});

// 读当前实际 zoomFactor（Ctrl+滚轮改过也如实报），或传 preset 数字设档
ipcMain.handle('zoom', (_e, value) => {
  if (!win || win.isDestroyed()) return 1;
  if (value === undefined) return win.webContents.getZoomFactor();
  const z = Number(value);
  if (!Number.isFinite(z) || z < ZOOM_MIN || z > ZOOM_MAX) {
    throw new Error(`zoom 必须是 ${ZOOM_MIN}..${ZOOM_MAX} 之间的数：${String(value)}`);
  }
  saveSettings({ zoomFactor: z });
  win.webContents.setZoomFactor(z);
  requestBackdropRefresh('zoom', true);    // 缩放档变了，背景层几何需重算+重截
  return win.webContents.getZoomFactor();
});

app.whenReady().then(() => {
  // macOS 应用菜单：无边框窗口不自带菜单，但 Cmd+Q / 编辑键（Cmd+C/V/X/A）
  // / Cmd+R / devtools 由菜单提供，缺了连输入框复制粘贴都不工作。
  if (IS_MAC) {
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      { role: 'appMenu' },
      { role: 'editMenu' },
      { role: 'viewMenu' },
      { role: 'windowMenu' },
    ]));
  }
  protocol.handle('media', (request) => {
    const u = new URL(request.url);
    // media:///D:/path/to/file.png  （路径整体放在 pathname，Windows 盘符）
    let p = decodeURIComponent(u.pathname.replace(/^\/([A-Za-z]:)/, '$1'));
    if (!fs.existsSync(p)) {
      p = decodeURIComponent(u.pathname.replace(/^\//, ''));
    }
    return net.fetch('file:///' + p.replace(/\\/g, '/'));
  });
  createWindow();
});

app.on('window-all-closed', () => app.quit());

// 退出清理（P0-B）：常驻 server / 旧 spawn 引擎都按整棵进程树收尸——
// win32 用 taskkill /T /F（避免 PyInstaller onedir 的 DLL/文件锁残留）；
// POSIX 用进程组 kill（server 以 detached 派生自成组长，RANSAC 池的
// multiprocessing 子进程同组，一组 SIGTERM 全收）。窗口关闭 -> app.quit ->
// before-quit；主进程异常退出时 process.exit 同步兜底一次（重复收尸无害）。
app.on('before-quit', () => shutdownChildren());
process.on('exit', () => {
  for (const p of [serverProc, runningChild]) {
    if (!p || !p.pid) continue;
    try {
      if (IS_WIN) {
        spawnSync('taskkill', ['/PID', String(p.pid), '/T', '/F'],
          { windowsHide: true, stdio: 'ignore' });
      } else {
        process.kill(-p.pid, 'SIGKILL');   // 组长 = server 自身（detached 派生）
      }
    } catch { /* 已退出/组不存在 */ }
  }
});

// ---------------------------------------------------------------- IPC

ipcMain.handle('select-source', async (_e, kind) => {
  if (kind === 'dir') {
    const r = await dialog.showOpenDialog(win, { properties: ['openDirectory'] });
    return r.canceled ? null : r.filePaths[0];
  }
  const r = await dialog.showOpenDialog(win, {
    properties: ['openFile', 'multiSelections'],
    filters: [{
      name: '图片与文档',
      extensions: ['jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp', 'tif', 'tiff',
        'jfif', 'pdf', 'docx', 'pptx', 'xlsx', 'xlsm', 'doc', 'ppt', 'xls'],
    }],
  });
  return r.canceled ? [] : r.filePaths;
});

// ------------------------------------------------ 引擎常驻服务（P0-B）
// 每次操作都 spawn 一次引擎要付 Python 解释器 / onefile 解包的启动税（实测
// 0.3~2.3s）。改为首次操作时懒启动一个常驻 copycatch_server.py（stdin/stdout
// JSON-lines）：之后每次操作只发一行请求；进度行原样转发 renderer，结果与旧
// spawn 路径返回值一致。server 不可用 / 启动失败 / 中途崩溃都回退旧 spawn。
// 协议：copycatch_server.py 头部注释 + perf_research/P0_SERVER_NOTES.md。

function serverCommand() {
  if (serverDisabled) return null;
  if (fs.existsSync(SERVER_ONEDIR_EXE)) return { cmd: SERVER_ONEDIR_EXE, prefix: [] };
  if (fs.existsSync(SERVER_EXE)) return { cmd: SERVER_EXE, prefix: [] };
  if (fs.existsSync(SERVER_PY)) {
    const py = process.env.COPYCATCH_PY || (IS_WIN ? 'python' : 'python3');
    return { cmd: py, prefix: [SERVER_PY] };
  }
  return null;
}

// 收进程树：win32 的 /T 连 server 的 RANSAC 进程池子进程一起杀，/F 防
// PyInstaller onedir 的 DLL/可执行文件锁；POSIX 上 server 以 detached 派生
// 自成进程组长，负 pid = 整组 SIGTERM（池子 multiprocessing 子进程同组）。
function killTree(child) {
  if (!child) return;
  try {
    if (IS_WIN && child.pid) {
      spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'],
        { windowsHide: true, stdio: 'ignore' });
      return;
    }
    if (!IS_WIN && child.pid) {
      process.kill(-child.pid, 'SIGTERM');
      return;
    }
  } catch { /* 组不存在等：回落普通 kill */ }
  try { child.kill(); } catch { /* 已退出 */ }
}

function stopServer() {
  const p = serverProc;
  serverProc = null;
  serverReady = false;
  serverStarting = null;
  serverOutBuf = '';
  if (!p) return;
  try { p.stdin.end(); } catch { /* 已断开 */ }
  killTree(p);
}

function stopCurrent() {
  if (pendingReq) {
    const req = pendingReq;
    pendingReq = null;
    req.settle({ ok: false, outdir: req.outdir, error: '已停止' });
    stopServer();                       // 只有正在跑 server 请求时才需要杀
  }
  if (runningChild) { killTree(runningChild); runningChild = null; }
}

// 应用退出：窗口关闭 -> app.quit -> before-quit；异常退出走 process.exit 兜底。
function shutdownChildren() {
  if (runningChild) { killTree(runningChild); runningChild = null; }
  if (pendingReq) {
    const req = pendingReq;
    pendingReq = null;
    req.settle({ ok: false, outdir: req.outdir, error: '应用退出' });
  }
  stopServer();
}

function forwardProgress(msg) {
  if (msg.id === undefined || msg.id === null) return;   // 只转发带 id 的协议行
  if (pendingReq && pendingReq.id === msg.id) pendingReq.progressSeen = true;
  if (!win || win.isDestroyed()) return;
  const { id, type, ...rest } = msg;                     // 去掉 id/type，字段同旧协议
  win.webContents.send('progress', rest);
}

function resolveServerResult(msg) {
  const req = pendingReq;
  if (!req) return;                                      // 迟到/无主的回包
  if (msg.id !== undefined && msg.id !== null && msg.id !== req.id) return;
  pendingReq = null;
  if (msg.ok) {
    const outdir = msg.outdir || req.outdir;
    const resultsPath = msg.resultsPath || path.join(outdir, 'results.json');
    if (!fs.existsSync(resultsPath)) {
      req.settle({ ok: false, outdir, error: '结果文件缺失: ' + resultsPath });
      return;
    }
    req.settle({ ok: true, outdir, resultsPath });
    return;
  }
  req.settle({ ok: false, outdir: msg.outdir || req.outdir,
    error: msg.error || '引擎执行失败' });
}

function startServer() {
  if (serverReady && serverProc) return Promise.resolve(true);
  if (serverStarting) return serverStarting;
  if (serverDisabled) return Promise.resolve(false);
  const spec = serverCommand();
  if (!spec) { serverDisabled = true; return Promise.resolve(false); }

  serverStarting = new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      if (timer) { clearTimeout(timer); timer = null; }
      serverStarting = null;
      if (ok) {
        serverFailures = 0;
      } else {
        serverFailures += 1;
        if (serverFailures >= SERVER_MAX_FAILURES) serverDisabled = true;
        stopServer();                    // 收尸；下次请求回落旧 spawn 路径
      }
      resolve(ok);
    };
    let child;
    try {
      // detached(POSIX)：server 自成进程组长，退出时整组收尸（含 RANSAC 池）
      child = spawn(spec.cmd, spec.prefix,
        { windowsHide: true, detached: !IS_WIN, stdio: ['pipe', 'pipe', 'pipe'] });
    } catch (err) {
      serverErrTail = 'server 启动失败（' + spec.cmd + '）: ' + err.message;
      finish(false);
      return;
    }
    serverProc = child;
    serverReady = false;
    serverOutBuf = '';
    serverErrTail = '';
    child.stdin.on('error', () => { /* 管道断开由 exit/请求路径统一处理 */ });
    child.stdout.on('data', (d) => {
      serverOutBuf += d.toString('utf-8');
      let nl;
      while ((nl = serverOutBuf.indexOf('\n')) >= 0) {
        const line = serverOutBuf.slice(0, nl).trim();
        serverOutBuf = serverOutBuf.slice(nl + 1);
        if (!line) continue;
        let msg;
        try { msg = JSON.parse(line); } catch { continue; }  // 引擎子进程日志行，忽略
        if (msg && msg.type === 'ready') {
          serverReady = true;
          finish(true);
        } else if (msg && (msg.type === 'result' || msg.type === 'error')) {
          resolveServerResult(msg);
        } else if (msg && msg.stage !== undefined) {
          forwardProgress(msg);
        }
      }
    });
    child.stderr.on('data', (d) => {
      serverErrTail = (serverErrTail + d.toString('utf-8')).slice(-4000);
    });
    child.on('error', (err) => {
      serverErrTail = 'server 启动失败（' + spec.cmd + '）: ' + err.message;
      finish(false);
    });
    child.on('exit', (code, signal) => {
      serverProc = null;
      serverReady = false;
      serverOutBuf = '';
      if (!settled) finish(false);
      const req = pendingReq;
      if (!req) return;
      pendingReq = null;
      const errText = '引擎服务意外退出（code ' + code
        + (signal ? ', ' + signal : '') + '）'
        + (serverErrTail ? '\n' + serverErrTail.slice(-2000) : '');
      const fail = () => req.settle({ ok: false, outdir: req.outdir, error: errText });
      // 一条进度都没收到就退出：多半是启动/传输竞态（或外部误杀），自动重启
      // server（已停用则回落旧 spawn）重试一次，避免白点一次；已经收到进度的
      // （引擎跑到一半崩）不重跑，防止重复计算。
      if (!req.progressSeen && !req.retried) {
        req.retried = true;
        const next = serverDisabled
          ? runEngineSpawn(req.args, req.outdir)
          : runEngineServer(req.args, req.outdir, true);
        next.then(req.settle, fail);
      } else {
        fail();
      }
    });
    timer = setTimeout(() => finish(false), SERVER_START_TIMEOUT);
  });
  return serverStarting;
}

function runEngineServer(args, outdirArg, retried) {
  const outdir = outdirArg || path.join(os.tmpdir(), 'copycatch_' + Date.now());
  return startServer().then((ok) => {
    // ready 之后 server 也可能已经死掉（外部误杀/崩溃，exit 事件尚未派发）：
    // 直接回落旧 spawn，避免把请求写给僵死管道。
    if (!ok || !serverProc || !serverReady
        || serverProc.exitCode !== null || serverProc.signalCode !== null
        || serverProc.stdin.destroyed) {
      stopServer();
      return runEngineSpawn(args, outdir);
    }
    return new Promise((resolve) => {
      if (pendingReq) { resolve({ ok: false, error: '已有任务在运行' }); return; }
      const id = 'req-' + (++reqSeq);
      let settled = false;
      const settle = (result) => {
        if (settled) return;
        settled = true;
        if (pendingReq && pendingReq.id === id) pendingReq = null;
        resolve(result);
      };
      pendingReq = {
        id, outdir, settle, args,
        retried: !!retried,
        progressSeen: false,           // 收到过本请求进度 = 引擎确实开跑
      };
      try {
        serverProc.stdin.write(JSON.stringify(
          { id, args: [...args, '--outdir', outdir] }) + '\n');
      } catch (err) {
        pendingReq = null;
        settle({ ok: false, outdir,
          error: '向引擎服务发送请求失败: ' + err.message });
        stopServer();
      }
    });
  });
}

// 旧路径：每次操作 spawn 一次引擎。保留为 server 不可用时的回退（行为与
// P0-B 之前一致：进度行原样转发、进程退出后按 results.json 判定结果）。
function runEngineSpawn(args, outdirArg) {
  const outdir = outdirArg || path.join(os.tmpdir(), 'copycatch_' + Date.now());
  fs.mkdirSync(outdir, { recursive: true });
  const { cmd, prefix } = engineCommand();
  const full = [...prefix, ...args, '--outdir', outdir];

  return new Promise((resolve) => {
    let finished = false;
    const done = (result) => {
      if (!finished) { finished = true; runningChild = null; resolve(result); }
    };
    try {
      runningChild = spawn(cmd, full, { windowsHide: true, detached: !IS_WIN });
    } catch (err) {
      return done({ ok: false, error: '引擎启动失败: ' + err.message });
    }
    let buf = '';
    runningChild.stdout.on('data', (d) => {
      buf += d.toString('utf-8');
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        try {
          const msg = JSON.parse(line);
          if (win && !win.isDestroyed()) win.webContents.send('progress', msg);
        } catch { /* 非 JSON 行当日志 */ }
      }
    });
    let errBuf = '';
    runningChild.stderr.on('data', (d) => { errBuf += d.toString('utf-8'); });
    runningChild.on('error', (err) => done({
      ok: false,
      error: '引擎启动失败（' + cmd + '）: ' + err.message + '。若未安装引擎 exe，' +
        '需保证 PATH 里有 python，或先运行 npm run build-engine',
    }));
    runningChild.on('close', (code) => {
      const rp = path.join(outdir, 'results.json');
      if (code === 0 && fs.existsSync(rp)) {
        done({ ok: true, outdir, resultsPath: rp });
      } else {
        done({ ok: false, outdir,
          error: '引擎退出码 ' + code + (errBuf ? '\n' + errBuf.slice(-2000) : '') });
      }
    });
  });
}

function runEngine(args) {
  if (runningChild || pendingReq) {
    return Promise.resolve({ ok: false, error: '已有任务在运行' });
  }
  if (serverDisabled) return runEngineSpawn(args);
  return runEngineServer(args).catch((err) => {
    // 只有请求还没真正建立时才回落旧 spawn，避免同一操作执行两次
    if (pendingReq || runningChild) {
      return { ok: false, error: '引擎内部错误: '
        + (err && err.message ? err.message : err) };
    }
    return runEngineSpawn(args);
  });
}

// 设置页选定的 TOML：只在路径存在时透传 --config（引擎对不存在的配置文件会直接报错退出，
// 静默回退会掩盖用户的拼写错误；这里不传 = 明确使用内置默认）。
function configArgs(p) {
  return (typeof p === 'string' && p && fs.existsSync(p)) ? ['--config', p] : [];
}

// 数据核查运行时覆盖（设置页 → 这里 → 引擎 CLI；与 ncc-thr 同优先级模型）。
// 只传正整数/真值，缺省即"不覆盖"，由配置文件或内置默认接手。
function excelArgs(opts) {
  const a = [];
  const add = (flag, v) => {
    const n = Number(v);
    if (Number.isFinite(n) && n > 0) a.push(flag, String(Math.round(n)));
  };
  add('--excel-min-relation', opts.excelMinRelation);
  add('--excel-min-stats', opts.excelMinStats);
  add('--excel-min-drift', opts.excelMinDrift);
  add('--excel-max-findings', opts.excelMaxFindings);
  if (opts.excelCsv === true) a.push('--excel-csv');
  return a;
}

ipcMain.handle('run-detection', async (_e, opts) =>
  runEngine(['--input', opts.input, '--modes', opts.modes.join(','),
    '--device', opts.device || 'auto',
    '--ncc-thr', String(opts.nccThr || 0.8),
    '--min-inliers', String(opts.minInliers || 16),
    ...configArgs(opts.config), ...excelArgs(opts)]));

// 特征库操作（来源单元库 v2）：导入/列表/详情/删除/校验/检索/配置模板。
// 检索终验闸阈值与单批模式同源透传（界面运行时覆盖 > 配置文件 > 默认）。
ipcMain.handle('run-db-op', async (_e, opts) => {
  const base = ['--db', opts.dbDir, ...configArgs(opts.config)];
  switch (opts.op) {
    case 'import': {
      const args = [...base, '--db-import', opts.input];
      if (opts.sourceName) args.push('--source-name', opts.sourceName);
      if (opts.sourceId) args.push('--source-id', opts.sourceId);
      return runEngine(args);
    }
    case 'sources': return runEngine([...base, '--db-sources']);
    case 'detail': return runEngine([...base, '--db-source-detail', opts.sourceId]);
    case 'remove': return runEngine([...base, '--db-remove', opts.sourceId]);
    case 'verify': return runEngine([...base, '--db-verify']);
    case 'query':
      return runEngine([...base, '--db-query', opts.input,
        '--top-k', String(opts.topK || 8),
        '--ncc-thr', String(opts.nccThr || 0.8),
        '--min-inliers', String(opts.minInliers || 16)]);
    case 'write-config': return runEngine(['--write-config', opts.path]);
    default: return Promise.resolve({ ok: false, error: '未知库操作 ' + opts.op });
  }
});

// 设置页：配置文件读写（TOML 文本）
ipcMain.handle('read-text-file', async (_e, p) => {
  try { return { ok: true, text: fs.readFileSync(p, 'utf-8') }; }
  catch (err) { return { ok: false, error: err.message }; }
});
ipcMain.handle('write-text-file', async (_e, p, text) => {
  try { fs.writeFileSync(p, text, 'utf-8'); return { ok: true }; }
  catch (err) { return { ok: false, error: err.message }; }
});
ipcMain.handle('save-config-path', async (_e, p) => {
  const r = await dialog.showSaveDialog(win, {
    title: '选择或新建配置文件',
    defaultPath: p || 'copycatch.toml',
    filters: [{ name: 'TOML 配置', extensions: ['toml'] }],
  });
  return r.canceled ? null : r.filePath;
});

ipcMain.handle('read-results', async (_e, p) =>
  JSON.parse(fs.readFileSync(p, 'utf-8')));

ipcMain.handle('open-path', async (_e, p) => shell.openPath(p));

ipcMain.handle('stop-detection', async () => {
  stopCurrent();                       // server 请求会 taskkill 进程树；旧 spawn 同收
  return true;
});
