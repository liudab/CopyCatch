'use strict';
/* global api */ // preload 注入

const $ = (sel) => document.querySelector(sel);
const state = {
  source: null, results: null, outdir: null, images: new Map(),
  detail: null, running: false,
};

/* ---------------------------------------------------------------- 公共 */

function fmtPct(x) { return (x * 100).toFixed(1) + '%'; }

function imgThumb(id, h = 130) {
  const r = state.images.get(id);
  if (!r) return '';
  const ratio = r.width / r.height;
  return `<img src="${api.mediaUrl(r.path)}" style="height:${h}px;width:${Math.min(50, Math.max(16, h * ratio / 4))}%">`;
}

function rec(id) { return state.images.get(id) || {}; }
function shortName(p, n = 46) {
  const s = String(p).split(/[\\/]/).pop();
  return s.length > n ? s.slice(0, n - 6) + '…' + s.slice(-4) : s;
}

function classifyFlag(f) {
  const map = {
    ai_generated_tag: ['AI 生成标记', 'red', 'AI'],
    ai_freq_suspect: ['AI 生成嫌疑', 'pur', 'AI'],
    ai_model: ['AI 模型判定', 'red', 'AI'],
    ps_edit_tag: ['PS 编辑痕迹', 'red', 'PS'],
    ela_anomaly: ['编辑/拼接痕迹', 'org', 'PS'],
    noise_inconsistency: ['拼接/平滑痕迹', 'org', 'PS'],
    jpeg_recompress: ['重压缩异常', 'org', 'PS'],
    c2pa_manifest: ['C2PA 内容凭证', 'blu', 'META'],
    metadata_stripped: ['元数据缺失', 'blu', 'META'],
  };
  return map[f.type] || [f.type, 'org', 'PS'];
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
  state.images.clear();
  for (const im of state.results.images) state.images.set(im.id, im);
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

  // 徽标
  const nSim = R.similar.length;
  const nIntra = R.intra.filter((x) => x.n_clusters > 0).length;
  const nFor = R.forensic.filter((x) => x.suspicious).length;
  $('#badge-similar').innerHTML = nSim ? `<span class="n">${nSim}</span>` : '';
  $('#badge-intra').innerHTML = nIntra ? `<span class="n">${nIntra}</span>` : '';
  $('#badge-forensic').innerHTML = nFor ? `<span class="n">${nFor}</span>` : '';

  renderSidebar();
  renderSimilar();
  renderIntra();
  renderForensic();
  showTab('similar');
}

