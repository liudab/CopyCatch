'use strict';
const { app, BrowserWindow, ipcMain, dialog, shell, protocol, net } = require('electron');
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

function createWindow() {
  win = new BrowserWindow({
    width: 1480, height: 940, minWidth: 1080, minHeight: 720,
    backgroundColor: '#10141c',
    title: 'CopyCatch 学术图源核查',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,   // preload 仅用 ipcRenderer/contextBridge，可全沙箱
    },
  });
  win.setMenuBarVisibility(false);
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
}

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
