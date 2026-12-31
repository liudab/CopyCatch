// Electron 截图验证（数据核查）：注入带 excel_checks 的 results.json，
// 验证 ①数据核查页 ②侧边栏列出被核查表格 ③设置页数据核查控件。
// 用法：cd app && npx electron ../_bench/forensic_ref/gui_shot_excel.js [results.json]
const { app, BrowserWindow, protocol, net } = require('electron');
const path = require('path'); const fs = require('fs');
const ROOT = path.resolve(__dirname, '../..');
const RESULTS = process.argv[2] || path.join(ROOT, '_bench/excel_out/results.json');
const LOG = path.join(__dirname, 'gui_shot_excel.log');
const log = (...a) => { fs.appendFileSync(LOG, a.join(' ') + '\n'); };
try { fs.unlinkSync(LOG); } catch (e) { /* ok */ }
setTimeout(() => { log('TIMEOUT: watchdog exit'); app.exit(2); }, 60000).unref();

protocol.registerSchemesAsPrivileged([
  { scheme: 'media', privileges: { stream: true, standard: false, supportFetchAPI: true } },
]);

app.whenReady().then(async () => {
  protocol.handle('media', (request) => {
    const u = new URL(request.url);
    const p = decodeURIComponent(u.pathname.replace(/^\/([A-Za-z]:)/, '$1'));
    return net.fetch('file:///' + p.replace(/\\/g, '/'));
  });
  const win = new BrowserWindow({ width: 1380, height: 1400, show: false,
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
    for (const a of r.assets || []) state.assets.set(a.asset_id, a);
    renderAll(); showTab('excel');
  })()`);
  log('rendered');
  await new Promise((r) => setTimeout(r, 800));
  const info = await win.webContents.executeJavaScript(
    "({ tab: !!document.querySelector('[data-tab=\"excel\"]')," +
    " page: !document.querySelector('#page-excel').hidden," +
    " items: document.querySelectorAll('#page-excel .f-item').length," +
    " lines: document.querySelectorAll('#page-excel .flag-line').length," +
    " badges: [...document.querySelectorAll('#page-excel .verdict-row .badge')].map((b) => b.textContent.trim())," +
    " badgeTab: (document.querySelector('#badge-excel') || {}).textContent," +
    " sideCount: document.querySelector('#side-count').textContent," +
    " sideItems: [...document.querySelectorAll('#file-list li')].map((li) => li.textContent.trim())," +
    " sideTitles: [...document.querySelectorAll('#file-list li')].map((li) => li.title) })");
  // 截图是加分项：本机 GPU 合成器偶尔让 capturePage 抛 UnknownVizError，
  // 不能因此丢掉功能探针的结果
  try {
    const img = await win.webContents.capturePage();
    fs.writeFileSync(path.join(__dirname, 'gui_excel.png'), img.toPNG());
    log('screenshot 1 ok');
  } catch (e) { log('screenshot 1 skipped:', e && e.message); }
  log('excel page + sidebar:', JSON.stringify(info));

  // 设置页：数据核查默认值控件
  await win.webContents.executeJavaScript(
    "(() => { const b = [...document.querySelectorAll('#mode-nav .mode')];" +
    " (b.find((x) => /设置/.test(x.textContent)) || b[b.length - 1]).click(); })()");
  await new Promise((r) => setTimeout(r, 500));
  const st = await win.webContents.executeJavaScript(
    "({ block: (document.querySelector('#page-settings') || {}).textContent.includes('数据核查默认值')," +
    " inputs: ['def-xl-rel','def-xl-stats','def-xl-drift','def-xl-max']" +
    "   .map((id) => id + '=' + ((document.getElementById(id) || {}).value))," +
    " csv: (document.getElementById('def-xl-csv') || {}).checked," +
    " saveBtn: !!document.getElementById('btn-xl-save') })");
  try {
    const img2 = await win.webContents.capturePage();
    fs.writeFileSync(path.join(__dirname, 'gui_excel_settings.png'), img2.toPNG());
    log('screenshot 2 ok');
  } catch (e) { log('screenshot 2 skipped:', e && e.message); }
  log('settings:', JSON.stringify(st), '| console errors:', errs.length ? errs : 'none');
  app.exit(0);
}).catch((e) => { log('ERROR', e && e.stack || e); app.exit(1); });
