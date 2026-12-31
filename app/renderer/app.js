'use strict';
/* 全局 api：preload 经 contextBridge 注入（属性不可配置，**不能再以
   const/let 声明同名标识符**——严格模式下与既存全局属性冲突会整脚本
   语法错误，所有按钮一起失效，2026-10-09 实测踩过）。
   纯浏览器打开（视觉验收/预览）时补一个惰性桩：页面照常渲染，
   缩放显示「—」、窗口三键无操作——桥缺失是预期现象（规范 §9.6）。 */
if (!window.api) {
  window.api = {
    selectSource: async () => null,
    runDetection: async () => ({ ok: false, error: '预览模式（无引擎桥）' }),
    runDbOp: async () => ({ ok: false, error: '预览模式（无引擎桥）' }),
    stopDetection: async () => false,
    readResults: async () => null,
    openPath: async () => '',
    onProgress: () => {},
    mediaUrl: (p) => 'media:///' + String(p).replace(/\\/g, '/'),
    readTextFile: async () => ({ ok: false, error: '预览模式（无引擎桥）' }),
    writeTextFile: async () => ({ ok: false, error: '预览模式（无引擎桥）' }),
    saveConfigPath: async () => null,
    windowAction: async () => false,
    getWindowState: async () => ({ maximized: false }),
    onWindowState: () => {},
    getZoom: async () => null,
    setZoom: async () => null,
    getZoomPresets: () => [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4],
    getAppearance: async () => ({ transparency: false }),
    setTransparency: async () => false,
  };
}

const $ = (sel) => document.querySelector(sel);

/* 读主题 CSS 变量：canvas 的 fillStyle 不支持 var()，切换主题时
   由 initThemeToggle 派发的 resize 事件触发重绘，重新取值 */
function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
const state = {
  source: null, results: null, outdir: null, assets: new Map(),
  detail: null, running: false,
};

/* ---------------------------------------------------------------- 公共 */

function fmtPct(x) { return (x * 100).toFixed(1) + '%'; }

/* schema v2：SideView 取资产——会话侧 asset_id 指向 assets[]，
   库内资产（检索命中侧）无会话 id，直接内联在 side.asset */
function sideAsset(side) {
  if (!side) return {};
  if (side.asset_id != null && state.assets.has(side.asset_id)) {
    return state.assets.get(side.asset_id);
  }
  return side.asset || {};
}
const isExact = (m) => m.geometry && m.geometry.transform_type === 'identity';
function matchesOf(kind, level) {
  return ((state.results && state.results.matches) || []).filter((m) =>
    m.kind === kind && (!level || (m.verdict && m.verdict.level === level)));
}
function shortName(p, n = 46) {
  const s = String(p).split(/[\\/]/).pop();
  return s.length > n ? s.slice(0, n - 6) + '…' + s.slice(-4) : s;
}

const SOURCE_LABEL = {
  trainedAlgorithmicMedia: 'AI 生成', compositeWithTrainedAlgorithmicMedia: '含 AI 生成成分',
  trainedAlgorithmicData: 'AI 训练数据', compositeSynthetic: '合成/虚拟媒体',
  digitalCapture: '真实拍摄', computationalCapture: '计算摄影', digitalCreation: '软件创作',
  humanEdits: '人工编辑', algorithmicallyEnhanced: '算法增强', composite: '合成图',
  dataDrivenMedia: '数据驱动媒体', algorithmicMedia: '算法媒体', screenCapture: '屏幕截图',
  virtualRecording: '虚拟录制',
};
// [显示名, 徽标色, 分组, 稳健性]  稳健性：meta = 元数据类（裁剪重存会丢）；pixel = 像素类
const VERDICT_LABEL = {
  confirmed: ['已确认 AI 生成', 'red'],
  declared: ['自带 AI 标识', 'pur'],
  likely: ['可疑：可能 AI 生成', 'org'],
  suspect: ['疑似 AI 生成', 'org'],
};

function classifyFlag(f) {
  const map = {
    ai_generated_tag: ['AI 生成标记', 'red', 'AI', 'meta'],
    ai_freq_suspect: ['AI 生成嫌疑', 'pur', 'AI', null],
    ai_model: ['AI 模型判定', 'red', 'AI', 'pixel'],
    ps_edit_tag: ['PS 编辑痕迹', 'red', 'PS', 'meta'],
    ela_anomaly: ['编辑/拼接痕迹', 'org', 'PS', null],
    noise_inconsistency: ['拼接/平滑痕迹', 'org', 'PS', null],
    jpeg_recompress: ['重压缩异常', 'org', 'PS', null],
    c2pa_valid: ['C2PA 可信凭证', 'red', 'ID', 'meta'],
    c2pa_camera: ['C2PA 真实拍摄', 'grn', 'ID', 'meta'],
    c2pa_tampered: ['C2PA 凭证失效', 'red', 'ID', 'meta'],
    c2pa_manifest: ['C2PA 内容凭证', 'blu', 'ID', 'meta'],
    aigc_label: ['国标 AIGC 标识', 'red', 'ID', 'meta'],
    sdxl_watermark: ['SDXL 隐形水印', 'red', 'ID', 'pixel'],
    gen_params: ['出图参数块', 'pur', 'ID', 'meta'],
    metadata_stripped: ['元数据缺失', 'blu', 'META', null],
  };
  return map[f.type] || [f.type, 'org', 'PS', null];
}

function escHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/* 标识类 flag 的结构化字段 → ID 芯片（生成器 / 签发方 / 实例 ID / ProduceID …） */
function idChips(fl) {
  const chips = [];
  const add = (label, v) => {
    if (v !== undefined && v !== null && v !== '' && v !== false) chips.push([label, String(v)]);
  };
  if (fl.generator) add('生成器', fl.generator);
  if (fl.issuer || fl.signer) add('签发方', fl.issuer || fl.signer);
  if (fl.instance_id) add('实例 ID', fl.instance_id);
  if (Array.isArray(fl.source_types) && fl.source_types.length) {
    add('数字来源', fl.source_types.map((t) => SOURCE_LABEL[t] || t).join('、'));
  }
  if (fl.producer) add('制作方', fl.producer);
  if (fl.produce_id) add('ProduceID', fl.produce_id);
  if (fl.content_propagator) add('传播方', fl.content_propagator);
  if (fl.propagate_id) add('PropagateID', fl.propagate_id);
  if (fl.nbits) add('载荷', `${fl.nbits} 位 · 误码 ${fl.ber} · ${fl.mode === 'deep' ? '裁剪后恢复' : '原图网格'}`);
  if (fl.params && typeof fl.params === 'object') {
    for (const [k, v] of Object.entries(fl.params)) if (k !== 'prompt') add(k, v);
  }
  return chips.map(([l, v]) => (
    `<span class="id-chip"><b>${escHtml(l)}</b>${escHtml(v.length > 72 ? v.slice(0, 71) + '…' : v)}</span>`
  )).join('');
}

/* ---------------------------------------------------------------- 顶栏与流程 */

$('#btn-file').onclick = async () => {
  const files = await api.selectSource('file');
  if (files && files.length) setSource(files.length === 1 ? files[0] : files);
};
$('#btn-dir').onclick = async () => {
  const d = await api.selectSource('dir');
  if (d) setSource(d);
};
function setSource(s) {
  state.source = s;
  const label = Array.isArray(s) ? `${s.length} 个文件：${s.map((x) => shortName(x, 20)).join('、')}` : s;
  $('#source-label').textContent = label;
  $('#source-label').title = label;
}

$('#btn-run').onclick = run;
$('#btn-stop').onclick = async () => { await api.stopDetection(); };

