'use strict';
const { app, BrowserWindow, ipcMain, dialog, shell, protocol, net, screen } = require('electron');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

const ROOT = path.dirname(__dirname);            // D:\CodeWork\copycatch
const ENGINE_PY = path.join(ROOT, 'copycatch_engine.py');
const ENGINE_EXE = path.join(ROOT, 'dist', 'copycatch_engine.exe');

let win = null;
let runningChild = null;

// media:// 协议：安全地把本地图片/证据图喂给 renderer（file:// 在
// contextIsolation 下受跨源限制，自定义协议最干净）
protocol.registerSchemesAsPrivileged([
  { scheme: 'media', privileges: { stream: true, standard: false, supportFetchAPI: true } },
]);

function engineCommand(device) {
  if (fs.existsSync(ENGINE_EXE)) return { cmd: ENGINE_EXE, prefix: [] };
  const py = process.env.COPYCATCH_PY || 'python';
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
    return { zoomFactor: validZoom(d.zoomFactor) };
  } catch {
    return { zoomFactor: 1 };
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

function createWindow() {
  const current = loadSettings();
  // 窗口尺寸必须服从工作区（DIP 单位）：高 DPI 屏（如 200% 缩放）逻辑桌面
  // 可能只有 ~960×540，固定 1480×940 会把右上角控件顶到屏幕外。窗口与最小
  // 尺寸都按工作区收窄，并居中 —— 保证缩放/三键永远可见。
  const wa = screen.getPrimaryDisplay().workAreaSize;
  const width = Math.min(1480, Math.max(640, wa.width - 16));
  const height = Math.min(940, Math.max(480, wa.height - 16));
  win = new BrowserWindow({
    width, height,
    minWidth: Math.min(1080, width),
    minHeight: Math.min(720, height),
    center: true,
    frame: false,
    autoHideMenuBar: true,
    backgroundColor: '#0f1218',   // = 主题 --bg 实心值：开窗防闪白
    title: 'CopyCatch 学术图源核查',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,   // preload 仅用 ipcRenderer/contextBridge，可全沙箱
      zoomFactor: current.zoomFactor,   // 页面加载前就生效，不先渲 100% 再跳档
    },
  });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));

  // 最大化状态推送：双击标题栏这类不经按钮的路径，图标也不会慢半拍
  const pushWinState = () => {
    if (win && !win.isDestroyed()) {
      win.webContents.send('window-state', { maximized: win.isMaximized() });
    }
  };
  win.on('maximize', pushWinState);
  win.on('unmaximize', pushWinState);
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
  return win.webContents.getZoomFactor();
});

app.whenReady().then(() => {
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
        'jfif', 'pdf', 'docx', 'pptx', 'xlsx', 'doc', 'ppt', 'xls'],
    }],
  });
  return r.canceled ? [] : r.filePaths;
});

function runEngine(args) {
  if (runningChild) return Promise.resolve({ ok: false, error: '已有任务在运行' });
  const outdir = path.join(os.tmpdir(), `copycatch_${Date.now()}`);
  fs.mkdirSync(outdir, { recursive: true });
  const { cmd, prefix } = engineCommand();
  const full = [...prefix, ...args, '--outdir', outdir];

  return new Promise((resolve) => {
    let finished = false;
    const done = (result) => {
      if (!finished) { finished = true; runningChild = null; resolve(result); }
    };
    try {
      runningChild = spawn(cmd, full, { windowsHide: true });
    } catch (err) {
      return done({ ok: false, error: `引擎启动失败: ${err.message}` });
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
      error: `引擎启动失败（${cmd}）: ${err.message}。若未安装引擎 exe，` +
        `需保证 PATH 里有 python，或先运行 npm run build-engine`,
    }));
    runningChild.on('close', (code) => {
      const rp = path.join(outdir, 'results.json');
      if (code === 0 && fs.existsSync(rp)) {
        done({ ok: true, outdir, resultsPath: rp });
      } else {
        done({ ok: false, outdir,
          error: `引擎退出码 ${code}${errBuf ? '\n' + errBuf.slice(-2000) : ''}` });
      }
    });
  });
}

ipcMain.handle('run-detection', async (_e, opts) =>
  runEngine(['--input', opts.input, '--modes', opts.modes.join(','),
    '--device', opts.device || 'auto',
    '--ncc-thr', String(opts.nccThr || 0.8),
    '--min-inliers', String(opts.minInliers || 16)]));

// 特征库操作（来源单元库 v2）：导入/列表/详情/删除/校验/检索/配置模板。
// 检索终验闸阈值与单批模式同源透传（界面运行时覆盖 > 配置文件 > 默认）。
ipcMain.handle('run-db-op', async (_e, opts) => {
  const base = ['--db', opts.dbDir];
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
  if (runningChild) { runningChild.kill(); runningChild = null; }
  return true;
});
