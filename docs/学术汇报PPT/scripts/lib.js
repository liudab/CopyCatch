// lib.js — CopyCatch 学术汇报 PPT 的版式与绘图工具（pptxgenjs）
// 画布 13.33×7.5 英寸；配色/字体只在本文件定义，幻灯片脚本只引用常量。
const pptxgen = require('pptxgenjs');
const fs = require('fs');
const path = require('path');

const W = 13.33, H = 7.5, M = 0.55, CW = W - 2 * M;        // 页宽/页高/页边距/内容宽
// 背景 → 主色 → 强调色（与产品界面的语义色一致：蓝=源区/候选，绿=verified，琥珀=candidate，珊瑚红=重复区/强调）
const BG = 'F6F8FB', DARK = '0F1218', DARK2 = '1A2130', PRIMARY = '16233F', BLUE = '4F8CFF', ACCENT = 'FF5D73',
  OK = '37C98B', WARN = 'FFB84D', MUTED = '5C6A80', TEXT = '243046', LINE = 'D9DFEA', WHITE = 'FFFFFF',
  TINT = 'EEF2F9', TINT2 = 'E3ECFB', P2 = '3A4D78', P3 = '6C7FA6', P4 = 'A9B6CF',
  ON_DARK = 'E9EDF6', ON_DARK_MUTED = '8EA0BF';
const F = '微软雅黑', FC = 'Consolas';
const A = (f) => path.join(__dirname, '..', 'assets', f);
const LH = 1.32;                                           // 微软雅黑行高 ≈ 1.32 em

// ---------- 字宽估算（QA 脚本 qa_check.py 用同一套规则） ----------
function em(cp) {
  if (cp === 32) return 0.3;
  if (cp >= 0x2e80 || (cp >= 0x2460 && cp <= 0x24ff) || (cp >= 0xff00 && cp <= 0xffef)) return 1;   // CJK / 带圈数字 / 全角
  if (cp >= 0x2000 && cp <= 0x2bff) return 1;            // 箭头、数学符号、制表符等按全角保守估计
  if (cp >= 0x0370 && cp <= 0x04ff) return 0.62;         // 希腊/西里尔
  if (cp < 0x80) return /[A-Z0-9]/.test(String.fromCodePoint(cp)) ? 0.6 : /[a-z]/.test(String.fromCodePoint(cp)) ? 0.53 : 0.3;
  return 0.62;
}
function textW(t, fs, bold) {                              // 文本宽度（pt）
  let w = 0; for (const ch of t) w += em(ch.codePointAt(0)) * fs * (bold ? 1.05 : 1); return w;
}
function lines(t, fs, wIn, bold) {                         // 估算行数（留 5% 余量：不同渲染器的中西文间距不同）
  const lim = wIn * 72 * 0.95; let n = 1, cur = 0;
  for (const ch of t) { const a = em(ch.codePointAt(0)) * fs * (bold ? 1.05 : 1); if (cur + a > lim) { n++; cur = a; } else cur += a; }
  return n;
}
const th = (t, fs, wIn, bold) => lines(t, fs, wIn, bold) * fs * LH / 72;   // 文本高度（英寸）

// ---------- 图片 ----------
const sizeCache = {};
function imgSize(p) {
  if (!sizeCache[p]) { const b = fs.readFileSync(p); sizeCache[p] = { w: b.readUInt32BE(16), h: b.readUInt32BE(20) }; }
  return sizeCache[p];
}
// 在 (x,y,w,h) 盒内等比放置图片，外面套圆角边框；返回边框矩形。opt.align = 'left' 时左对齐
function framed(pres, s, file, x, y, w, h, opt = {}) {
  const { w: iw, h: ih } = imgSize(A(file));
  const k = Math.min((w - 0.02) / iw, (h - 0.02) / ih), aw = iw * k, ah = ih * k;
  const ax = opt.align === 'left' ? x : x + (w - aw) / 2, ay = y + (h - ah) / 2, pad = opt.pad ?? 0.06;
  const r = { x: ax - pad, y: ay - pad, w: aw + 2 * pad, h: ah + 2 * pad };
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: r.x, y: r.y, w: r.w, h: r.h, fill: { color: opt.frame ?? WHITE },
    line: { color: opt.line ?? LINE, width: 1 }, rectRadius: opt.radius ?? 0.08,
    ...(opt.light ? {} : { shadow: { type: 'outer', color: '8A97AE', blur: 8, offset: 2, angle: 90, opacity: 0.16 } }) });
  s.addImage({ path: A(file), x: ax, y: ay, w: aw, h: ah });
  return r;
}