async function run() {
  if (!state.source || state.running) return;
  const modes = [];
  if ($('#opt-intra').checked) modes.push('intra');
  if ($('#opt-simil').checked) modes.push('simil');
  if ($('#opt-forensic').checked) modes.push('forensic');
  if ($('#opt-excel') && $('#opt-excel').checked) modes.push('excel');
  if (!modes.length) { alert('至少选择一种检测'); return; }
  const input = Array.isArray(state.source) ? null : state.source;
  if (!input) { alert('多文件选择暂用目录模式：请选择这些文件所在目录'); return; }

  state.running = true;
  $('#btn-run').disabled = true;
  $('#btn-stop').hidden = false;
  $('#progress-row').hidden = false;
  setProgress(0, '启动引擎…');

  const res = await api.runDetection({
    input, modes, device: $('#opt-device').value,
    nccThr: parseFloat($('#opt-ncc').value) || 0.8,
    minInliers: parseInt($('#opt-minin').value, 10) || 16,
    // 设置页选定的阈值配置文件（主进程存在性校验后转成 --config；
    // 不传就等于只用内置默认，设置页的 TOML 不会生效）
    config: (typeof cfgState !== 'undefined' && cfgState.path) || '',
    // 数据核查运行时覆盖（设置页输入框；空/0 = 不覆盖，交由配置文件或内置默认）
    excelMinRelation: parseInt($("#def-xl-rel")?.value, 10) || 0,
    excelMinStats: parseInt($("#def-xl-stats")?.value, 10) || 0,
    excelMinDrift: parseInt($("#def-xl-drift")?.value, 10) || 0,
    excelMaxFindings: parseInt($("#def-xl-max")?.value, 10) || 0,
    excelCsv: !!$("#def-xl-csv")?.checked,
  });
  state.running = false;
  $('#btn-run').disabled = false;
  $('#btn-stop').hidden = true;

  if (!res.ok) {
    setProgress(-1, '检测失败：' + (res.error || '未知错误'));
    return;
  }
  state.outdir = res.outdir;
  state.results = await api.readResults(res.resultsPath);
  state.assets.clear();
  for (const a of state.results.assets || []) state.assets.set(a.asset_id, a);
  renderAll();
}

api.onProgress((m) => {
  if (m.stage === 'done') {
    setProgress(1, '完成，正在汇总…');
  } else if (m.stage === 'warn') {
    setProgress(null, '⚠ ' + m.message);
  } else {
    setProgress(m.progress, m.message);
  }
});

function setProgress(p, text) {
  if (p >= 0) $('#progress-fill').style.width = (p * 100).toFixed(1) + '%';
  if (text) $('#progress-text').textContent = text;
}

/* ---------------------------------------------------------------- 汇总渲染 */

function renderAll() {
  const R = state.results;
  $('#empty-state').hidden = true;
  $('#tabs').hidden = false;
  $('#btn-outdir').hidden = false;
  $('#btn-outdir').onclick = () => api.openPath(state.outdir);

  // 徽标（v2：统一 matches 按 kind×level 统计）
  const crossV = matchesOf('cross', 'verified');
  const intraV = matchesOf('intra', 'verified');
  const nSim = crossV.length;
  const nIntra = new Set(intraV.map((m) => m.side_a.asset_id)).size;
  const nFor = (R.flags || []).filter((f) => f.suspicious).length;
  $('#badge-similar').innerHTML = nSim ? `<span class="n">${nSim}</span>` : '';
  $('#badge-intra').innerHTML = nIntra ? `<span class="n">${nIntra}</span>` : '';
  $('#badge-forensic').innerHTML = nFor ? `<span class="n">${nFor}</span>` : '';

  renderSidebar();
  renderSimilar();
  renderIntra();
  renderForensic();
  renderExcel();
  const ec = R.excel_checks;
  const hasXl = !!(ec && (ec.files || []).length);
  const xlSm = (ec && ec.summary) || {};
  const nXl = hasXl ? ((xlSm['强证据'] || 0) + (xlSm['中置信'] || 0)) : 0;
  const bXl = $('#badge-excel');
  if (bXl) bXl.innerHTML = nXl ? `<span class="n">${nXl}</span>` : '';
  // 纯表格输入（没有任何图片检出）时直接落在数据核查页
  showTab(hasXl && !nSim && !nIntra && !nFor ? 'excel' : 'similar');
}

function renderSidebar() {
  const bySrc = new Map();
  const flagged = new Set();
  for (const m of state.results.matches || []) {
    if (m.verdict.level !== 'verified') continue;
    for (const s of [m.side_a, m.side_b]) {
      const a = sideAsset(s);
      if (a.src_file) flagged.add(a.src_file);
    }
  }
  for (const f of state.results.flags || []) {
    if (f.suspicious) {
      const a = state.assets.get(f.asset_id);
      if (a) flagged.add(a.src_file);
    }
  }
  for (const a of state.results.assets || []) {
    if (!bySrc.has(a.src_file)) bySrc.set(a.src_file, []);
    bySrc.get(a.src_file).push(a);
  }
  const ul = $('#file-list');
  ul.innerHTML = '';
  for (const [src, imgs] of bySrc) {
    const li = document.createElement('li');
    const isFlag = flagged.has(src);
    li.className = isFlag ? 'flag' : '';
    li.title = src + `（${imgs.length} 张图${isFlag ? '，有发现' : ''}）`;
    li.textContent = `${isFlag ? '' : '○ '}${shortName(src, 24)} · ${imgs.length}图`;
    ul.appendChild(li);
  }
  // 数据核查的表格：xlsx 没有内嵌图时不会进 assets，侧边栏原本看不到它们
  const xlFiles = ((state.results.excel_checks || {}).files) || [];
  for (const f of xlFiles) {
    const li = document.createElement('li');
    const items = f.findings || [];
    const nRev = items.filter((x) => x.level === '强证据' || x.level === '中置信').length;
    const bad = !!f.error;
    li.className = (nRev || bad) ? 'flag' : '';
    li.title = f.error ? `${f.file}（读取失败：${f.error}）`
      : f.skipped ? `${f.file}（跳过：${f.skipped}）`
      : `${f.file}（数据核查 ${items.length} 条，其中 ${nRev} 条需复核）`;
    li.textContent = `${(nRev || bad) ? '' : '○ '}${shortName(f.file, 24)} · ` +
      (bad ? '读取失败' : f.skipped ? '跳过' : `表格 ${nRev ? nRev + '需复核' : items.length + '条'}`);
    li.style.cursor = 'pointer';
    li.onclick = () => showTab('excel');
    ul.appendChild(li);
  }
  $('#side-count').textContent =
    `(${bySrc.size} 个 / ${(state.results.assets || []).length} 图` +
    (xlFiles.length ? ` / ${xlFiles.length} 表` : '') + ')';
}

/* ---------------------------------------------------------------- Tab: 相似 */

function renderSimilar() {
  const box = $('#page-similar');
  const all = matchesOf('cross');
  const verified = all.filter((m) => m.verdict.level === 'verified');
  if (!all.length) {
    box.innerHTML = '<div class="muted">未发现相似/同源图片对。</div>';
    return;
  }
  let html = verified.length
    ? '<div class="card-grid">' + verified.map((m, i) => {
      const ra = sideAsset(m.side_a), rb = sideAsset(m.side_b);
      return `
    <div class="card" data-i="${i}">
      <div class="thumbs">
        <img src="${api.mediaUrl(ra.path)}">
        <img src="${api.mediaUrl(rb.path)}">
      </div>
      <div class="title">${shortName(ra.name, 20)} ⟷ ${shortName(rb.name, 20)}</div>
      <div class="meta">
        <span class="badge ${isExact(m) ? 'red' : 'org'}">${isExact(m) ? '完全相同' : '同源 ' + fmtPct(m.regions.overlap_frac_b)}</span>
        ${m.same_file ? '<span class="badge blu">文件内</span>' : '<span class="badge pur">跨文件</span>'}
        ${isExact(m) ? '' : `<span>内点 ${m.geometry.inliers}</span><span>NCC ${m.similarity.ncc}</span>`}
      </div>
      <div class="meta muted" style="margin-top:4px">
        ${ra.src_kind} · ${shortName(ra.src_file, 26)}<br>
        ${rb.src_kind} · ${shortName(rb.src_file, 26)}
      </div>
    </div>`;
    }).join('') + '</div>'
    : '<div class="muted">未发现通过验证闸的相似图片对。</div>';
  const nRej = all.length - verified.length;
  if (nRej) {
    html += `<div class="muted" style="margin-top:8px">另有 ${nRej} 对候选未通过验证闸`
      + `（当前 NCC 阈值 ${state.results.config_snapshot.ncc_thr}），完整原始分数见 results.json。</div>`;
  }
  const nLow = state.results.stats && state.results.stats.low_info;
  if (nLow) {
    html += `<div class="muted" style="margin-top:4px">已跳过 ${nLow} 张低信息图`
      + `（图表/文本类内容为主——仍参与哈希身份比对，不做局部验证）。</div>`;
  }
  box.innerHTML = html;
  box.querySelectorAll('.card').forEach((el) => {
    el.onclick = () => showSimilarDetail(verified[+el.dataset.i]);
  });
}

