// 验证：侧边栏列出被核查表格 + 设置页数据核查控件存在且可读
const { app, BrowserWindow, protocol, net } = require('electron');
const path = require('path'); const fs = require('fs');
const ROOT = path.resolve(__dirname, '../..');
const RESULTS = path.join(ROOT, '_bench/excel_out/results.json');
const LOG = path.join(__dirname, 'gui_shot_excel2.log');
const log = (...a) => { fs.appendFileSync(LOG, a.join(' ') + '\n'); };
try { fs.unlinkSync(LOG); } catch (e) {}
setTimeout(() => { log('TIMEOUT'); app.exit(2); }, 60000).unref();
protocol.registerSchemesAsPrivileged([{ scheme: 'media', privileges: { stream: true, standard: false, supportFetchAPI: true } }]);
app.whenReady().then(async () => {
  protocol.handle('media', (request) => {
    const u = new URL(request.url);
    return net.fetch('file:///' + decodeURIComponent(u.pathname.replace(/^\/([A-Za-z]:)/, '$1')).replace(/\/g, '/'));
  });
  const win = new BrowserWindow({ width: 1380, height: 1500, show: false,
    webPreferences: { preload: path.join(__dirname, 'gui_fake_preload.js'), contextIsolation: true, sandbox: false, offscreen: true } });
  const errs = [];
  win.webContents.on('console-message', (_e, _l, m) => { if (/error/i.test(m)) errs.push(m); });
  await win.loadFile(path.join(ROOT, 'app/renderer/index.html'));
  await new Promise((r) => setTimeout(r, 400));
  await win.webContents.executeJavaScript(`(async () => {
    const r = await api.readResults(${JSON.stringify(RESULTS)});
    state.outdir = ${JSON.stringify(path.dirname(RESULTS))};
    state.results = r; state.assets.clear();
    for (const a of r.assets || []) state.assets.set(a.asset_id, a);
    renderAll();
  })()`);
  await new Promise((r) => setTimeout(r, 600));
  const side = await win.webContents.executeJavaScript(
    "({ count: document.querySelector('#side-count').textContent," +
    " items: [...document.querySelectorAll('#file-list li')].map((li) => li.textContent + ' | ' + li.title)," +
    " activeTab: (document.querySelector('.tab.active') || {}).textContent })");
  log('sidebar:', JSON.stringify(side));
  const img1 = await win.webContents.capturePage();
  fs.writeFileSync(path.join(__dirname, 'gui_excel_sidebar.png'), img1.toPNG());
  // 切到设置页
  await win.webContents.executeJavaScript("document.querySelectorAll('#mode-nav .mode')[2].click()");
  await new Promise((r) => setTimeout(r, 500));
  const st = await win.webContents.executeJavaScript(
    "({ inputs: ['def-xl-rel','def-xl-stats','def-xl-drift','def-xl-max'].map((id) => id + '=' + (document.getElementById(id) || {}).value)," +
    " csv: (document.getElementById('def-xl-csv') || {}).checked, btn: !!document.getElementById('btn-xl-save')," +
    " block: (document.querySelector('#page-settings') || {}).textContent.includes('数据核查默认值') })");
  log('settings:', JSON.stringify(st));
  const img2 = await win.webContents.capturePage();
  fs.writeFileSync(path.join(__dirname, 'gui_excel_settings.png'), img2.toPNG());
  log('console errors:', errs.length ? errs : 'none');
  app.exit(0);
}).catch((e) => { log('ERROR', e && e.stack || e); app.exit(1); });
