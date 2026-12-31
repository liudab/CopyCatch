// cdp_shots.mjs — 启动 CopyCatch Electron 壳（实底窗口、独立 userData），经 CDP 驱动真实界面并截图。
// 用法: node cdp_shots.mjs   （结果写入 <WORK>/shots/*.png；SKIP_BATCH=1 时载入已有结果，不跑检测）
import { spawn, execSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const APP = 'D:/CodeWork/copycatch/app';
const ELECTRON = path.join(APP, 'node_modules', 'electron', 'dist', 'electron.exe');
const WORK = 'C:/Users/liuda/AppData/Local/Temp/cc_ppt';
const SHOTS = path.join(WORK, 'shots');
const UD = path.join(WORK, 'ud');
const PORT = 9477;
const DEMO = path.join(WORK, 'demo_batch');
const LIB = path.join(WORK, 'cc_lib');
const QUERY = path.join(WORK, 'query');

fs.rmSync(SHOTS, { recursive: true, force: true });
fs.mkdirSync(SHOTS, { recursive: true });
fs.rmSync(UD, { recursive: true, force: true });
fs.mkdirSync(UD, { recursive: true });
// 实底窗口（不截用户桌面）+ 100% 缩放；独立 userData 不动用户自己的设置
fs.writeFileSync(path.join(UD, 'settings.json'), JSON.stringify({ transparency: false, zoomFactor: 1 }));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const t0 = Date.now();
const log = (...a) => console.log(`[${((Date.now() - t0) / 1000).toFixed(1)}s]`, ...a);

const child = spawn(ELECTRON, [APP, `--remote-debugging-port=${PORT}`, `--user-data-dir=${UD}`],
  { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: false });
let appErr = '';
child.stderr.on('data', (d) => { appErr += d; });
child.on('exit', (code) => log('electron exited', code));

async function killTree() {
  try { execSync(`taskkill /PID ${child.pid} /T /F`, { stdio: 'ignore' }); } catch { /* 已退出 */ }
}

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
  async waitImages() {
    for (let i = 0; i < 100; i++) {
      const ok = await this.eval(`Array.from(document.images).filter(im => im.offsetParent !== null).every(im => im.complete && im.naturalWidth > 0)`);
      if (ok) break; await sleep(150);
    }
    await sleep(350);
  }
  async viewport(w, h) {
    await this.send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 2, mobile: false });
    await sleep(450);
  }
  async shot(name) {
    await this.waitImages();
    const r = await this.send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(path.join(SHOTS, name + '.png'), Buffer.from(r.data, 'base64'));
    log('shot', name);
  }
}