/* ---------------------------------------------------------------- Tab: 图片内重复 */

function renderIntra() {
  const box = $('#page-intra');
  const all = matchesOf('intra');
  const verified = all.filter((m) => m.verdict.level === 'verified');
  const byAsset = new Map();
  for (const m of verified) {
    const id = m.side_a.asset_id;
    if (!byAsset.has(id)) byAsset.set(id, []);
    byAsset.get(id).push(m);
  }
  if (!byAsset.size) {
    box.innerHTML = '<div class="muted">所有图片内部未检出重复视野。</div>';
    return;
  }
  const entries = [...byAsset.entries()];
  box.innerHTML = '<div class="card-grid">' + entries.map(([id, ms], i) => {
    const r = state.assets.get(id);
    return `
    <div class="card" data-i="${i}">
      <div class="thumbs"><img src="${api.mediaUrl(r.path)}"></div>
      <div class="title">${shortName(r.name, 24)}</div>
      <div class="meta">
        <span class="badge red">${ms.length} 处重复</span>
        <span class="badge org">${r.src_kind}</span>
        <span class="muted">${shortName(r.src_file, 30)}</span>
      </div>
    </div>`;
  }).join('') + '</div>';
  const nRej = all.length - verified.length;
  if (nRej) {
    box.innerHTML += `<div class="muted" style="margin-top:8px">另有 ${nRej} 个簇未通过验证闸`
      + `（当前 NCC 阈值 ${state.results.config_snapshot.ncc_thr}），完整原始分数见 results.json。</div>`;
  }
  const nLow = state.results.stats && state.results.stats.low_info;
  if (nLow) {
    box.innerHTML += `<div class="muted" style="margin-top:4px">已跳过 ${nLow} 张低信息图`
      + `（图表/文本类内容为主，无局部特征可验）。</div>`;
  }
  box.querySelectorAll('.card').forEach((el) => {
    el.onclick = () => showIntraDetail(entries[+el.dataset.i]);
  });
}

/* ---------------------------------------------------------------- Tab: 取证 */

function renderForensic() {
  const box = $('#page-forensic');
  const items = (state.results.flags || []).filter((f) => f.flags.length);
  if (!items.length) {
    box.innerHTML = '<div class="muted">取证分析无异常标记。</div>';
    return;
  }
  const cat = { ID: [], AI: [], PS: [], META: [] };
  for (const f of items) {
    for (const fl of f.flags) cat[classifyFlag(fl)[2]].push([f, fl]);
  }
  // 每图结论汇总：已确认 / 自带标识 / 可疑 / 疑似
  const vc = { confirmed: 0, declared: 0, likely: 0, suspect: 0 };
  for (const f of state.results.flags || []) {
    if (f.ai_verdict && vc[f.ai_verdict.level] !== undefined) vc[f.ai_verdict.level]++;
  }
  const summary = Object.keys(vc).filter((k) => vc[k])
    .map((k) => `<span class="badge ${VERDICT_LABEL[k][1]}">${VERDICT_LABEL[k][0]} ${vc[k]}</span>`).join('');
  const sec = (title, list) => list.length ? `
    <h3 class="sec">${title} <span class="n">${list.length}</span></h3>
    <div class="forensic-list">${list.map(([f, fl]) => {
      const [name, badge, _grp, robust] = classifyFlag(fl);
      const r = state.assets.get(f.asset_id) || {};
      const v = f.ai_verdict && VERDICT_LABEL[f.ai_verdict.level];
      const chips = idChips(fl);
      return `
      <div class="f-item">
        <div class="head">
          <img class="thumb" src="${api.mediaUrl(r.path)}" data-open="${r.path}">
          <div>
            <div>${escHtml(shortName(r.name, 40))}</div>
            <div class="muted" style="font-size:12px">${escHtml(r.src_kind)} · ${escHtml(shortName(r.src_file, 34))}</div>
          </div>
          <span class="badge ${badge}">${name}</span>
          <span class="badge grn">置信 ${(fl.confidence * 100).toFixed(0)}%</span>
          ${v ? `<span class="badge ${v[1]}">${v[0]}</span>` : ''}
          ${robust === 'meta' ? '<span class="badge gray" title="元数据类标识：裁剪/重存/转格式后会丢失，丢失≠不是 AI 生成">元数据类·重存可能丢失</span>' : ''}
          ${robust === 'pixel' ? '<span class="badge gray" title="像素类证据：抗裁剪重存">像素类·抗裁剪</span>' : ''}
        </div>
        <div class="flag-detail">${escHtml(fl.detail)}</div>
        ${chips ? `<div class="id-row">${chips}</div>` : ''}
        ${fl.evidence ? `<div class="evidence-row">
          <div><img src="${api.mediaUrl(fl.evidence)}" data-open="${fl.evidence}"><div class="cap">证据图</div></div>
        </div>` : ''}
      </div>`;
    }).join('')}</div>` : '';

  box.innerHTML = (summary ? `<div class="verdict-row">${summary}</div>` : '') +
    sec('🪪 生成标识 / 水印 ID', cat.ID) +
    sec('🤖 AI 生成 / 修改嫌疑', cat.AI) +
    sec('🖌 PS / 编辑拼接痕迹', cat.PS) +
    sec('🏷 元数据', cat.META);
  box.querySelectorAll('[data-open]').forEach((el) => {
    el.onclick = () => api.openPath(el.dataset.open);
  });
}


/* ---------------------------------------------------------------- 数据核查（Excel） */

const XL_LEVEL = { '强证据': 'red', '中置信': 'org', '弱线索': 'blu', 'info': 'gray' };
const XL_TYPE = {
  rand_formula: '随机函数', formula_overview: '公式套用概览', offset_formula: '偏移公式',
  formula_cache_mismatch: '公式与缓存值不符', formula_chain_break: '公式链断点',
  total_mismatch: '合计与明细不符', formula_no_cache: '公式无缓存值',
  col_offset: '列常量偏移', col_duplicate: '完全重复列',
  row_offset: '整行平移', row_duplicate: '完全重复行',
  arith_drift: '等差漂移', near_arith: '近等差', suffix_match: '相邻同后缀',
  suffix_step_shift: '同后缀+整步漂移', col_frac_match: '跨列小数尾数一致',
  digit_preference: '末位数字集中', rng_fingerprint: '随机数弱指纹',
  precision_inconsistent: '列内精度不一致', precision_group_mismatch: '组间精度不一致',
  precision_unrounded: '计算值未舍入', precision_implausible: '精度超出常识',
  seq_reuse: '重复序列/同种子复用', workbook_meta: '工作簿元数据',
};

function renderExcel() {
  const box = $('#page-excel');
  if (!box) return;
  const ec = state.results && state.results.excel_checks;
  if (!ec || !(ec.files || []).length) {
    box.innerHTML = '<div class="muted">本次未做数据核查（未勾选“数据核查”，或输入里没有 xlsx / xlsm 表格）。</div>';
    return;
  }
  const sm = ec.summary || {};
  const summary = ['强证据', '中置信', '弱线索', 'info'].filter((k) => sm[k])
    .map((k) => `<span class="badge ${XL_LEVEL[k]}">${k} ${sm[k]}</span>`).join('');
  const files = ec.files.map((f) => {
    if (f.error) {
      return `<div class="f-item"><div class="head"><b>${escHtml(shortName(f.file, 46))}</b>
        <span class="badge red">读取失败</span></div>
        <div class="flag-detail">${escHtml(f.error)}</div></div>`;
    }
    if (f.skipped) {
      return `<div class="f-item"><div class="head"><b>${escHtml(shortName(f.file, 46))}</b>
        <span class="badge gray">跳过</span></div>
        <div class="flag-detail">${escHtml(f.skipped)}</div></div>`;
    }
    const items = (f.findings || []).map((it) => `
      <div class="flag-line">
        <span class="badge ${XL_LEVEL[it.level] || 'gray'}">${escHtml(it.level)}</span>
        <span class="badge gray">${escHtml(XL_TYPE[it.type] || it.type)}</span>
        ${it.cells ? `<span class="id-chip"><b>范围</b> ${escHtml(it.cells)}</span>` : ''}
        <div class="flag-detail" style="width:100%">${escHtml(it.detail)}</div>
      </div>`).join('');
    return `<div class="f-item">
      <div class="head"><b>${escHtml(shortName(f.file, 46))}</b>
        <span class="muted" style="font-size:12px">${escHtml(f.format || '')} ·
          ${(f.sheets || []).length} 个工作表 · ${(f.findings || []).length} 条</span>
      </div>
      ${items || '<div class="muted">未发现痕迹。</div>'}
    </div>`;
  }).join('');
  box.innerHTML = (summary ? `<div class="verdict-row">${summary}</div>` : '') +
    '<div class="muted" style="margin-bottom:10px;font-size:12.5px">口径：只查“偏移参数”' +
    '（一组数据在另一组基础上整体加/减固定常数，或沿行/列按固定步长漂移）与随机数、' +
    '末位数字、精度痕迹；不检测数据之间的计算关系。结论是痕迹，不是造假判定，' +
    '强证据同样需要人工复核。</div>' +
    `<div class="forensic-list">${files}</div>`;
}

