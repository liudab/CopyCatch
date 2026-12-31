// cap_detail.mjs — 补拍一张界面截图：单批分析结果里 "p1_img0 ↔ image4.png"（示例那一对图）的叠加视图。
// 做法与 cdp_shots.mjs 相同：实底窗口 + 独立 userData + CDP 驱动真实界面；载入已有结果，不重新跑检测。
// 用法: node cap_detail.mjs   （输出到 <OUT>/ui_detail_crop*.png）
import { spawn, execSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const APP = 'D:/CodeWork/copycatch/app';
const ELECTRON = path.join(APP, 'node_modules', 'electron', 'dist', 'electron.exe');
const WORK = 'C:/Users/liuda/AppData/Local/Temp/cc_ppt';
const OUT = 'C:/Users/liuda/AppData/Local/Temp/cc_vid/shots2';
const UD = 'C:/Users/liuda/AppData/Local/Temp/cc_vid/ud2';
const PORT = 9477;
const DEMO = path.join(WORK, 'demo_batch');

fs.rmSync(OUT, { recursive: true, force: true });
fs.mkdirSync(OUT, { recursive: true });
fs.rmSync(UD, { recursive: true, force: true });
fs.mkdirSync(UD, { recursive: true });
fs.writeFileSync(path.join(UD, 'settings.json'), JSON.stringify({ transparency: false, zoomFactor: 1 }));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...a) => console.log(...a);
const child = spawn(ELECTRON, [APP, `--remote-debugging-port=${PORT}`, `--user-data-dir=${UD}`],
  { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: false });
let appErr = '';
child.stderr.on('data', (d) => { appErr += d; });
child.on('exit', (code) => log('electron exited', code));

class CDP {
  constructor(ws) {
    this.ws = ws; this.id = 0; this.pending = new Map(); this.handlers = [];
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id && this.pending.has(m.id)) {
        const { res, rej } = this.pending.get(m.id); this.pending.delete(m.id);
        m.error ? rej(new Error(JSON.stringify(m.error))) : res(m.result);
      } else { for (const h of this.handlers) h(m); }
    };
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((res, rej) => { this.pending.set(id, { res, rej }); this.ws.send(JSON.stringify({ id, method, params })); });
  }
  async eval(expr) {
    const r = await this.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error('eval failed: ' + JSON.stringify(r.exceptionDetails).slice(0, 800));
    return r.result.value;
  }
  async shot(name) {
    for (let i = 0; i < 100; i++) {
      const ok = await this.eval(`Array.from(document.images).filter(im => im.offsetParent !== null).every(im => im.complete && im.naturalWidth > 0)`);
      if (ok) break; await sleep(150);
    }
    await sleep(500);
    const r = await this.send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(path.join(OUT, name + '.png'), Buffer.from(r.data, 'base64'));
    log('shot', name);
  }
}

async function main() {
  let targets = null;
  for (let i = 0; i < 80 && !targets; i++) {
    await sleep(250);
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/json/list`);
      targets = (await r.json()).filter((t) => t.type === 'page' && /index\.html/.test(t.url));
      if (!targets.length) targets = null;
    } catch { /* 端口未就绪 */ }
  }
  if (!targets) throw new Error('CDP 端口未就绪\n' + appErr.slice(-1500));
  const ws = new WebSocket(targets[0].webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  const cdp = new CDP(ws);
  cdp.handlers.push((m) => { if (m.method === 'Page.javascriptDialogOpening') cdp.send('Page.handleJavaScriptDialog', { accept: true }).catch(() => {}); });
  await cdp.send('Page.enable'); await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await sleep(1500);
  await cdp.eval(`window.alert = () => {}; window.confirm = () => false; true`);
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1480, height: 940, deviceScaleFactor: 2, mobile: false });
  await sleep(450);

  const LIB = path.join(WORK, 'cc_lib');
  const QDIR = path.join(WORK, 'query');
  const q = fs.readdirSync(QDIR).sort().find((f) => f.startsWith('查询F'));
  log('load:', await cdp.eval(`(async () => { localStorage.setItem('cc_db', ${JSON.stringify(LIB)}); dbState.dir = ${JSON.stringify(LIB)}; document.getElementById('db-dir-label').textContent = dbState.dir; switchMode('library'); libShowTab('search'); await refreshSources(); document.getElementById('progress-row').hidden = true; return dbState.sources.length; })()`));
  // 只选中查询图（显示缩略图），不点"检索"
  log('query:', await cdp.eval(`(async () => { dbState.query = ${JSON.stringify(path.join(QDIR, q))}; const im = new Image(); im.onload = () => { $('#q-thumb').src = api.mediaUrl(dbState.query); $('#q-name').textContent = shortName(dbState.query, 40); $('#q-name').title = dbState.query; $('#q-dim').textContent = im.naturalWidth + '×' + im.naturalHeight; }; im.src = api.mediaUrl(dbState.query); $('#q-preview').hidden = false; $('#btn-query-run').disabled = false; libShowTab('search'); return document.querySelectorAll('#db-results .card').length; })()`));
  await sleep(1200);
  log('cards before search:', await cdp.eval(`document.querySelectorAll('#db-results .card').length`));
  await cdp.shot('ui_library_query_ready');
  await cdp.eval(`api.windowAction('close'); true`).catch(() => {});
  await sleep(2500);
  ws.close();
}

main().catch((e) => { console.error('FAILED:', e); process.exitCode = 1; })
  .finally(async () => {
    await sleep(1500);
    if (child.exitCode === null) { try { execSync(`taskkill /PID ${child.pid} /T /F`, { stdio: 'ignore' }); } catch { /* 已退出 */ } }
    log('done');
  });
