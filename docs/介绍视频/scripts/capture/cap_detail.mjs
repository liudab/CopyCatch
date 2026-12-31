// cap_detail.mjs — 补拍界面截图：单批分析结果里 "p1_img0 ↔ Fig8_局部复用_裁剪拼图.png" 这张卡片，以及点开后的叠加视图。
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

  await cdp.eval(`setSource(${JSON.stringify(DEMO)}); true`);
  log('load:', await cdp.eval(`(async () => { state.outdir = ${JSON.stringify(path.join(WORK, 'run_gpu'))}; state.results = await api.readResults(state.outdir + '/results.json'); state.assets.clear(); for (const a of state.results.assets) state.assets.set(a.asset_id, a); renderAll(); return state.results.matches.length; })()`));
  await sleep(700);
  await cdp.eval(`document.getElementById('progress-row').hidden = true; showTab('similar'); true`);
  await sleep(400);
  // 目标卡片："p1_img0 ↔ Fig8_局部复用_裁剪拼图.png"（示例里贴了一小块图的那一对）
  const pick = async (key) => cdp.eval(`(() => { const cards = Array.from(document.querySelectorAll('#page-similar .card')); const i = cards.findIndex(el => el.textContent.includes(${JSON.stringify(key)})); if (i < 0) return 'NOT FOUND ' + cards.length; const el = cards[i]; el.scrollIntoView({ block: 'center' }); const r = el.getBoundingClientRect(); return JSON.stringify({ i, n: cards.length, r: [r.left, r.top, r.right, r.bottom], t: el.textContent.replace(/\s+/g, ' ').slice(0, 120) }); })()`);
  log('card:', await pick('裁剪拼图'));
  await sleep(900);
  await cdp.shot('ui_batch_similar_scrolled');
  await cdp.eval(`(() => { const cards = Array.from(document.querySelectorAll('#page-similar .card')); const el = cards.find(el => el.textContent.includes('裁剪拼图')); el.click(); return true; })()`);
  await sleep(1500);
  await cdp.shot('ui_detail_crop');
  // 滚轮放大一档再拍一张（查看器支持滚轮缩放）
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseWheel', x: 740, y: 500, deltaX: 0, deltaY: -240 });
  await sleep(900);
  await cdp.shot('ui_detail_crop_zoom');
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