/* ---------------------------------------------------------------- 详情可视化 */

function showTab(name) {
  for (const t of document.querySelectorAll('.tab')) {
    t.classList.toggle('active', t.dataset.tab === name);
  }
  for (const p of ['similar', 'intra', 'forensic', 'excel']) {
    $(`#page-${p}`).hidden = p !== name;
  }
}
document.querySelectorAll('.tab').forEach((t) => {
  t.onclick = () => showTab(t.dataset.tab);
});

/* 全局详情弹层：两模式共用 canvas 查看器（不再借道单批页切换） */
function openDetailModal(statsHtml, backFn) {
  const modal = $('#detail-modal');
  if (modal._esc) window.removeEventListener('keydown', modal._esc);
  modal.hidden = false;
  modal.querySelector('.stats').innerHTML = statsHtml;
  // 清掉上一次详情（图内复用总览）插入的簇 chips，防止跨详情类型残留
  modal.querySelectorAll('.cluster-chips').forEach((el) => el.remove());
  const close = () => {
    if (modal._esc) window.removeEventListener('keydown', modal._esc);
    modal._esc = null;
    modal.hidden = true;
    backFn();
  };
  modal.querySelector('.back-btn').onclick = close;
  modal.querySelector('.dm-close').onclick = close;
  modal._esc = (e) => { if (e.key === 'Escape') close(); };
  window.addEventListener('keydown', modal._esc);
}
function detailHeaderHtml(statsHtml, backFn) {
  openDetailModal(statsHtml, backFn);
}

/* 单批顶栏：高级参数折叠（偏离默认时亮黄点） */
$('#btn-adv').onclick = () => {
  $('#adv-panel').hidden = !$('#adv-panel').hidden;
};
function markAdvDot() {
  const off = parseFloat($('#opt-ncc').value) !== 0.8
    || parseInt($('#opt-minin').value, 10) !== 16;
  $('#adv-dot').hidden = !off;
}
$('#opt-ncc').oninput = markAdvDot;
$('#opt-minin').oninput = markAdvDot;

/** 通用叠加视图：
 *  双图模式（imgB 提供时）：A 左 B 右，连线跨中缝（图片间相似）
 *  单图模式（imgB=null）：整图只画一次，连线在图内连接源区↔重复区（图内复用总览）
 *  多簇：每个簇一对选区/一组连线用同一色相（半透明），chip 可逐簇开关 */
function buildViewer({ imgA, imgB = null, clusters, gap = 24 }) {
  const canvas = $("#viewer");
  const ctx = canvas.getContext("2d");
  const single = !imgB;
  const scene = { wA: imgA.width, hA: imgA.height,
                  wB: single ? 0 : imgB.width, hB: single ? 0 : imgB.height };
  const offB = single ? 0 : scene.wA + gap;
  let scale = 1, panX = 0, panY = 0;
  const vis = clusters.map(() => true);

  const hueColor = (i, a) => `hsla(${(i * 47 + 13) % 360} 88% 60% / ${a})`;

  function fit() {
    const wrap = $("#viewer-wrap");
    const availW = wrap.clientWidth - 4, availH = Math.max(300, wrap.clientHeight - 4);
    const sceneW = offB + scene.wB || scene.wA;
    scale = Math.min(availW / sceneW, availH / Math.max(scene.hA, scene.hB), 1);
    panX = (availW - sceneW * scale) / 2;
    panY = (availH - Math.max(scene.hA, scene.hB) * scale) / 2;
    requestAnimationFrame(draw);
  }

  function draw() {
    const wrap = $("#viewer-wrap");
    const W = wrap.clientWidth, H = wrap.clientHeight;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = W * dpr; canvas.height = H * dpr;
    canvas.style.width = W + "px"; canvas.style.height = H + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = cssVar("--viewer-bg", "#0b0e14");
    ctx.fillRect(0, 0, W, H);
    ctx.save();
    ctx.translate(panX, panY);
    ctx.scale(scale, scale);
    ctx.imageSmoothingEnabled = scale < 3;

    ctx.drawImage(imgA, 0, 0);
    if (!single) ctx.drawImage(imgB, offB, 0);

    const showPoly = $("#vw-poly").checked;
    const showLines = $("#vw-lines").checked;
    const showDots = $("#vw-dots").checked;

    clusters.forEach((c, ci) => {
      if (!vis[ci]) return;
      if (showPoly) {
        for (const [poly, dx] of [[c.polyA, 0], [c.polyB, offB]]) {
          if (!poly || poly.length < 3) continue;
          ctx.beginPath();
          poly.forEach((p, i) => i ? ctx.lineTo(p[0] + dx, p[1]) : ctx.moveTo(p[0] + dx, p[1]));
          ctx.closePath();
          ctx.fillStyle = hueColor(ci, 0.32);
          ctx.fill();
          ctx.strokeStyle = hueColor(ci, 0.95);
          ctx.lineWidth = 2 / scale;
          ctx.stroke();
        }
      }
      const ms = c.matches || [];
      if (!ms.length) return;
      const step = Math.max(1, Math.ceil(ms.length / 220));
      if (showLines) {
        ctx.lineWidth = 1 / scale;
        ctx.strokeStyle = hueColor(ci, 0.45);
        ms.forEach((m, i) => {
          if (i % step) return;
          ctx.beginPath();
          ctx.moveTo(m[0], m[1]);
          ctx.lineTo(m[2] + offB, m[3]);
          ctx.stroke();
        });
      }
      if (showDots) {
        ctx.fillStyle = hueColor(ci, 0.85);
        ms.forEach((m, i) => {
          if (i % step) return;
          ctx.beginPath();
          ctx.arc(m[0], m[1], 3 / scale, 0, 7);
          ctx.fill();
          ctx.beginPath();
          ctx.arc(m[2] + offB, m[3], 3 / scale, 0, 7);
          ctx.fill();
        });
      }
    });
    ctx.restore();

    ctx.fillStyle = cssVar("--muted", "rgba(139,160,191,.85)");
    ctx.font = "12px sans-serif";
    ctx.fillText(single ? "图内复用总览（同色选区 + 同色连线 = 同一复用簇）"
                        : "图 A（源）", panX + 8, panY + 16);
    if (!single) ctx.fillText("图 B（重复/同源）", panX + (offB + 8) * scale, panY + 16);
  }

  let dragging = false, lastX = 0, lastY = 0;
  canvas.onmousedown = (e) => { dragging = true; lastX = e.clientX; lastY = e.clientY; canvas.style.cursor = "grabbing"; };
  const onMouseUp = () => { dragging = false; canvas.style.cursor = "grab"; };
  window.addEventListener("mouseup", onMouseUp);
  canvas.onmousemove = (e) => {
    if (!dragging) return;
    panX += e.clientX - lastX; panY += e.clientY - lastY;
    lastX = e.clientX; lastY = e.clientY;
    requestAnimationFrame(draw);
  };
  canvas.onwheel = (e) => {
    e.preventDefault();
    const k = e.deltaY < 0 ? 1.15 : 1 / 1.15;
    const rect = canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    panX = mx - (mx - panX) * k;
    panY = my - (my - panY) * k;
    scale *= k;
    requestAnimationFrame(draw);
  };
  $("#vw-lines").onchange = draw;
  $("#vw-poly").onchange = draw;
  $("#vw-dots").onchange = draw;
  $("#vw-fit").onclick = fit;
  $("#vw-original").onclick = () => { scale = 1; requestAnimationFrame(draw); };
  $("#vw-zoom").oninput = (e) => {
    const target = e.target.value / 100;
    const k = target / scale; panX *= k; panY *= k; scale = target;
    requestAnimationFrame(draw);
  };
  document.querySelectorAll(".cluster-chip").forEach((chip) => {
    chip.onclick = () => {
      const i = +chip.dataset.ci;
      vis[i] = !vis[i];
      chip.classList.toggle("off", !vis[i]);
      requestAnimationFrame(draw);
    };
  });
  // 弹层查看器可反复打开：先摘除上一实例的窗口监听/ResizeObserver（防累积）
  if (buildViewer._cleanup) buildViewer._cleanup();
  const onWinResize = () => requestAnimationFrame(draw);
  window.addEventListener("resize", onWinResize);
  let ro = null;
  // 容器尺寸变化（分栏拖动/窗口缩放/页签切换）都触发重绘
  if (window.ResizeObserver) {
    ro = new ResizeObserver(() => requestAnimationFrame(draw));
    ro.observe($("#viewer-wrap"));
  }
  buildViewer._cleanup = () => {
    window.removeEventListener("resize", onWinResize);
    window.removeEventListener("mouseup", onMouseUp);
    if (ro) ro.disconnect();
  };
  fit();
}