function renderSidebar() {
  const bySrc = new Map();
  const flagged = new Set();
  for (const s of state.results.similar) {
    flagged.add(rec(s.a_id).src_file); flagged.add(rec(s.b_id).src_file);
  }
  for (const x of state.results.intra) {
    if (x.n_clusters > 0) flagged.add(rec(x.image_id).src_file);
  }
  for (const f of state.results.forensic) {
    if (f.suspicious) flagged.add(rec(f.image_id).src_file);
  }
  for (const im of state.results.images) {
    if (!bySrc.has(im.src_file)) bySrc.set(im.src_file, []);
    bySrc.get(im.src_file).push(im);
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
  $('#side-count').textContent = `(${bySrc.size} 个 / ${state.results.images.length} 图)`;
}

/* ---------------------------------------------------------------- Tab: 相似 */

function renderSimilar() {
  const box = $('#page-similar');
  if (!state.results.similar.length) {
    box.innerHTML = '<div class="muted">未发现相似/同源图片对。</div>';
    return;
  }
  box.innerHTML = '<div class="card-grid">' + state.results.similar.map((s, i) => `
    <div class="card" data-i="${i}">
      <div class="thumbs">
        <img src="${api.mediaUrl(rec(s.a_id).path)}">
        <img src="${api.mediaUrl(rec(s.b_id).path)}">
      </div>
      <div class="title">${shortName(rec(s.a_id).name, 20)} ⟷ ${shortName(rec(s.b_id).name, 20)}</div>
      <div class="meta">
        <span class="badge ${s.exact ? 'red' : 'org'}">${s.exact ? '完全相同' : '同源 ' + fmtPct(s.overlap_b)}</span>
        ${s.same_file ? '<span class="badge blu">文件内</span>' : '<span class="badge pur">跨文件</span>'}
        ${s.exact ? '' : `<span>内点 ${s.inliers}</span><span>NCC ${s.ncc}</span>`}
      </div>
      <div class="meta muted" style="margin-top:4px">
        ${rec(s.a_id).src_kind} · ${shortName(rec(s.a_id).src_file, 26)}<br>
        ${rec(s.b_id).src_kind} · ${shortName(rec(s.b_id).src_file, 26)}
      </div>
    </div>`).join('') + '</div>';
  box.querySelectorAll('.card').forEach((el) => {
    el.onclick = () => showSimilarDetail(state.results.similar[+el.dataset.i]);
  });
}

/* ---------------------------------------------------------------- Tab: 图片内重复 */

function renderIntra() {
  const box = $('#page-intra');
  const hits = state.results.intra.filter((x) => x.n_clusters > 0);
  if (!hits.length) {
    box.innerHTML = '<div class="muted">所有图片内部未检出重复视野。</div>';
    return;
  }
  box.innerHTML = '<div class="card-grid">' + hits.map((x, i) => `
    <div class="card" data-i="${i}">
      <div class="thumbs"><img src="${api.mediaUrl(rec(x.image_id).path)}"></div>
      <div class="title">${shortName(rec(x.image_id).name, 24)}</div>
      <div class="meta">
        <span class="badge red">${x.n_clusters} 处重复</span>
        <span class="badge org">${rec(x.image_id).src_kind}</span>
        <span class="muted">${shortName(rec(x.image_id).src_file, 30)}</span>
      </div>
    </div>`).join('') + '</div>';
  box.querySelectorAll('.card').forEach((el) => {
    el.onclick = () => {
      const x = hits[+el.dataset.i];
      showIntraDetail(x, 0);
    };
  });
}

/* ---------------------------------------------------------------- Tab: 取证 */

function renderForensic() {
  const box = $('#page-forensic');
  const items = state.results.forensic.filter((f) => f.flags.length);
  if (!items.length) {
    box.innerHTML = '<div class="muted">取证分析无异常标记。</div>';
    return;
  }
  const cat = { PS: [], AI: [], META: [] };
  for (const f of items) {
    for (const fl of f.flags) cat[classifyFlag(fl)[2]].push([f, fl]);
  }
  const sec = (title, list, cls) => list.length ? `
    <h3 class="sec">${title} <span class="n">${list.length}</span></h3>
    <div class="forensic-list">${list.map(([f, fl], i) => {
      const [name, badge] = classifyFlag(fl);
      const r = rec(f.image_id);
      return `
      <div class="f-item">
        <div class="head">
          <img class="thumb" src="${api.mediaUrl(r.path)}" data-open="${r.path}">
          <div>
            <div>${shortName(r.name, 40)}</div>
            <div class="muted" style="font-size:12px">${r.src_kind} · ${shortName(r.src_file, 34)}</div>
          </div>
          <span class="badge ${badge}">${name}</span>
          <span class="badge grn">置信 ${(fl.confidence * 100).toFixed(0)}%</span>
        </div>
        <div class="flag-detail">${fl.detail}</div>
        ${fl.evidence ? `<div class="evidence-row">
          <div><img src="${api.mediaUrl(fl.evidence)}" data-open="${fl.evidence}"><div class="cap">证据图</div></div>
        </div>` : ''}
      </div>`;
    }).join('')}</div>` : '';

  box.innerHTML =
    sec('🤖 AI 生成 / 修改嫌疑', cat.AI, 'pur') +
    sec('🖌 PS / 编辑拼接痕迹', cat.PS, 'org') +
    sec('🏷 元数据与内容凭证', cat.META, 'blu');
  box.querySelectorAll('[data-open]').forEach((el) => {
    el.onclick = () => api.openPath(el.dataset.open);
  });
}

/* ---------------------------------------------------------------- 详情可视化 */

function showTab(name) {
  for (const t of document.querySelectorAll('.tab')) {
    t.classList.toggle('active', t.dataset.tab === name);
  }
  for (const p of ['similar', 'intra', 'forensic', 'db', 'detail']) {
    $(`#page-${p}`).hidden = p !== name;
  }
}
document.querySelectorAll('.tab').forEach((t) => {
  t.onclick = () => showTab(t.dataset.tab);
});

function detailHeaderHtml(statsHtml, backFn) {
  $('#page-detail').innerHTML = `
    <div class="detail-head">
      <button class="btn small back-btn">← 返回</button>
      <div class="stats">${statsHtml}</div>
    </div>
    <div class="viewer-tools">
      <label><input type="checkbox" id="vw-lines" checked> 特征点连线</label>
      <label><input type="checkbox" id="vw-poly" checked> 重复区域</label>
      <label><input type="checkbox" id="vw-dots" checked> 特征点</label>
      <span class="flex1"></span>
      <span>缩放</span><input type="range" id="vw-zoom" min="20" max="400" value="100">
      <button class="btn small" id="vw-fit">适应窗口</button>
      <button class="btn small" id="vw-original">1:1</button>
      <span class="legend">源区<span class="box" style="background:rgba(80,150,255,.45)"></span>
      重复区<span class="box" style="background:rgba(255,60,80,.45)"></span></span>
    </div>
    <div id="viewer-wrap"><canvas id="viewer"></canvas></div>`;
  $('#page-detail .back-btn').onclick = backFn;
  showTab('detail');
}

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
    ctx.fillStyle = "#0b0e14";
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

    ctx.fillStyle = "rgba(139,160,191,.85)";
    ctx.font = "12px sans-serif";
    ctx.fillText(single ? "图内复用总览（同色选区 + 同色连线 = 同一复用簇）"
                        : "图 A（源）", panX + 8, panY + 16);
    if (!single) ctx.fillText("图 B（重复/同源）", panX + (offB + 8) * scale, panY + 16);
  }

  let dragging = false, lastX = 0, lastY = 0;
  canvas.onmousedown = (e) => { dragging = true; lastX = e.clientX; lastY = e.clientY; canvas.style.cursor = "grabbing"; };
  window.addEventListener("mouseup", () => { dragging = false; canvas.style.cursor = "grab"; });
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
  window.addEventListener("resize", () => requestAnimationFrame(draw));
  // 容器尺寸变化（分栏拖动/窗口缩放/页签切换）都触发重绘
  if (window.ResizeObserver) {
    new ResizeObserver(() => requestAnimationFrame(draw)).observe($("#viewer-wrap"));
  }
  fit();
}

