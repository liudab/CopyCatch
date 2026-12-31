#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把取证页 GUI 改动同时应用到 Electron 与 Tauri 两份渲染器（两份必须保持一致）。
用法：python _bench/forensic_ref/patch_gui.py"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.stdout.reconfigure(encoding="utf-8")

NEW_CLASSIFY = r'''const SOURCE_LABEL = {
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
}'''

NEW_RENDER = r'''function renderForensic() {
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
}'''

NEW_CSS = '''.verdict-row { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.id-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
.id-chip {
  display: inline-flex; align-items: center; gap: 6px; max-width: 100%;
  padding: 2px 8px; border-radius: 999px; font-size: 11.5px;
  background: var(--acc-soft); color: var(--fg); border: 1px solid var(--acc-border);
  font-family: Consolas, "Cascadia Mono", monospace; word-break: break-all;
}
.id-chip b { color: var(--muted); font-weight: 500; }
'''

for js in (ROOT / "app" / "renderer" / "app.js", ROOT / "app-tauri" / "ui" / "app.js"):
    s = js.read_text(encoding="utf-8")
    s2, n1 = re.subn(r"function classifyFlag\(f\) \{.*?\n\}\n", lambda m: NEW_CLASSIFY + "\n", s, count=1, flags=re.S)
    s3, n2 = re.subn(r"function renderForensic\(\) \{.*?\n\}\n", lambda m: NEW_RENDER + "\n", s2, count=1, flags=re.S)
    assert n1 == 1 and n2 == 1, (js, n1, n2)
    js.write_text(s3, encoding="utf-8")
    print("patched", js.relative_to(ROOT))

for css in (ROOT / "app" / "renderer" / "style.css", ROOT / "app-tauri" / "ui" / "style.css"):
    s = css.read_text(encoding="utf-8")
    anchor = ".flag-detail { color: var(--muted); font-size: 12.5px; }\n"
    assert s.count(anchor) == 1, css
    s = s.replace(anchor, anchor + NEW_CSS)
    css.write_text(s, encoding="utf-8")
    print("patched", css.relative_to(ROOT))