function loadImg(src) {
  return new Promise((res) => {
    const im = new Image();
    im.onload = () => res(im);
    im.src = api.mediaUrl(src);
  });
}

async function showSimilarDetail(m) {
  const ra = sideAsset(m.side_a), rb = sideAsset(m.side_b);
  const ex = isExact(m);
  detailHeaderHtml(`
    <span class="badge ${ex ? "red" : "org"}">${ex ? "逐字节相同" : "SIFT 同源"}</span>
    <span class="badge ${m.same_file ? "blu" : "pur"}">${m.same_file ? "文件内" : "跨文件"}</span>
    <span>A：${shortName(ra.name, 26)}（${ra.src_kind}）</span>
    <span>B：${shortName(rb.name, 26)}（${rb.src_kind}）</span>
    ${ex ? "" : `<span>内点 ${m.geometry.inliers}</span><span>NCC ${m.similarity.ncc}</span>
    <span>重叠 ${fmtPct(m.regions.overlap_frac_a)} / ${fmtPct(m.regions.overlap_frac_b)}</span>
    <span>${m.geometry.model}/${m.geometry.variant}</span>
    <span class="muted" title="${m.verdict.reason}">${m.verdict.reason}</span>`}`,
    () => showTab("similar"));
  const [imgA, imgB] = await Promise.all([loadImg(ra.path), loadImg(rb.path)]);
  buildViewer({ imgA, imgB,
    clusters: [{ polyA: m.regions.poly_a, polyB: m.regions.poly_b,
                 matches: m.evidence.matches_sample }] });
}

/** 图内复用总览：一张图上所有复用簇同屏——每簇一对同色半透明选区
 *  + 该簇特征点的同色半透明连线；chip 逐簇开关 */
async function showIntraDetail(entry) {
  const [id, ms] = entry;
  const r = state.assets.get(id);
  if (!r || !ms.length) return showTab("intra");
  detailHeaderHtml(`
    <span class="badge red">图内复用总览 · ${ms.length} 簇</span>
    <span>${shortName(r.name, 30)}（${r.src_kind} · ${shortName(r.src_file, 28)}）</span>
    <span class="muted">同色选区=同一复用对，连线=其特征点对应</span>`,
    () => showTab("intra"));
  // 簇 chips（开关 + 统计）；每次打开重建，先移除上一份防重复堆叠
  document.querySelectorAll("#detail-modal .cluster-chips").forEach((el) => el.remove());
  const chipBox = document.createElement("div");
  chipBox.className = "viewer-tools cluster-chips";
  chipBox.innerHTML = ms.map((p, i) => {
    // 同迁移簇合并（区域物理重叠且迁移方向/距离一致）：标出由几簇并成
    const nMerge = (p.merged_from || []).length;
    return `
    <button class="btn small cluster-chip" data-ci="${i}"
      style="border-color:hsl(${(i * 47 + 13) % 360} 88% 60%);"
      title="${nMerge ? `由簇 ${[p.cluster, ...p.merged_from.map((x) => x.cluster)].join("、")} 合并（区域重叠且迁移一致）` : ""}">
      ● 簇${p.cluster}${nMerge ? ` 合并×${nMerge + 1}` : ""} 内点${p.geometry.inliers} NCC${p.similarity.ncc}</button>`;
  }).join("");
  const tools = $("#detail-modal .viewer-tools");
  tools.parentNode.insertBefore(chipBox, tools.nextSibling);

  const img = await loadImg(r.path);
  buildViewer({
    imgA: img, imgB: null,
    clusters: ms.map((p) => ({
      polyA: p.regions.poly_a, polyB: p.regions.poly_b,
      matches: p.evidence.matches_sample,
    })),
  });
}

/* ---------------------------------------------------------------- 模式导航（阶段 5） */

function switchMode(m) {
  for (const b of document.querySelectorAll('#mode-nav .mode')) {
    b.classList.toggle('active', b.dataset.mode === m);
  }
  for (const p of ['batch', 'library', 'settings']) {
    $(`#page-${p}`).hidden = p !== m;
  }
}
document.querySelectorAll('#mode-nav .mode').forEach((b) => {
  b.onclick = () => switchMode(b.dataset.mode);
});

/* ---------------------------------------------------------------- 特征库（来源单元） */

const dbState = {
  dir: localStorage.getItem("cc_db") || "",
  sources: [],
  selected: null,
  query: null,
};
if (dbState.dir) {
  $("#db-dir-label").textContent = dbState.dir;
  refreshSources();
}

$("#btn-db-dir").onclick = async () => {
  const d = await api.selectSource("dir");
  if (d) {
    dbState.dir = d;
    localStorage.setItem("cc_db", d);
    $("#db-dir-label").textContent = d;
    dbState.selected = null;
    refreshSources();
  }
};

async function libOp(op, extra = {}) {
  if (!dbState.dir) { alert("请先选择特征库目录"); return null; }
  if (state.running) return null;
  state.running = true;
  $("#btn-run").disabled = true;
  $("#btn-stop").hidden = false;
  $("#progress-row").hidden = false;
  setProgress(0, "执行库操作…");
  const res = await api.runDbOp({
    op, dbDir: dbState.dir,
    config: (typeof cfgState !== 'undefined' && cfgState.path) || '',
    ...extra,
  });
  state.running = false;
  $("#btn-run").disabled = false;
  $("#btn-stop").hidden = true;
  if (!res.ok) { setProgress(-1, "失败：" + (res.error || "未知")); return null; }
  setProgress(1, "完成");
  return api.readResults(res.resultsPath);
}

/* ---------------- 来源列表（干净卡片：点选 = 详情，操作在详情工具条） */

async function refreshSources(selectId) {
  if (!dbState.dir) return;
  const data = await libOp("sources");
  if (!data) return;
  dbState.sources = data.sources || [];
  const st = data.stats || {};
  $("#db-stats").textContent =
    `${st.sources} 来源 · ${st.images} 图 · ${st.features} 特征`;
  $("#lib-source-count").textContent = `(${dbState.sources.length})`;
  renderSourceList(selectId);
}