function loadImg(src) {
  return new Promise((res) => {
    const im = new Image();
    im.onload = () => res(im);
    im.src = api.mediaUrl(src);
  });
}

async function showSimilarDetail(s) {
  detailHeaderHtml(`
    <span class="badge ${s.exact ? "red" : "org"}">${s.exact ? "逐字节相同" : "SIFT 同源"}</span>
    <span class="badge ${s.same_file ? "blu" : "pur"}">${s.same_file ? "文件内" : "跨文件"}</span>
    <span>A：${shortName(rec(s.a_id).name, 26)}（${rec(s.a_id).src_kind}）</span>
    <span>B：${shortName(rec(s.b_id).name, 26)}（${rec(s.b_id).src_kind}）</span>
    ${s.exact ? "" : `<span>内点 ${s.inliers}</span><span>NCC ${s.ncc}</span>
    <span>重叠 ${fmtPct(s.overlap_a)} / ${fmtPct(s.overlap_b)}</span>
    <span>${s.model}/${s.variant}</span>`}`,
    () => showTab("similar"));
  if (s.exact) {
    const [imgA, imgB] = await Promise.all([
      loadImg(rec(s.a_id).path), loadImg(rec(s.b_id).path)]);
    buildViewer({ imgA, imgB, clusters: [{ polyA: s.poly_a, polyB: s.poly_b, matches: [] }] });
    return;
  }
  const [imgA, imgB] = await Promise.all([
    loadImg(rec(s.a_id).path), loadImg(rec(s.b_id).path)]);
  buildViewer({ imgA, imgB,
    clusters: [{ polyA: s.poly_a, polyB: s.poly_b, matches: s.matches_sample }] });
}

