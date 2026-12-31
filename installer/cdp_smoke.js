'use strict';
// CopyCatch 安装包冒烟：通过 Chrome DevTools Protocol 驱动已安装的 Electron 应用，
// 调用 preload 暴露的 window.api.runDetection，验证「安装目录 → GUI 主进程 →
// 常驻 server(onedir) → 引擎」整条链路；可选截图。
// 用法：node cdp_smoke.js <port> <image> <screenshot.png|-> [outJson]
const fs = require('fs');
const port = process.argv[2] || '9333';
const image = process.argv[3];
const screenshot = process.argv[4] && process.argv[4] !== '-' ? process.argv[4] : null;
const outJson = process.argv[5] || null;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  const base = 'http://127.0.0.1:' + port;
  let targets = null;
  for (let i = 0; i < 90; i++) {
    try {
      const r = await fetch(base + '/json');
      if (r.ok) {
        targets = await r.json();
        if (targets.some((t) => t.type === 'page' && String(t.url).includes('index.html'))) break;
      }
    } catch (e) { /* not up yet */ }
    await sleep(500);
  }
  if (!targets) throw new Error('CDP endpoint not reachable on port ' + port);
  const page = targets.find((t) => t.type === 'page' && String(t.url).includes('index.html'))
    || targets.find((t) => t.type === 'page');
  if (!page) throw new Error('no page target: ' + JSON.stringify(targets.map((t) => t.type)));
  console.log('target:', page.title, page.url);

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let seq = 0;
  const pending = new Map();
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  };
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error('ws error')); });
  const send = (method, params) => new Promise((resolve) => {
    const id = ++seq;
    pending.set(id, resolve);
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
  async function evalExpr(expression, awaitPromise) {
    const r = await send('Runtime.evaluate', { expression, awaitPromise: awaitPromise !== false, returnByValue: true, userGesture: true });
    if (r.error) throw new Error('CDP error: ' + JSON.stringify(r.error));
    const res = r.result || {};
    if (res.exceptionDetails) throw new Error('JS exception: ' + JSON.stringify(res.exceptionDetails).slice(0, 1200));
    return res.result ? res.result.value : undefined;
  }

  for (let i = 0; i < 60; i++) {
    const ready = await evalExpr('document.readyState');
    if (ready === 'complete') break;
    await sleep(250);
  }
  await sleep(800);
  const info = await evalExpr('({title: document.title, ready: document.readyState, hasApi: !!(window.api && window.api.runDetection), bodyLen: document.body.innerText.length, htmlClass: document.documentElement.className})');
  console.log('dom:', JSON.stringify(info));
  if (!info.hasApi) throw new Error('preload api missing (window.api.runDetection)');

  const times = [];
  let res = null;
  for (let i = 1; i <= 2; i++) {
    const t0 = Date.now();
    res = await evalExpr('window.api.runDetection(' + JSON.stringify({ input: image, modes: ['intra', 'forensic'], device: 'auto', nccThr: 0.8, minInliers: 16 }) + ')', true);
    times.push(Date.now() - t0);
    console.log('run' + i + ':', JSON.stringify(res), 'ms=' + times[i - 1]);
  }
  if (!res || !res.ok) throw new Error('runDetection failed: ' + JSON.stringify(res));
  const results = await evalExpr('window.api.readResults(' + JSON.stringify(res.resultsPath) + ').then(function(r){return {matches:r.matches.length, flags:r.flags.length, assets:r.assets.length, mode:r.mode};})', true);
  console.log('results:', JSON.stringify(results));

  // 可选截图：在真实窗口上捕获一帧（验证渲染/界面加载）
  if (screenshot) {
    try {
      const shot = await send('Page.captureScreenshot', { format: 'png' });
      if (shot.result && shot.result.data) {
        fs.writeFileSync(screenshot, Buffer.from(shot.result.data, 'base64'));
        console.log('screenshot saved:', screenshot);
      } else {
        console.log('screenshot: empty response');
      }
    } catch (e) { console.log('screenshot skipped:', e && e.message); }
  }

  const summary = { ok: true, timesMs: times, results: results, outdir: res.outdir, resultsPath: res.resultsPath };
  if (outJson) fs.writeFileSync(outJson, JSON.stringify(summary, null, 2));
  ws.close();
  console.log('SMOKE_OK ' + JSON.stringify(summary));
}
main().catch((e) => { console.error('SMOKE_FAIL ' + (e && e.stack ? e.stack : e)); process.exit(1); });