function renderSourceList(selectId) {
  const box = $("#source-list");
  if (!dbState.sources.length) {
    box.innerHTML = '<div class="muted" style="font-size:12.5px;padding:8px 4px">'
      + '尚无来源。一次导入（文件/目录）= 一个来源单元。</div>';
    return;
  }
  box.innerHTML = dbState.sources.map((s) => `
    <div class="source-card${s.source_id === dbState.selected ? " selected" : ""}"
         data-id="${s.source_id}">
      <div class="sc-name" title="${s.name}">${s.name}</div>
      <div class="sc-id">${s.source_id}</div>
      <div class="sc-meta">${s.files} 文件 · ${s.images} 图
        ${s.low_info ? `（${s.low_info} 低信息）` : ""}<br>
        ${s.features} 特征 · ${s.disk_mb}MB · ${s.created_at.slice(5, 16)}</div>
    </div>`).join("");
  box.querySelectorAll(".source-card").forEach((card) => {
    card.onclick = () => selectSource(card.dataset.id);
  });
  if (selectId) selectSource(selectId);
}

async function selectSource(sourceId) {
  dbState.selected = sourceId;
  renderSourceList();
  libShowTab("source");
  const data = await libOp("detail", { sourceId });
  if (!data) return;
  renderSourceDetail(data.detail);
}

function renderSourceDetail(d) {
  const box = $("#source-detail");
  box.innerHTML = `
    <div class="sd-head">
      <b style="font-size:15px">${d.name}</b>
      <span class="muted" style="font-size:12px">${d.source_id} ·
        ${d.images.length} 图 · ${d.imports.length} 次导入</span>
      <span class="flex1"></span>
      <button class="btn small" id="sd-append">＋ 追加导入</button>
      <button class="btn small danger" id="sd-remove">删除来源</button>
    </div>
    <div class="img-grid">` + d.images.map((im) => {
      const loc = im.locator || {};
      const pos = [loc.page ? `p${loc.page}` : null,
                   loc.media_name ? shortName(loc.media_name, 24) : null,
                   loc.byte_span ? `@${loc.byte_span[0]}` : null]
        .filter(Boolean).join(" · ") || "—";
      return `
      <div class="img-cell" data-open="${im.path}" title="${loc.file_path || im.name}">
        <img src="${api.mediaUrl(im.path)}" loading="lazy">
        <div class="ic-name">${shortName(im.name, 22)}</div>
        <div class="ic-meta">${im.width}×${im.height} · ${im.n_desc}特征
          ${im.low_info ? '<span class="badge gray">低信息</span>' : ""}</div>
        <div class="ic-meta">${im.src_kind} · ${pos}</div>
      </div>`;
    }).join("") + "</div>";
  box.querySelector("#sd-append").onclick = appendImport;
  box.querySelector("#sd-remove").onclick = removeCurrentSource;
  box.querySelectorAll("[data-open]").forEach((el) => {
    el.onclick = () => api.openPath(el.dataset.open);
  });
}

async function removeCurrentSource() {
  const s = dbState.sources.find((x) => x.source_id === dbState.selected);
  if (!s) return;
  if (!confirm(`删除来源「${s.name}」？\n仅删除该来源的索引与元数据，其他来源不受影响。`)) return;
  const data = await libOp("remove", { sourceId: s.source_id });
  if (!data) return;
  setProgress(1, `已删除：${data.stats.removed}`);
  dbState.selected = null;
  $("#source-detail").innerHTML = '<div class="muted" style="padding:24px;'
    + 'text-align:center">左侧选择一个来源单元查看图片清单与追溯链。</div>';
  refreshSources();
}

/* ---------------- 导入 */

async function importNewSource(pick) {
  const input = await pick();
  if (!input) return;
  const name = input.split(/[\\/]/).pop();
  const data = await libOp("import", { input, sourceName: name });
  if (!data) return;
  setProgress(1, `入库完成：来源「${name}」新增 ${data.stats.added} 张图`);
  refreshSources(data.stats.source_id);   // 选中新来源并展开详情
}
$("#btn-lib-import").onclick = () => importNewSource(
  async () => (await api.selectSource("file"))[0] || null);
$("#btn-lib-import-dir").onclick = () => importNewSource(
  async () => api.selectSource("dir"));

async function appendImport() {
  const files = await api.selectSource("file");
  if (!files || !files.length) return;
  const data = await libOp("import", { input: files[0], sourceId: dbState.selected });
  if (!data) return;
  setProgress(1, `追加完成：新增 ${data.stats.added} 张图（重复自动跳过）`);
  refreshSources(dbState.selected);
}

$("#btn-lib-verify").onclick = async () => {
  const data = await libOp("verify");
  if (!data) return;
  const st = data.stats || {};
  setProgress(1, st.ok ? "校验通过：清单与哈希表一致 ✓"
    : `校验发现 ${st.problems.length} 个问题`);
  if (!st.ok) alert("校验问题：\n" + st.problems.slice(0, 8).join("\n"));
};

/* ---------------- 子页签 + 检索（查询图预览 → 检索） */

function libShowTab(t) {
  for (const b of document.querySelectorAll('.lib-tab')) {
    b.classList.toggle('active', b.dataset.ltab === t);
  }
  $("#lib-page-search").hidden = t !== "search";
  $("#lib-page-source").hidden = t !== "source";
}
document.querySelectorAll(".lib-tab").forEach((b) => {
  b.onclick = () => libShowTab(b.dataset.ltab);
});

$("#btn-db-query").onclick = async () => {
  const files = await api.selectSource("file");
  if (!files || !files.length) return;
  dbState.query = files[0];
  const im = new Image();
  im.onload = () => {
    $("#q-thumb").src = api.mediaUrl(dbState.query);
    $("#q-name").textContent = shortName(dbState.query, 40);
    $("#q-name").title = dbState.query;
    $("#q-dim").textContent = `${im.naturalWidth}×${im.naturalHeight}`;
  };
  im.src = api.mediaUrl(dbState.query);
  $("#q-preview").hidden = false;
  $("#btn-query-run").disabled = false;
  libShowTab("search");
};

$("#btn-query-run").onclick = async () => {
  if (!dbState.query) return;
  const data = await libOp("query", {
    input: dbState.query,
    topK: parseInt($("#lib-topk").value, 10) || 8,
    nccThr: parseFloat($("#lib-ncc").value) || 0.8,
    minInliers: parseInt($("#lib-minin").value, 10) || 16,
  });
  if (!data) return;
  renderDbResults(data);
  setProgress(1, `检索完成（ANN ${data.stats.ann_ms}ms，总计 ${data.stats.took_ms}ms，`
    + `${data.stats.sources_searched} 来源）`);
};