/** 图内复用总览：一张图上所有复用簇同屏——每簇一对同色半透明选区
 *  + 该簇特征点的同色半透明连线；chip 逐簇开关 */
async function showIntraDetail(x) {
  const verified = x.pairs.filter((p) => p.verified);
  if (!verified.length) return showTab("intra");
  const r = rec(x.image_id);
  detailHeaderHtml(`
    <span class="badge red">图内复用总览 · ${verified.length} 簇</span>
    <span>${shortName(r.name, 30)}（${r.src_kind} · ${shortName(r.src_file, 28)}）</span>
    <span class="muted">同色选区=同一复用对，连线=其特征点对应</span>`,
    () => showTab("intra"));
  // 簇 chips（开关 + 统计）
  const chipBox = document.createElement("div");
  chipBox.className = "viewer-tools";
  chipBox.innerHTML = verified.map((p, i) => `
    <button class="btn small cluster-chip" data-ci="${i}"
      style="border-color:hsl(${(i * 47 + 13) % 360} 88% 60%);">
      ● 簇${p.cluster} 内点${p.inliers} NCC${p.structure_ncc}</button>`).join("");
  const tools = $("#page-detail .viewer-tools");
  tools.parentNode.insertBefore(chipBox, tools.nextSibling);

  const img = await loadImg(r.path);
  buildViewer({
    imgA: img, imgB: null,
    clusters: verified.map((p) => ({
      polyA: p.dup_polygon_mapped_back, polyB: p.dup_polygon_in_image,
      matches: p.matches_sample,
    })),
  });
}

/* ---------------------------------------------------------------- 特征库查重 */

const dbState = { dir: localStorage.getItem("cc_db") || "" };
if (dbState.dir) $("#db-dir-label").textContent = dbState.dir;

$("#btn-db-dir").onclick = async () => {
  const d = await api.selectSource("dir");
  if (d) {
    dbState.dir = d;
    localStorage.setItem("cc_db", d);
    $("#db-dir-label").textContent = d;
  }
};
$("#btn-db-index").onclick = async () => {
  const files = await api.selectSource("file");
  if (files && files.length) runDbOp("index", files[0]);
};
$("#btn-db-index-dir").onclick = async () => {
  const d = await api.selectSource("dir");
  if (d) runDbOp("index", d);
};
$("#btn-db-query").onclick = async () => {
  const files = await api.selectSource("file");
  if (files && files.length) runDbOp("query", files[0]);
};

