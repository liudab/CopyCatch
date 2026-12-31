// Electron 截图验证：加载真实渲染器 + 假桥，注入 results.json，截取证页
// 用法：cd app && npx electron ../_bench/forensic_ref/gui_shot.js
const { app, BrowserWindow, protocol, net } = require('electron');
const path = require('path'); const fs = require('fs');
const ROOT = path.resolve(__dirname, '../..');
const RESULTS = path.join(ROOT, '_bench/forensic_ref/gui_out/results.json');
const LOG = path.join(__dirname, 'gui_shot.log');
const log = (...a) => { fs.appendFileSync(LOG, a.join(' ') + '\n'); };
try { fs.unlinkSync(LOG); } catch (e) { /* ok */ }
setTimeout(() => { log('TIMEOUT: watchdog exit'); app.exit(2); }, 60000).unref();

// 与 app/main.js 相同的 media:// 协议注册（缩略图/证据图靠它喂给渲染层）
protocol.registerSchemesAsPrivileged([
  { scheme: 'media', privileges: { stream: true, standard: false, supportFetchAPI: true } },
]);

app.whenReady().then(async () => {
  protocol.handle('media', (request) => {
    const u = new URL(request.url);
    let p = decodeURIComponent(u.pathname.replace(/^\/([A-Za-z]:)/, '$1'));
    const url = 'file:///' + p.replace(/\\/g, '/');
    const resp = net.fetch(url);
    resp.then((r) => log('media', r.status, url), (e) => log('media ERR', e.message, url));
    return resp;
  });
  // 离屏渲染：隐藏窗口不加载图片、可见窗口 capturePage 报 UnknownVizError（本机 GPU 合成器）
  const win = new BrowserWindow({ width: 1380, height: 1900, show: false,
    webPreferences: { preload: path.join(__dirname, 'gui_fake_preload.js'), contextIsolation: true, sandbox: false, offscreen: true } });
  const errs = [];
  win.webContents.on('console-message', (_e, _l, msg) => { if (/error/i.test(msg)) errs.push(msg); });
  await win.loadFile(path.join(ROOT, 'app/renderer/index.html'));
  log('loaded');
  await new Promise((r) => setTimeout(r, 500));
  await win.webContents.executeJavaScript(`(async () => {
    const r = await api.readResults(${JSON.stringify(RESULTS)});
    state.outdir = ${JSON.stringify(path.dirname(RESULTS))};
    state.results = r; state.assets.clear();
    for (const a of r.assets) state.assets.set(a.asset_id, a);
    renderAll(); showTab('forensic');
  })()`);
  log('rendered');
  // 缩略图经 media:// 协议异步加载：轮询到全部完成或超时（固定等 1.5s 在机器忙时会误报 0/10）
  const thumbState = () => win.webContents.executeJavaScript(
    "(() => { const t = [...document.querySelectorAll('#page-forensic img.thumb')];" +
    " return { n: t.length, ok: t.filter((i) => i.complete && i.naturalWidth > 0).length, src: t[0] && t[0].getAttribute('src') }; })()");
  let ts = await thumbState();
  const t0 = Date.now();
  while (ts.ok < ts.n && Date.now() - t0 < 15000) {
    await new Promise((r) => setTimeout(r, 500));
    ts = await thumbState();
  }
  log('thumbs', ts.ok + '/' + ts.n, 'after', Date.now() - t0, 'ms; first src:', ts.src);
  const n = await win.webContents.executeJavaScript(
    "document.querySelectorAll('#page-forensic .f-item').length + ' items, chips=' + document.querySelectorAll('#page-forensic .id-chip').length") +
    ', thumbs loaded=' + ts.ok + '/' + ts.n;
  const img = await win.webContents.capturePage();
  fs.writeFileSync(path.join(__dirname, 'gui_forensic.png'), img.toPNG());
  log('forensic page:', n, '| console errors:', errs.length ? errs : 'none');
  app.exit(0);
}).catch((e) => { log('ERROR', e && e.stack || e); app.exit(1); });