function renderDbResults(r) {
  const box = $("#db-results");
  const exactM = (r.matches || []).filter(isExact);
  const verified = (r.matches || []).filter((m) => !isExact(m) && m.verdict.level === "verified");
  const qa = r.assets && r.assets[0] ? r.assets[0] : {};
  let html = "";
  if (exactM.length) {
    html += `<h3 class="sec">🟰 精确重复（逐字节相同）</h3>
      <div class="forensic-list">` + exactM.map((m) => {
        const e = sideAsset(m.side_b);
        return `
        <div class="f-item"><div class="head">
          <span class="badge red">SHA-256 相同</span>
          ${e.source_name ? `<span class="badge grn">来源: ${shortName(e.source_name, 14)}</span>` : ""}
          ${m.self_hit ? '<span class="badge pur">查询图自身已入库</span>' : ""}
          <div>${shortName(e.name, 40)}<div class="muted" style="font-size:12px">${e.src_kind} · ${shortName(e.src_file, 40)}</div></div>
          <button class="btn small" data-open="${e.path}">查看库内文件</button>
        </div></div>`;
      }).join("") + "</div>";
  }
  if (verified.length) {
    html += `<h3 class="sec">✅ 终验通过的同源命中</h3><div class="card-grid">` +
      verified.map((m, i) => {
        const v = sideAsset(m.side_b);
        return `
      <div class="card" data-i="${i}">
        <div class="thumbs">
          <img src="${api.mediaUrl(qa.path)}">
          <img src="${api.mediaUrl(v.path)}">
        </div>
        <div class="title">查询图 ⟷ ${shortName(v.name, 20)}</div>
        <div class="meta">
          <span class="badge org">同源</span>
          ${v.source_name ? `<span class="badge grn">来源: ${shortName(v.source_name, 14)}</span>` : ""}
          ${m.self_hit ? '<span class="badge pur">查询图自身已入库</span>' : ""}
          <span class="badge ${v.src_kind === "image" ? "blu" : "pur"}">${v.src_kind}</span>
          <span>内点 ${m.geometry.inliers}</span><span>NCC ${m.similarity.ncc}</span>
          <span>重叠 ${fmtPct(m.regions.overlap_frac_a)} / ${fmtPct(m.regions.overlap_frac_b)}</span>
          <span class="muted">票 ${m.similarity.votes}</span>
        </div>
        <div class="meta muted" style="margin-top:4px">${shortName(v.src_file, 36)}</div>
      </div>`;
      }).join("") + "</div>";
  }
  const rejected = (r.matches || []).filter(
    (m) => m.verdict.level === "rejected" && !isExact(m));
  const candM = (r.matches || []).filter(
    (m) => m.verdict.level === "candidate" && !isExact(m));
  if (candM.length) {
    html += `<h3 class="sec">🟡 候选同源（几何一致、像素相关中等——可能重渲染/缩放，供复核）</h3>
      <div class="card-grid">` + candM.map((m) => {
        const v = sideAsset(m.side_b);
        return `
      <div class="card" style="opacity:.92">
        <div class="thumbs">
          <img src="${api.mediaUrl(qa.path)}">
          <img src="${api.mediaUrl(v.path)}">
        </div>
        <div class="title">查询图 ⟷ ${shortName(v.name, 20)}</div>
        <div class="meta">
          <span class="badge org">候选</span>
          <span>内点 ${m.geometry.inliers}</span><span>NCC ${m.similarity.ncc}</span>
          <span>重叠 ${fmtPct(m.regions.overlap_frac_a)} / ${fmtPct(m.regions.overlap_frac_b)}</span>
          <span class="muted">票 ${m.similarity.votes}</span>
        </div>
        <div class="meta muted" style="margin-top:4px">${m.verdict.reason}</div>
      </div>`;
      }).join("") + "</div>";
  }
  if (rejected.length) {
    html += `<h3 class="sec">🚫 未通过终验的相似候选（${rejected.length}）——非重复</h3>
      <div class="forensic-list">` + rejected.map((m) => {
        const v = sideAsset(m.side_b);
        return `
        <div class="f-item"><div class="head">
          <span class="badge">${m.geometry.transform_type || "?"}</span>
          <div>${shortName(v.name, 36)}
            <div class="muted" style="font-size:12px">票 ${m.similarity.votes ?? 0} · 内点 ${m.geometry.inliers ?? 0}${m.similarity.ncc != null ? ` · NCC ${m.similarity.ncc}` : ""}</div>
          </div>
          <span class="muted" style="font-size:11.5px;flex:1">${m.verdict.reason}</span>
        </div></div>`;
      }).join("") + "</div>";
  }
  if (!exactM.length && !verified.length && !candM.length) {
    html += '<div class="muted">库中未发现同源或重复内容。</div>'
      + '<div class="muted" style="font-size:12px;margin-top:6px">提示：请确认查询图的内容已随某次导入进入特征库'
      + '（查询图本身不需要入库；若其内容在库中无同源副本，这就是正确结论）。</div>';
  }
  box.innerHTML = html;
  box.querySelectorAll("[data-open]").forEach((el) => {
    el.onclick = () => api.openPath(el.dataset.open);
  });
  box.querySelectorAll(".card").forEach((el) => {
    el.onclick = () => showDbDetail(r, +el.dataset.i);
  });
}

async function showDbDetail(r, i) {
  const verified = (r.matches || []).filter((m) => !isExact(m) && m.verdict.level === "verified");
  const m = verified[i];
  const v = sideAsset(m.side_b);
  const qa = r.assets && r.assets[0] ? r.assets[0] : {};
  const loc = v.locator || {};
  detailHeaderHtml(`
    <span class="badge org">特征库命中 · 终验通过</span>
    ${v.source_name ? `<span class="badge grn">来源: ${shortName(v.source_name, 16)}</span>` : ""}
    <span>查询图（${qa.width}×${qa.height}）</span>
    <span>库内：${shortName(v.name, 26)}（${v.src_kind}${loc.page ? ` 第${loc.page}页` : ""}${loc.media_name ? ` · ${shortName(loc.media_name, 20)}` : ""}）</span>
    <span>内点 ${m.geometry.inliers}</span><span>NCC ${m.similarity.ncc}</span>
    <span>重叠 ${fmtPct(m.regions.overlap_frac_a)} / ${fmtPct(m.regions.overlap_frac_b)}</span>
    <span>ANN 票数 ${m.similarity.votes}</span>`,
    () => {});       // 弹层关闭即回到原界面，无需模式切换
  const [imgA, imgB] = await Promise.all([
    loadImg(qa.path), loadImg(v.path)]);
  buildViewer({ imgA, imgB,
    clusters: [{ polyA: m.regions.poly_a, polyB: m.regions.poly_b,
                 matches: m.evidence.matches_sample }] });
}

/* ---------------------------------------------------------------- 设置 */

const cfgState = { path: localStorage.getItem("cc_config") || "" };

function applyDefaults() {
  let d = {};
  try { d = JSON.parse(localStorage.getItem("cc_defaults") || "{}"); } catch { /* 忽略坏数据 */ }
  $("#def-ncc").value = d.ncc ?? 0.8;
  $("#def-minin").value = d.minInliers ?? 16;
  $("#def-topk").value = d.topK ?? 8;
  // 数据核查默认值（设置页控件可能不存在于旧版 index.html → 全部可选链）
  if ($("#def-xl-rel")) $("#def-xl-rel").value = d.xlMinRelation ?? 5;
  if ($("#def-xl-stats")) $("#def-xl-stats").value = d.xlMinStats ?? 20;
  if ($("#def-xl-drift")) $("#def-xl-drift").value = d.xlMinDrift ?? 4;
  if ($("#def-xl-max")) $("#def-xl-max").value = d.xlMaxFindings ?? 20;
  if ($("#def-xl-csv")) $("#def-xl-csv").checked = !!d.xlCsv;
  $("#opt-ncc").value = d.ncc ?? 0.8;
  $("#opt-minin").value = d.minInliers ?? 16;
  $("#lib-ncc").value = d.ncc ?? 0.8;
  $("#lib-minin").value = d.minInliers ?? 16;
  $("#lib-topk").value = d.topK ?? 8;
  markAdvDot();
}

$("#btn-def-save").onclick = () => {
  localStorage.setItem("cc_defaults", JSON.stringify({
    ncc: parseFloat($("#def-ncc").value) || 0.8,
    minInliers: parseInt($("#def-minin").value, 10) || 16,
    topK: parseInt($("#def-topk").value, 10) || 8,
  }));
  applyDefaults();
  $("#def-status").textContent = "已保存 ✓（已应用到各界面输入框）";
  setTimeout(() => { $("#def-status").textContent = ""; }, 2500);
};

// 数据核查默认值：与图片阈值同一套持久化（localStorage cc_defaults），
// 运行时经主进程转成 --excel-* 覆盖引擎（优先级：界面 > 配置文件 > 内置默认）。
const XL_DEF_KEYS = ["xlMinRelation", "xlMinStats", "xlMinDrift", "xlMaxFindings", "xlCsv"];
$("#btn-xl-save").onclick = () => {
  let cur = {};
  try { cur = JSON.parse(localStorage.getItem("cc_defaults") || "{}"); } catch { /* 忽略 */ }
  localStorage.setItem("cc_defaults", JSON.stringify({
    ...cur,
    xlMinRelation: parseInt($("#def-xl-rel")?.value, 10) || 5,
    xlMinStats: parseInt($("#def-xl-stats")?.value, 10) || 20,
    xlMinDrift: parseInt($("#def-xl-drift")?.value, 10) || 4,
    xlMaxFindings: parseInt($("#def-xl-max")?.value, 10) || 20,
    xlCsv: !!$("#def-xl-csv")?.checked,
  }));
  applyDefaults();
  $("#xl-status").textContent = "已保存 ✓（下次检测生效）";
  setTimeout(() => { $("#xl-status").textContent = ""; }, 2500);
};

async function loadConfigToEditor() {
  if (!cfgState.path) { $("#config-editor").value = ""; return; }
  $("#config-path-label").textContent = cfgState.path;
  const r = await api.readTextFile(cfgState.path);
  $("#config-editor").value = r.ok ? r.text : "";
  $("#config-status").textContent = r.ok ? "" : "读取失败：" + r.error;
}