async function runDbOp(op, input) {
  if (!dbState.dir) { alert("请先选择特征库目录"); return; }
  if (state.running) return;
  state.running = true;
  $("#btn-run").disabled = true;
  $("#btn-stop").hidden = false;
  $("#progress-row").hidden = false;
  setProgress(0, op === "index" ? "入库中…" : "检索中…");
  const res = await api.runDbOp({ op, input, dbDir: dbState.dir, topK: 8 });
  state.running = false;
  $("#btn-run").disabled = false;
  $("#btn-stop").hidden = true;
  if (!res.ok) { setProgress(-1, "失败：" + (res.error || "未知")); return; }
  const data = await api.readResults(res.resultsPath);
  state.outdir = res.outdir;
  $("#btn-outdir").hidden = false;
  $("#btn-outdir").onclick = () => api.openPath(res.outdir);
  $("#tabs").hidden = false;
  if (op === "index") {
    $("#db-stats").textContent =
      `库内 ${data.images} 图 / ${data.features} 特征 / ${data.shards} 分片（本次新增 ${data.added}）`;
    setProgress(1, `入库完成：新增 ${data.added} 张图`);
    showTab("db");
    $("#db-results").innerHTML = '<div class="ok-text">入库完成 ✓</div>';
    return;
  }
  renderDbResults(data);
  setProgress(1, `检索完成（ANN ${data.ann_ms}ms，总计 ${data.took_ms}ms）`);
}

function renderDbResults(r) {
  const box = $("#db-results");
  const n = (r.verified || []).length + (r.exact || []).length;
  $("#badge-db").innerHTML = n ? `<span class="n">${n}</span>` : "";
  let html = "";
  if (r.exact && r.exact.length) {
    html += `<h3 class="sec">🟰 精确重复（逐字节相同）</h3>
      <div class="forensic-list">` + r.exact.map((e) => `
        <div class="f-item"><div class="head">
          <span class="badge red">SHA-256 相同</span>
          <div>${shortName(e.name, 40)}<div class="muted" style="font-size:12px">${e.src_kind} · ${shortName(e.src_file, 40)}</div></div>
          <button class="btn small" data-open="${e.path}">查看库内文件</button>
        </div></div>`).join("") + "</div>";
  }
  if (r.verified && r.verified.length) {
    html += `<h3 class="sec">✅ 终验通过的同源命中</h3><div class="card-grid">` +
      r.verified.map((v, i) => `
      <div class="card" data-i="${i}">
        <div class="thumbs">
          <img src="${api.mediaUrl(r.query)}">
          <img src="${api.mediaUrl(v.path)}">
        </div>
        <div class="title">查询图 ⟷ ${shortName(v.name, 20)}</div>
        <div class="meta">
          <span class="badge org">同源</span>
          <span class="badge ${v.src_kind === "image" ? "blu" : "pur"}">${v.src_kind}</span>
          <span>内点 ${v.inliers}</span><span>NCC ${v.ncc}</span>
          <span>重叠 ${fmtPct(v.overlap_a)} / ${fmtPct(v.overlap_b)}</span>
          <span class="muted">票 ${v.votes}</span>
        </div>
        <div class="meta muted" style="margin-top:4px">${shortName(v.src_file, 36)}</div>
      </div>`).join("") + "</div>";
  } else if (!r.exact || !r.exact.length) {
    html += '<div class="muted">库中未发现同源或重复内容。</div>';
  }
  box.innerHTML = html;
  box.querySelectorAll("[data-open]").forEach((el) => {
    el.onclick = () => api.openPath(el.dataset.open);
  });
  box.querySelectorAll(".card").forEach((el) => {
    el.onclick = () => showDbDetail(r, +el.dataset.i);
  });
  showTab("db");
}

async function showDbDetail(r, i) {
  const v = r.verified[i];
  detailHeaderHtml(`
    <span class="badge org">特征库命中 · 终验通过</span>
    <span>查询图（${r.width}×${r.height}）</span>
    <span>库内：${shortName(v.name, 26)}（${v.src_kind}）</span>
    <span>内点 ${v.inliers}</span><span>NCC ${v.ncc}</span>
    <span>重叠 ${fmtPct(v.overlap_a)} / ${fmtPct(v.overlap_b)}</span>
    <span>ANN 票数 ${v.votes}</span>`,
    () => showTab("db"));
  const [imgA, imgB] = await Promise.all([
    loadImg(r.query), loadImg(v.path)]);
  buildViewer({ imgA, imgB,
    clusters: [{ polyA: v.poly_a, polyB: v.poly_b, matches: v.matches_sample }] });
}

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