function init(pres) {
  const T = (s, text, x, y, w, h, o = {}) => s.addText(text, { x, y, w, h, fontFace: o.code ? FC : F, fontSize: o.size ?? 14,
    color: o.color ?? TEXT, bold: !!o.bold, italic: !!o.italic, align: o.align ?? 'left', valign: o.valign ?? 'top', margin: 0 });
  // 多段文本：每段独立成段（避免同一段落内混排多个 pPr）
  const para = (s, items, x, y, w, h, o = {}) => s.addText(items.map((it, i) => ({ text: it.t, options: {
    fontFace: it.code ? FC : F, fontSize: it.size ?? o.size ?? 13, bold: !!it.bold, color: it.color ?? o.color ?? TEXT,
    breakLine: i < items.length - 1, paraSpaceAfter: it.after ?? 0, align: it.align ?? o.align ?? 'left' } })),
    { x, y, w, h, margin: 0, valign: o.valign ?? 'top', fontFace: F });
  const box = (s, x, y, w, h, o = {}) => { s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: o.radius ?? 0.08,
    fill: o.fill === 'none' ? { color: WHITE, transparency: 100 } : { color: o.fill ?? WHITE }, line: o.line === 'none' ? { color: o.fill ?? WHITE, width: 0 } : { color: o.line ?? LINE, width: o.lw ?? 1 } }); };
  const chip = (s, text, x, y, o = {}) => {                // 小标签；返回宽度
    const fsz = o.size ?? 12, w = textW(text, fsz, true) / 72 + 0.26, h = o.h ?? 0.32;
    box(s, x, y, w, h, { fill: o.fill ?? TINT2, line: o.line ?? 'none', radius: 0.06 });
    T(s, text, x, y, w, h, { size: fsz, bold: true, color: o.color ?? PRIMARY, align: 'center', valign: 'middle' });
    return w;
  };
  const arrow = (s, x1, y1, x2, y2, color = P3, lw = 1.5) => s.addShape(pres.shapes.LINE, { x: x1, y: y1, w: x2 - x1, h: y2 - y1,
    line: { color, width: lw, endArrowType: 'triangle' } });
  const hline = (s, x, y, w, color = LINE) => s.addShape(pres.shapes.LINE, { x, y, w, h: 0, line: { color, width: 0.75 } });
  const sq = (s, x, y, color, size = 0.12) => box(s, x, y, size, size, { fill: color, line: 'none', radius: 0.02 });
  const caption = (s, text, x, y, w, o = {}) => T(s, text, x, y, w, th(text, o.size ?? 12, w) + 0.04, { size: o.size ?? 12, color: o.color ?? MUTED });
  // 带小色块 + 标题 + 说明的行（无边框，靠间距分组）；返回底部 y
  const row = (s, x, y, w, o) => {
    const ns = o.nameSize ?? 15, ds = o.descSize ?? 12.5, color = o.color ?? BLUE, ind = o.ind ?? 0.24;
    sq(s, x, y + ns * LH / 72 / 2 - 0.06, color);
    T(s, o.name, x + ind, y, w - ind, th(o.name, ns, w - ind, true) + 0.02, { size: ns, bold: true, color: o.nameColor ?? PRIMARY });
    let b = y + th(o.name, ns, w - ind, true) + 0.03;
    if (o.desc) { T(s, o.desc, x + ind, b, w - ind, th(o.desc, ds, w - ind) + 0.02, { size: ds, color: o.descColor ?? TEXT }); b += th(o.desc, ds, w - ind); }
    return b + (o.pad ?? 0);
  };
  const table = (s, rows, x, y, w, colW, o = {}) => s.addTable(rows.map((r, ri) => r.map((c, ci) => ({ text: String(c), options: {
    fontFace: F, fontSize: o.size ?? 12, color: ri === 0 ? PRIMARY : TEXT, bold: ri === 0 || (o.boldFirst && ci === 0),
    fill: { color: ri === 0 ? TINT : WHITE }, align: ci === 0 ? 'left' : (o.align ?? 'left'), valign: 'middle', margin: [3, 6, 3, 6] } }))),
    { x, y, w, colW, border: { type: 'solid', pt: 0.75, color: LINE }, fontFace: F, ...(o.rowH ? { rowH: o.rowH } : {}) });
  const chartBase = (o = {}) => ({ chartArea: { fill: { color: WHITE } }, plotArea: { fill: { color: WHITE } }, plotBorder: { pt: 0, color: WHITE },
    catAxisLabelFontFace: F, catAxisLabelFontSize: 12, catAxisLabelColor: MUTED, catAxisLineColor: LINE, catGridLine: { style: 'none' },
    valAxisLabelFontFace: F, valAxisLabelFontSize: 12, valAxisLabelColor: MUTED, valAxisLineColor: LINE, valGridLine: { color: 'E4E9F2', size: 0.5 },
    legendFontFace: F, legendFontSize: 12, legendColor: MUTED, legendPos: 'b',
    dataLabelFontFace: F, dataLabelFontSize: 12, dataLabelColor: TEXT,
    titleFontFace: F, titleFontSize: 13, titleColor: PRIMARY, titleAlign: 'left', titleBold: true, showTitle: false,
    showLegend: false, ...o });

  let pageNo = 0, TOTAL = 24;
  const head = (s, kicker, title, dark = false) => {
    T(s, kicker, M, 0.34, 9, 0.28, { size: 13, bold: true, color: BLUE });
    T(s, title, M, 0.62, CW, 0.68, { size: 34, bold: true, color: dark ? ON_DARK : PRIMARY });
  };
  const foot = (s, src, dark = false) => {
    pageNo += 1;
    if (src) T(s, src, M, 6.98, CW - 1.3, 0.3, { size: 12, color: dark ? ON_DARK_MUTED : MUTED });
    T(s, `${String(pageNo).padStart(2, '0')} / ${TOTAL}`, W - M - 1.1, 6.98, 1.1, 0.3, { size: 12, color: dark ? ON_DARK_MUTED : MUTED, align: 'right' });
  };
  return { T, para, box, chip, arrow, hline, sq, caption, row, table, chartBase, head, foot, get page() { return pageNo; }, set total(n) { TOTAL = n; } };
}

module.exports = { pptxgen, W, H, M, CW, BG, DARK, DARK2, PRIMARY, BLUE, ACCENT, OK, WARN, MUTED, TEXT, LINE, WHITE, TINT, TINT2, P2, P3, P4,
  ON_DARK, ON_DARK_MUTED, F, FC, A, LH, em, textW, lines, th, imgSize, framed, init };