$("#btn-config-pick").onclick = async () => {
  const p = await api.saveConfigPath(cfgState.path);
  if (!p) return;
  cfgState.path = p;
  localStorage.setItem("cc_config", p);
  await loadConfigToEditor();
};

$("#btn-config-template").onclick = async () => {
  if (!cfgState.path) {
    const p = await api.saveConfigPath(cfgState.path);
    if (!p) return;
    cfgState.path = p;
    localStorage.setItem("cc_config", p);
  }
  if (state.running) return;
  state.running = true;
  $("#btn-stop").hidden = false;
  $("#progress-row").hidden = false;
  setProgress(0, "生成配置模板…");
  const res = await api.runDbOp({ op: "write-config", dbDir: ".", path: cfgState.path });
  state.running = false;
  $("#btn-stop").hidden = true;
  if (!res.ok) { setProgress(-1, "模板生成失败：" + (res.error || "")); return; }
  setProgress(1, "模板已生成");
  await loadConfigToEditor();
};

$("#btn-config-save").onclick = async () => {
  if (!cfgState.path) { alert("请先选择或新建配置文件"); return; }
  const r = await api.writeTextFile(cfgState.path, $("#config-editor").value);
  $("#config-status").textContent = r.ok ? "已保存 ✓（界面阈值仍是运行时覆盖）"
    : "保存失败：" + r.error;
};

applyDefaults();
loadConfigToEditor();

/* 透明磨砂开关：只在设置页持久化偏好（主进程 settings.json），
   窗口透明性在创建时决定 → 重启生效。预览模式无桥时静默跳过。 */
(async () => {
  if (typeof api.getAppearance !== 'function') return;
  try {
    const a = await api.getAppearance();
    const box = $('#opt-transparency');
    box.checked = !!a.transparency;
    box.onchange = () => api.setTransparency(box.checked);
  } catch { /* 预览模式：保持默认勾选，无操作 */ }
})();

/* 外观滑杆（透明度 / 磨砂程度，LabPan §6）：纯 CSS 变量实时生效，无需重截屏
   （canvas 图层不变，只改 filter 半径与雾面 alpha）；localStorage 记忆。
   磨砂 pct→--frost-blur 0~42px；透明度 pct→雾面 alpha 在主题 [min,max] 间插值。 */
function applyAppearanceVars() {
  const read = (key, dflt) => {
    const n = parseInt(localStorage.getItem(key) || '', 10);
    return Number.isFinite(n) ? Math.min(100, Math.max(0, n)) : dflt;
  };
  const frost = read('cc_frost', 66);
  const alpha = read('cc_alpha', 60);
  const cs = getComputedStyle(document.documentElement);
  const mn = parseFloat(cs.getPropertyValue('--fog-a-min')) || 0.22;
  const mx = parseFloat(cs.getPropertyValue('--fog-a-max')) || 0.9;
  const s = document.documentElement.style;
  s.setProperty('--frost-blur', (frost / 100 * 42).toFixed(1) + 'px');
  s.setProperty('--fog-a', (mn + (mx - mn) * alpha / 100).toFixed(3));
  return { frost, alpha };
}
(() => {
  const v = applyAppearanceVars();
  const fa = $('#opt-alpha'), ff = $('#opt-frost');
  fa.value = String(v.alpha);
  ff.value = String(v.frost);
  fa.oninput = () => { localStorage.setItem('cc_alpha', fa.value); applyAppearanceVars(); };
  ff.oninput = () => { localStorage.setItem('cc_frost', ff.value); applyAppearanceVars(); };
})();

/* ---------------------------------------------------------------- 窗口外观（缩放 / 主题 / 三键）
   无边框窗口后顶栏兼任标题栏（拖拽在 CSS，-webkit-app-region）。本段只接线：
   缩放下拉（预设档，读实际值不撒谎）、主题切换（midnight/daylight，localStorage
   首帧引导在 index.html）、窗口三键（闭集合动作经 IPC 回主进程）。 */

function zoomLabel(z) { return Math.round(z * 100) + '%'; }

(function initZoomMenu() {
  const btn = $("#zoom-btn");
  const list = $("#zoom-list");
  const root = $("#zoom-menu");
  const presets = api.getZoomPresets ? api.getZoomPresets() : [1];
  let open = false;
  let current = null;

  list.innerHTML = presets.map((p) =>
    `<button type="button" role="option" class="pop-menu__item" data-zoom="${p}" aria-selected="false">${zoomLabel(p)}</button>`
  ).join("");

  function render() {
    btn.textContent = current === null ? "—" : zoomLabel(current);
    list.querySelectorAll(".pop-menu__item").forEach((it) => {
      const on = current !== null && Math.abs(parseFloat(it.dataset.zoom) - current) < 1e-6;
      it.classList.toggle("on", on);
      it.setAttribute("aria-selected", on ? "true" : "false");
    });
  }
  async function refresh() {
    try { current = await api.getZoom(); } catch { current = null; }
    render();
  }
  function setOpen(v) {
    open = v;
    list.hidden = !v;
    btn.setAttribute("aria-expanded", v ? "true" : "false");
    if (v) refresh();   // 每次打开如实读 webContents 实际值（Ctrl+滚轮改过也不撒谎）
  }
  btn.addEventListener("click", (e) => { e.stopPropagation(); setOpen(!open); });
  list.addEventListener("click", async (e) => {
    const it = e.target.closest(".pop-menu__item");
    if (!it) return;
    try { current = await api.setZoom(parseFloat(it.dataset.zoom)); } catch { /* 桥断静默 */ }
    render();
    setOpen(false);
  });
  document.addEventListener("click", (e) => { if (open && !root.contains(e.target)) setOpen(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && open) setOpen(false); });
  refresh();
})();

(function initThemeToggle() {
  const btn = $("#theme-btn");
  function apply(t) {
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem("cc_theme", t); } catch { /* 隐私模式等，忽略 */ }
    btn.title = t === "daylight" ? "切换到午夜主题" : "切换到晴空主题";
    window.dispatchEvent(new Event("resize"));   // viewer 画布按新底重绘
  }
  apply(document.documentElement.dataset.theme === "daylight" ? "daylight" : "midnight");
  btn.addEventListener("click", () =>
    apply(document.documentElement.dataset.theme === "daylight" ? "midnight" : "daylight"));
})();

(function initWindowButtons() {
  const maxBtn = $("#win-max");
  const maxIcon = $("#win-max-icon");
  const MAX_SVG = '<rect x="3.5" y="3.5" width="9" height="9" rx="1.6"/>';
  const RESTORE_SVG = '<rect x="5" y="3" width="8" height="8" rx="1.4"/>' +
    '<path d="M11 11.6v0.4a1.6 1.6 0 0 1-1.6 1.6H4.6A1.6 1.6 0 0 1 3 12V7.6A1.6 1.6 0 0 1 4.6 6H5"/>';
  function setMaximized(on) {
    maxIcon.innerHTML = on ? RESTORE_SVG : MAX_SVG;
    const label = on ? "向下还原" : "最大化";
    maxBtn.title = label;
    maxBtn.setAttribute("aria-label", label);
  }
  $("#win-min").addEventListener("click", () => void api.windowAction("minimize"));
  maxBtn.addEventListener("click", () => void api.windowAction("toggle-maximize"));
  $("#win-close").addEventListener("click", () => void api.windowAction("close"));
  api.getWindowState().then((s) => setMaximized(!!(s && s.maximized))).catch(() => {});
  api.onWindowState((s) => setMaximized(!!(s && s.maximized)));   // 双击标题栏也跟手
})();

/* ---------------------------------------------------------------- 侧栏拖拽调宽 */

(function initSidebarSplit() {
  const side = $("#sidebar");
  const split = $("#side-split");
  const saved = parseFloat(localStorage.getItem("cc_sidew"));
  if (saved >= 150 && saved <= 520) side.style.width = saved + "px";
  let dragging = false;
  split.onmousedown = (e) => {
    dragging = true;
    split.classList.add("active");
    e.preventDefault();
  };
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const w = Math.min(520, Math.max(150, e.clientX));
    side.style.width = w + "px";
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    split.classList.remove("active");
    localStorage.setItem("cc_sidew", side.offsetWidth);
    window.dispatchEvent(new Event("resize"));   // 触发 viewer 重排
  });
})();