// 特征库：当前页签 / 结果卡数 / 查询图名
const LIB_STATE = `JSON.stringify({ tab: (document.querySelector('.lib-tab.active') || { dataset: {} }).dataset.ltab || null,
  cards: document.querySelectorAll('#db-results .card').length, searchHidden: document.getElementById('lib-page-search').hidden,
  running: state.running, q: dbState.query ? dbState.query.split(/[\\\\/]/).pop() : null })`;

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
  await cdp.eval(`window.alert = () => {}; window.confirm = () => false; document.title`);
  log('userData check:', await cdp.eval(`JSON.stringify({dpr: window.devicePixelRatio, w: innerWidth, h: innerHeight, backdrop: document.documentElement.classList.contains('backdrop-ready'), theme: document.documentElement.dataset.theme})`));
  await cdp.viewport(1480, 940);
  const hideBar = async () => { await sleep(600); await cdp.eval(`document.getElementById('progress-row').hidden = true; true`); };

  // ---------- 0. 初始空态 ----------
  await cdp.shot('ui_empty');

  // ---------- 1. 单批分析：真实跑检测（SKIP_BATCH=1 时直接载入已有结果） ----------
  const SKIP = process.env.SKIP_BATCH === '1';
  await cdp.eval(`setSource(${JSON.stringify(DEMO)}); true`);
  if (SKIP) {
    await cdp.eval(`(async () => { state.outdir = ${JSON.stringify(path.join(WORK, 'run_gpu'))}; state.results = await api.readResults(state.outdir + '/results.json'); state.assets.clear(); for (const a of state.results.assets) state.assets.set(a.asset_id, a); renderAll(); return 'loaded'; })()`);
  } else {
    const running = cdp.eval(`run().then(() => 'done')`).catch((e) => 'ERR ' + e.message);
    await sleep(3500); await cdp.shot('ui_progress_a');
    log('progress a:', await cdp.eval(`document.getElementById('progress-text').textContent`));
    await sleep(9000); await cdp.shot('ui_progress_b');
    log('progress b:', await cdp.eval(`document.getElementById('progress-text').textContent`));
    log('run:', await running);
  }
  await hideBar();
  log('stats:', await cdp.eval(`state.results ? JSON.stringify({total: state.results.stats.total, verified: state.results.stats.verified, exact: state.results.stats.exact}) : 'none'`));

  await cdp.eval(`showTab('similar'); true`); await cdp.shot('ui_batch_similar');
  await cdp.viewport(1480, 1500); await cdp.shot('ui_batch_similar_tall'); await cdp.viewport(1480, 940);
  await cdp.eval(`showTab('intra'); true`); await cdp.shot('ui_batch_intra');
  await cdp.eval(`showTab('forensic'); true`); await cdp.viewport(1480, 1500); await cdp.shot('ui_forensic_tall'); await cdp.viewport(1480, 940); await cdp.shot('ui_forensic');

  // 详情弹层：图内复用总览（簇最多的卡）
  await cdp.eval(`showTab('intra'); true`);
  const pick = await cdp.eval(`(() => { const es = Array.from(document.querySelectorAll('#page-intra .card')); let bi = 0, bn = -1; es.forEach((el, i) => { const n = parseInt(el.querySelector('.badge').textContent); if (n > bn) { bn = n; bi = i; } }); es[bi].click(); return bn; })()`);
  log('intra detail clusters:', pick);
  await sleep(900); await cdp.shot('ui_detail_intra');
  await cdp.eval(`window.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); true`); await sleep(400);

  // 详情弹层：图间同源（镜像对）
  await cdp.eval(`showTab('similar'); true`);
  const n = await cdp.eval(`(() => { const cards = Array.from(document.querySelectorAll('#page-similar .card')); const i = cards.findIndex(el => /镜像/.test(el.textContent) && /同源/.test(el.textContent)); cards[i < 0 ? 0 : i].click(); return cards.length; })()`);
  log('similar cards:', n);
  await sleep(900); await cdp.shot('ui_detail_cross');
  await cdp.eval(`window.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); true`); await sleep(400);

  // ---------- 2. 设置页 ----------
  await cdp.eval(`switchMode('settings'); true`); await cdp.shot('ui_settings');

  // ---------- 3. 特征库 ----------
  await cdp.eval(`(async () => { localStorage.setItem('cc_db', ${JSON.stringify(LIB)}); dbState.dir = ${JSON.stringify(LIB)}; document.getElementById('db-dir-label').textContent = dbState.dir; switchMode('library'); libShowTab('search'); await refreshSources(); document.getElementById('progress-row').hidden = true; return JSON.stringify(dbState.sources.map(s => [s.source_id, s.name, s.images, s.features])); })()`).then((s) => log('sources', s));
  await cdp.shot('ui_library_search_empty');
  const sid = await cdp.eval(`dbState.sources.map(s => s.source_id).sort()[0]`);
  await cdp.eval(`selectSource(${JSON.stringify(sid)}); 'ok'`);
  // 等来源详情渲染完成再拍（详情操作是异步的）
  for (let i = 0; i < 40; i++) {
    await sleep(250);
    const ok = await cdp.eval(`!state.running && !!document.querySelector('#source-detail .sd-head')`);
    if (ok) break;
  }
  await hideBar();
  await cdp.viewport(1480, 1250); await cdp.shot('ui_library_source_detail'); await cdp.viewport(1480, 940);

  const queries = fs.readdirSync(QUERY).sort();
  const setQuery = async (q) => {
    await cdp.eval(`(async () => { dbState.query = ${JSON.stringify(q)}; const im = new Image(); im.onload = () => { $('#q-thumb').src = api.mediaUrl(dbState.query); $('#q-name').textContent = shortName(dbState.query, 40); $('#q-name').title = dbState.query; $('#q-dim').textContent = im.naturalWidth + '×' + im.naturalHeight; }; im.src = api.mediaUrl(dbState.query); $('#q-preview').hidden = false; $('#btn-query-run').disabled = false; libShowTab('search'); await $('#btn-query-run').onclick(); libShowTab('search'); return document.getElementById('progress-text').textContent; })()`)
      .then((s) => log('query', path.basename(q), '→', s));
    // 等结果卡渲染出来
    for (let i = 0; i < 40; i++) {
      const ok = await cdp.eval(`document.querySelectorAll('#db-results .card').length > 0`);
      if (ok) break; await sleep(250);
    }
  };
  // 拍检索结果：拍前强制回到"以图查重"页签，拍后再校验一次（页签被切走则重拍）
  const shotSearch = async (name, h = 940) => {
    await cdp.viewport(1480, h);
    for (let i = 0; i < 4; i++) {
      await cdp.eval(`libShowTab('search'); true`);
      await sleep(300);
      await cdp.shot(name);
      const st = JSON.parse(await cdp.eval(LIB_STATE));
      log('  state', name, JSON.stringify(st));
      if (st.tab === 'search' && !st.searchHidden && st.cards > 0) { await cdp.viewport(1480, 940); return; }
      await sleep(500);
    }
    throw new Error('检索页签状态异常: ' + name);
  };

  const q = (prefix) => path.join(QUERY, queries.find((f) => f.startsWith(prefix)));
  await setQuery(q('查询F')); await hideBar(); await shotSearch('ui_library_query_scaled'); await shotSearch('ui_library_query_scaled_tall', 1250);
  await setQuery(q('查询C')); await hideBar(); await shotSearch('ui_library_query_bigcrop');
  await cdp.eval(`(() => { libShowTab('search'); const c = document.querySelector('#db-results .card'); if (c) c.click(); return !!c; })()`); await sleep(1200); await cdp.shot('ui_library_detail');
  await cdp.eval(`window.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'})); true`); await sleep(400);
  await setQuery(q('查询E')); await hideBar(); await shotSearch('ui_library_query_mirror');

  // ---------- 4. 晴空（浅色）主题 ----------
  await cdp.eval(`document.getElementById('theme-btn').click(); document.documentElement.dataset.theme`);
  await cdp.eval(`switchMode('batch'); showTab('intra'); true`); await cdp.shot('ui_daylight_intra');
  await cdp.eval(`switchMode('settings'); true`); await cdp.shot('ui_daylight_settings');
  await cdp.eval(`document.getElementById('theme-btn').click(); document.documentElement.dataset.theme`);

  // ---------- 退出 ----------
  await cdp.eval(`api.windowAction('close'); true`).catch(() => {});
  await sleep(2500);
  ws.close();
}

main().catch((e) => { console.error('FAILED:', e); process.exitCode = 1; })
  .finally(async () => { await sleep(1500); if (child.exitCode === null) await killTree(); log('done'); });
