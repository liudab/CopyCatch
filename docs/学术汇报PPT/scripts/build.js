// build.js — CopyCatch 学术汇报 PPT（24 页）
// 运行: NODE_PATH=<含 pptxgenjs 的 node_modules> node build.js  →  ../CopyCatch_学术汇报.pptx
// 素材: ../assets/（由 prep_assets.py 从真实引擎输出与真实界面截图整理而来）
const path = require('path');
const { pptxgen, W, H, M, CW, BG, DARK, PRIMARY, BLUE, ACCENT, OK, WARN, MUTED, TEXT, LINE, WHITE, TINT, TINT2, P2, P3, P4,
  ON_DARK, ON_DARK_MUTED, F, FC, th, textW, framed, init } = require('./lib');

const pres = new pptxgen();
pres.layout = 'LAYOUT_WIDE';
pres.title = 'CopyCatch 学术图源核查 · 学术汇报';
pres.subject = '学术图源核查系统：架构、算法与工程实现';
const L = init(pres);
L.total = 25;                                   // 总页数（页脚在生成时就写入）
const { T, para, box, chip, arrow, hline, sq, caption, row, table, chartBase, head, foot } = L;
const OUT = path.join(__dirname, '..', 'CopyCatch_学术汇报.pptx');
const light = (s) => { s.background = { color: BG }; };
const dark = (s) => { s.background = { color: DARK }; };
const hv = (s, text, x, y, w, h, o = {}) => T(s, text, x, y, w, h, { ...o, valign: 'middle' });   // 垂直居中的单行/多行文本

// ============ 01 封面 ============
{
  const s = pres.addSlide(); dark(s);
  T(s, '学术汇报 · 2026 年 12 月', 0.75, 1.2, 5.6, 0.3, { size: 15, bold: true, color: BLUE });
  T(s, 'CopyCatch', 0.75, 1.58, 5.6, 1.2, { size: 64, bold: true, color: ON_DARK });
  T(s, '学术图源核查系统', 0.75, 2.84, 5.6, 0.66, { size: 34, bold: true, color: ON_DARK });
  T(s, '图内重复 · 图间同源 · 特征库溯源 · 取证标记', 0.75, 3.56, 6.0, 0.36, { size: 17, bold: true, color: BLUE });
  T(s, '面向生物医学论文图片的查重与取证桌面工具：自动抽取文档内嵌图，定位重复区域，并把每条结论追溯到源文件与页码。',
    0.75, 4.08, 5.5, 1.1, { size: 15, color: 'C3CDE0' });
  T(s, '候选只做召回，结论只出自局部几何 + 像素双闸', 0.75, 5.5, 5.7, 0.34, { size: 15, bold: true, color: ACCENT });
  framed(pres, s, 'ui_detail_intra.png', 6.75, 1.25, 5.9, 4.3, { frame: '1A2130', line: '2E3A52' });
  caption(s, '叠加查看器：单图内部 13 处重复区域，源区与重复区以同色连线对应', 6.75, 5.5, 5.9, { color: ON_DARK_MUTED });
  foot(s, '', true);
}

// ============ 02 背景与问题 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '01 · 背景与问题', '稿件里的图，复制得越来越隐蔽');
  let y = 1.52;
  for (const [n, d] of [
    ['文档里的图「看不见」', 'PDF / DOCX / PPTX 的内嵌图要先抽出来，并记住页码与出处，否则结论无从追溯。'],
    ['副本会「变形」', '镜像、旋转、缩放、换色，或只把一块面板裁下来贴进新图——哈希比对与肉眼都失效。'],
    ['误报代价高', '同类染色的「家族相似」、文字标签、图表轴线，都能凑出几何一致的假簇。'],
  ]) y = row(s, M, y, 5.95, { name: n, desc: d, nameSize: 17, descSize: 13.5, pad: 0.2 });
  s.addShape(pres.shapes.RECTANGLE, { x: 0, y: 4.9, w: 6.55, h: 1.2, fill: { color: TINT }, line: { color: TINT, width: 0 } });
  T(s, '目标', M, 4.9, 1.0, 1.2, { size: 13, bold: true, color: BLUE, valign: 'middle' });
  T(s, '对一批稿件或图集，自动回答：谁复制了谁、复制了哪一块、证据是什么。', M + 1.0, 4.9, 4.95, 1.2, { size: 18, bold: true, color: PRIMARY, valign: 'middle' });
  const rx = 6.75, rw = 6.03;
  framed(pres, s, 'robust_1.png', rx, 1.5, rw, 1.25);
  caption(s, '水平镜像副本：1127 内点 · NCC 1.00 · 重叠 63% / 65%', rx, 2.78, rw);
  framed(pres, s, 'robust_5.png', rx, 3.2, rw, 2.05);
  caption(s, '把一块面板贴进另一张图：828 内点 · NCC 0.999 · 仅占目标图 13.8%', rx, 5.42, rw);
  foot(s, '图示：CopyCatch 对演示副本对的实际判定输出（本机实测，GPU 精确 KNN）');
}

// ============ 03 一页看懂（通俗版：算法与核心能力） ============
{
  const s = pres.addSlide(); light(s);
  head(s, '一页看懂 · 算法与核心能力', 'CopyCatch 是怎么认出「图被复制」的？');
  // 认图四步（主线）
  const steps = [
    ['找细节点', '像认人先记痣：在图里挑出成千上万个细节点，记住每个点周围的样子。', '算法：SIFT 特征；掩膜先挡掉文字、边框和空白'],
    ['配对', '两张图里长得一样的细节点两两配上、连成线。真是抄的，会连出成百上千条。', '算法：精确最近邻匹配（KNN）'],
    ['看队形', '光像还不够：这些点得符合同一种「搬法」——平移、缩放、旋转、镜像。', '算法：RANSAC 几何验证 + 镜像折叠'],
    ['验像素', '按这个搬法把两块图叠在一起，逐处比纹路。像，才下结论并框出抄了哪块。', '算法：像素相关性双闸 + 区域增长'],
  ];
  const cw = (CW - 3 * 0.2) / 4, cy = 1.42, ch = 2.2;
  steps.forEach(([t, d, a], i) => {
    const x = M + i * (cw + 0.2);
    box(s, x, cy, cw, ch, i === 3 ? { fill: TINT2, line: BLUE } : {});
    s.addShape(pres.shapes.OVAL, { x: x + 0.18, y: cy + 0.18, w: 0.44, h: 0.44, fill: { color: i === 3 ? BLUE : PRIMARY }, line: { color: WHITE, width: 1.5 } });
    hv(s, String(i + 1), x + 0.18, cy + 0.18, 0.44, 0.44, { size: 15, bold: true, color: WHITE, align: 'center' });
    T(s, t, x + 0.74, cy + 0.18, cw - 0.9, 0.44, { size: 19, bold: true, color: PRIMARY, valign: 'middle' });
    T(s, d, x + 0.18, cy + 0.76, cw - 0.36, th(d, 14, cw - 0.36) + 0.04, { size: 14 });
    T(s, a, x + 0.18, cy + 1.62, cw - 0.36, 0.46, { size: 12.5, color: MUTED });
    if (i < 3) arrow(s, x + cw + 0.03, cy + ch / 2, x + cw + 0.17, cy + ch / 2, P3, 1.5);
  });
  // 真实例子 + 三种结论
  framed(pres, s, 'robust_5.png', M, 3.8, 4.6, 1.45);
  caption(s, '例子：右图贴了左图的一小块，连线就是配上的细节点', M, 5.33, 4.6);
  const rx = 5.55, rw = 7.23;
  T(s, '看完只给三种结论', rx, 3.8, rw, 0.28, { size: 14, bold: true, color: PRIMARY });
  [['实锤', OK, '队形和像素都对上：判定复制，并画出抄了哪一块'],
   ['可疑', WARN, '队形对得上、像素不太像：不下结论，交给人复核'],
   ['排除', ACCENT, '队形或像素对不上：不算复制，不冤枉人']].forEach(([n, c, d], i) => {
    const yy = 4.18 + i * 0.42;
    sq(s, rx + 0.02, yy + 0.09, c);
    T(s, n, rx + 0.26, yy, 0.82, 0.3, { size: 15, bold: true, color: c });
    T(s, d, rx + 1.15, yy + 0.02, rw - 1.15, 0.28, { size: 13.5 });
  });
  T(s, '评测集里 28 组「长得像但不是抄」的图，0 组被冤枉', rx, 5.33, rw, 0.26, { size: 12.5, color: MUTED });
  // 它好在哪
  hline(s, M, 5.66, CW);
  T(s, '它好在哪', M, 5.74, 3, 0.24, { size: 12.5, bold: true, color: MUTED });
  const fw = (CW - 5 * 0.18) / 6;
  [['不怕「洗图」', '镜像、旋转、缩放、换色后照样认得出'],
   ['只抄一块也认得出', '贴进新图的一小块，也能框出贴的是哪里'],
   ['追得到出处', 'PDF、PPT 里的图能抽出，指回页码'],
   ['不冤枉', '只是同类染色、长得像的，不会判成复制'],
   ['看得出动过手脚', '压缩痕迹、噪声、元数据，给出可疑线索'],
   ['一模一样直接认出', '逐字节相同的文件，直接判完全重复']].forEach(([n, d], i) => {
    const x = M + i * (fw + 0.18);
    sq(s, x + 0.02, 6.05, BLUE);
    T(s, n, x + 0.22, 5.98, fw - 0.22, 0.26, { size: 13.5, bold: true, color: PRIMARY });
    T(s, d, x + 0.22, 6.26, fw - 0.22, th(d, 12.5, fw - 0.22) + 0.02, { size: 12.5 });
  });
  foot(s, '依据：ALGORITHM.md；示例与评测数字为本机实测（T37：93 例带真值评测集）');
}

// ============ 04 两种工作模式 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '03 · 工作模式', '两种编排外壳，共用同一套内核');
  const cols = [
    ['模式一 · 单批分析（session）', '无状态：输入一批文件 → 一次运行出会话报告', 'ui_batch_similar.png',
     ['文件 / 目录 / 文档一次读入，自动抽图并记录出处', '逐图图内重复 + 批内图间同源 + 取证标记', '除输出目录外零落盘；同输入同配置可完整复现']],
    ['模式二 · 特征库（library）', '有状态：一次导入 = 一个来源单元', 'ui_library_query_scaled.png',
     ['来源单元目录物理隔离，可追加、可整删', '来源内 SHA 幂等；跨来源同图允许并存', '以图查重：整图或裁剪图 → 双侧追溯链']],
  ];
  cols.forEach(([t, sub, img, pts], i) => {
    const x = i === 0 ? M : 6.78, w = 6.0;
    T(s, t, x, 1.45, w, 0.36, { size: 18, bold: true, color: PRIMARY });
    T(s, sub, x, 1.84, w, 0.26, { size: 12.5, color: MUTED });
    let yy = 2.22;
    pts.forEach((p) => { sq(s, x + 0.02, yy + 0.08, i === 0 ? BLUE : P3); T(s, p, x + 0.24, yy, w - 0.24, 0.3, { size: 13 }); yy += 0.4; });
    framed(pres, s, img, x, 3.6, w, 3.26);
  });
  foot(s, '截图：CopyCatch 桌面端实底窗口（演示集 13 个文件 / 19 张图；特征库 4 个来源 / 15 张图）');
}

// ============ 05 输入解析与追溯链 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '04 · 输入与追溯', '从文档到像素，每张图都带着出处');
  const lx = M, lw = 7.3;
  T(s, '支持的输入', lx, 1.45, lw, 0.24, { size: 12.5, bold: true, color: MUTED });
  T(s, '图片', lx, 1.74, 1.3, 0.26, { size: 14, bold: true, color: PRIMARY });
  T(s, 'jpg · jpeg · png · webp · gif（首帧）· bmp · tif / tiff · jfif', lx + 1.4, 1.75, 5.9, 0.26, { size: 13 });
  T(s, '文档', lx, 2.1, 1.3, 0.26, { size: 14, bold: true, color: PRIMARY });
  T(s, 'docx / pptx / xlsx（zip 媒体流）· pdf（PyMuPDF）· doc / ppt / xls（二进制签名扫描，尽力抽取）', lx + 1.4, 2.11, 5.9, 0.5, { size: 13 });
  T(s, 'ProbeLocator · 追溯链的节点（采集不到的字段记 None，不猜测）', lx, 2.9, lw, 0.24, { size: 12.5, bold: true, color: MUTED });
  const nodes = [['来源单元', 'source_id'], ['源文件', 'file_kind'], ['页码 / 页内框', 'page · bbox'], ['媒体名 / 偏移', 'media_name'], ['重复区域', 'poly_a/b']];
  const nw = (lw - 4 * 0.28) / 5, ny = 3.22;
  nodes.forEach(([a, b], i) => {
    const nx = lx + i * (nw + 0.28);
    box(s, nx, ny, nw, 0.68, i === 0 || i === 4 ? { fill: TINT2, line: BLUE } : {});
    para(s, [{ t: a, size: 12.5, bold: true, color: PRIMARY, after: 1, align: 'center' }, { t: b, size: 12, code: true, align: 'center' }], nx, ny, nw, 0.68, { valign: 'middle' });
    if (i < 4) arrow(s, nx + nw + 0.04, ny + 0.34, nx + nw + 0.24, ny + 0.34, P3, 1.25);
  });
  let yy = 4.18;
  for (const t of [
    'PDF 用 PyMuPDF 逐页抽图；docx / pptx / xlsx 读 zip 媒体流；旧 Office 按流签名扫描',
    '全程保 alpha：RGBA 原图的排除掩膜依赖 alpha（T19）；中文路径走 imdecode / imencode（T7）',
    '演示集：13 个文件 → 19 张图（PDF 4 页、PPTX 4 张内嵌图均自动抽取）',
  ]) { sq(s, lx + 0.02, yy + 0.08, BLUE); T(s, t, lx + 0.24, yy, lw - 0.24, th(t, 13, lw - 0.24) + 0.02, { size: 13 }); yy += th(t, 13, lw - 0.24) + 0.2; }
  const rx = 8.1, rw = 4.68;
  framed(pres, s, 'ui_library_source_cropped.png', rx, 1.45, rw, 1.95);
  caption(s, '来源详情：投稿稿件（PDF）抽出的 4 张内嵌图，各自标注页码（PDF · p1–p4）与特征数', rx, 3.44, rw);
  framed(pres, s, 'ui_batch_similar.png', rx, 4.08, rw, 2.76);
  foot(s, '演示集：自制 PDF / PPTX 各 1 份 + 11 张图片；截图为真实界面');
}

// ============ 06 自然图像掩膜 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '05 · 预处理', '掩膜先行：只让自然图像区域参与匹配');
  const rows = [
    ['mask_row1.png', '文献对比图：白底 + 文字 + 线框', 'natural 0.31 · content 0.80', '强结构像素 235,113 · 正常'],
    ['mask_row2.png', '荧光网格拼图', 'natural 0.61 · content 0.83', '强结构像素 296,513 · 正常'],
    ['mask_row3.png', '合成柱状图（项目掩膜测试夹具）', 'natural 0.13 · content 0.06', '强结构像素 1,092 · 判为低信息'],
  ];
  let yy = 1.42;
  rows.forEach(([f, t, a, b], i) => {
    T(s, t, M, yy, 7.1, 0.26, { size: 13, bold: true, color: PRIMARY });
    framed(pres, s, f, M, yy + 0.3, 7.1, 1.32, { align: 'left', light: true });
    para(s, [{ t: a, size: 13, bold: true, color: i === 2 ? ACCENT : PRIMARY, after: 2 }, { t: b, size: 12, color: MUTED }],
      M + 4.75, yy + 0.3, 2.5, 1.32, { valign: 'middle' });
    yy += 1.73;
  });
  T(s, '着色：原色 = 保留 keep｜橙 = 覆盖物（文字 / 线条）｜蓝 = 平坦区｜深灰 = 画布底色', M, 6.58, 7.1, 0.26, { size: 12, color: MUTED });
  const rx = 7.9, rw = 4.88;
  T(s, '掩膜规则', rx, 1.42, rw, 0.24, { size: 12.5, bold: true, color: MUTED });
  let ry = 1.72;
  for (const t of [
    '画布底色 / 透明区 / 文字三规则（含笔画宽度）',
    '纯色平坦块：16px 块灰度 std < 2，保护小物体',
    '规则长直线：只取近水平 / 垂直段，7px 排除带',
    '低信息判定：content_ratio < 0.15 且强结构 < 8000',
  ]) { sq(s, rx + 0.02, ry + 0.08, BLUE); T(s, t, rx + 0.24, ry, rw - 0.24, th(t, 13, rw - 0.24) + 0.02, { size: 13 }); ry += th(t, 13, rw - 0.24) + 0.16; }
  table(s, [['样例', 'natural', 'content', '强结构 px', '判定'],
    ['文献对比图', '0.31', '0.80', '235,113', '正常'], ['荧光网格', '0.61', '0.83', '296,513', '正常'], ['合成柱状图', '0.13', '0.06', '1,092', '低信息']],
    rx, 4.45, rw, [1.2, 0.95, 0.95, 1.03, 0.75], { rowH: 0.33, boldFirst: true });
  T(s, '被忽略区域的关键点不进特征集、不进索引；低信息图只保留哈希 / 全局层，结论封顶 candidate。',
    rx, 6.0, rw, th('被忽略区域的关键点不进特征集、不进索引；低信息图只保留哈希 / 全局层，结论封顶 candidate。', 12.5, rw) + 0.02, { size: 12.5 });
  foot(s, '数值：cc_features.natural_mask 对三个样例的实际输出；第三行样例取自项目掩膜测试夹具');
}

// ============ 07 分层特征 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '06 · 特征', '三通道 × 三变体的局部特征，分层只做该做的事');
  const ix = 1.25, iw = 6.5, ih = iw / 2.0987, iy = 1.78;
  ['direct（原图）', 'mirror_h（水平镜像）', 'mirror_v（垂直镜像）'].forEach((t, i) =>
    hv(s, t, ix + i * (iw / 3), 1.45, iw / 3, 0.28, { size: 12.5, bold: true, color: MUTED, align: 'center' }));
  ['B', 'G', 'R'].forEach((t, i) => hv(s, t, M, iy + i * (ih / 3), 0.6, ih / 3, { size: 15, bold: true, color: PRIMARY, align: 'center' }));
  framed(pres, s, 'fig_channels.png', ix, iy, iw, ih);
  let yy = iy + ih + 0.2;
  for (const t of [
    '行 = 工作通道 B / G / R（按方差取前 3，T17）；列 = 原图 / 水平镜像 / 垂直镜像',
    '镜像图上重新原生检测 SIFT（T3）：关键点不具镜像对称性，复用原图描述子对不上',
    'SIFT 强制吃掩膜；跨通道匹配（如 B→G）负责召回换色副本',
  ]) { sq(s, M + 0.02, yy + 0.08, BLUE); T(s, t, M + 0.24, yy, 7.0, th(t, 12.5, 7.0) + 0.02, { size: 12.5 }); yy += th(t, 12.5, 7.0) + 0.14; }
  const rx = 8.0, rw = 4.78;
  [['内容哈希 · 像素 SHA-256', '→ exact：逐字节身份（identity）'],
   ['全局哈希 · dHash / pHash', '→ 只产候选（粗筛）'],
   ['局部特征 · SIFT 3 通道 × 3 变体', '→ 候选召回 + 终验的唯一来源'],
   ['语义嵌入 · DINO / CLIP（可选）', '→ 只产候选，权重即启用']].forEach(([a, b], i) => {
    const yy2 = 1.45 + i * 1.04;
    box(s, rx, yy2, rw, 0.9, i === 2 ? { fill: TINT2, line: BLUE } : {});
    para(s, [{ t: a, size: 13.5, bold: true, color: PRIMARY, after: 2 }, { t: b, size: 12 }], rx + 0.16, yy2, rw - 0.32, 0.9, { valign: 'middle' });
  });
  T(s, '铁律 ①：verified 只能由局部特征 + 几何一致性 + 像素双闸产生。', rx, 5.72, rw, th('铁律 ①：verified 只能由局部特征 + 几何一致性 + 像素双闸产生。', 14, rw, true) + 0.02, { size: 14, bold: true, color: ACCENT });
  foot(s, '图：Fig1_荧光网格_三组.png（984×798）的 B / G / R 通道及其镜像变体');
}

// ============ 08 图内检测流水线 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '07 · 图内重复', 'detect_whole：免分割的整图自匹配');
  const steps = [['① 排除掩码', '自然图像掩膜注入'], ['② 通道 top3', '按方差取 B/G/R 前三'], ['③ 特征 3×3', '通道 × 变体各提 SIFT'],
    ['④ 自匹配', '精确 KNN · 互惠校验'], ['⑤ 迭代 RANSAC', '阶梯阈值 × 配额 24'],
    ['⑥ 平凡簇剔除', '近距排除·自映射检查'], ['⑦ 去重', '包围盒重叠·变换一致'], ['⑧ 主验证闸', 'Pearson / Spearman 双闸'],
    ['⑧b / ⑧c 复验', '九通道组合·拒绝簇分裂'], ['⑨ 区域增长 → ⑩ 记录', '贴合真实边界后可视化']];
  const bw = (CW - 4 * 0.16) / 5;
  steps.forEach(([a, b], i) => {
    const bx = M + (i % 5) * (bw + 0.16), by = i < 5 ? 1.45 : 2.22;
    box(s, bx, by, bw, 0.68, i === 7 ? { fill: TINT2, line: BLUE } : {});
    para(s, [{ t: a, size: 13, bold: true, color: PRIMARY, after: 1 }, { t: b, size: 12, color: MUTED }], bx + 0.12, by, bw - 0.24, 0.68, { valign: 'middle' });
    if (i % 5 < 4) arrow(s, bx + bw + 0.02, by + 0.34, bx + bw + 0.14, by + 0.34, P3, 1.25);
  });
  T(s, 'Fig1 荧光网格拼图（984×798）：13 个 verified 簇', M, 3.08, 4.75, 0.26, { size: 12.5, bold: true, color: PRIMARY });
  framed(pres, s, 'fig_intra.png', M, 3.4, 4.5, 3.34);
  const tx = 5.35, tw = 7.43;
  table(s, [['簇', '内点', 'NCC', '通道', '重叠比'],
    ['1', '1605', '0.860', 'R → R', '21.5%'], ['20', '625', '0.875', 'G → G', '8.7%'], ['4', '321', '0.988', 'G → R', '3.6%'],
    ['21', '257', '0.996', 'B → B', '3.4%'], ['5', '178', '0.989', 'G → G', '3.6%'], ['8', '87', '0.976', 'R → R', '3.4%'],
    ['24', '83', '0.986', 'B → B', '3.8%'], ['其余 6 簇', '31–64', '0.81–0.98', '—', '1.2–3.2%']],
    tx, 3.08, tw, [1.5, 1.3, 1.5, 1.6, 1.53], { rowH: 0.285 });
  let yy = 5.82;
  for (const t of ['每个簇给出双侧多边形、≤300 对抽样连线与原始分数（NCC / 内点 / 重叠比）',
    '近距候选在 Lowe 比值之前剔除（T13）；top-3 发射 + 互惠校验（T15）']) {
    sq(s, tx + 0.02, yy + 0.08, BLUE); T(s, t, tx + 0.24, yy, tw - 0.24, th(t, 12.5, tw - 0.24) + 0.02, { size: 12.5 }); yy += th(t, 12.5, tw - 0.24) + 0.12;
  }
  foot(s, '结果：CopyCatch 对 Fig1_荧光网格_三组.png 的单图检测输出（①–⑩ 全程确定性，⑤ 进程池并行）');
}

// ============ 09 镜像折叠 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '08 · 镜像处理', '镜像不是特例：折叠进同一个几何模型');
  framed(pres, s, 'robust_1.png', M, 1.45, CW, 2.3);
  caption(s, '水平镜像副本：1127 内点 · NCC 1.00 · 重叠 63% / 65% · transform = mirror_h', M, 3.88, CW);
  const bw = (CW - 2 * 0.36) / 3, by = 4.3, bh = 1.3;
  [['① 翻转图上重新原生检测', '关键点不具镜像对称性，复用原图描述子会对不上（T3），所以对翻转图重提 SIFT。'],
   ['② 在翻转坐标系内做 RANSAC', '该坐标系下变换保向；若先映射回原坐标再估计，真实变换是反射——MAGSAC 拒绝、部分仿射也表达不了（T2）。'],
   ['③ 把反射 F 折叠进 M', '验证后在翻转系内完成，再折叠 F·M̂；MatchResult.transform_type = mirror_h / mirror_v。']].forEach(([a, b], i) => {
    const bx = M + i * (bw + 0.36);
    box(s, bx, by, bw, bh, i === 2 ? { fill: TINT2, line: BLUE } : {});
    para(s, [{ t: a, size: 14, bold: true, color: PRIMARY, after: 4 }, { t: b, size: 12.5 }], bx + 0.16, by, bw - 0.32, bh, { valign: 'middle' });
    if (i < 2) arrow(s, bx + bw + 0.06, by + bh / 2, bx + bw + 0.3, by + bh / 2, P3, 1.5);
  });
  T(s, '近距候选在 Lowe 比值之前剔除 + 折叠后平凡自映射检查（T13）：否则每个点都会与自己的镜像孪生点配成「恒等、NCC = 1」的假簇。',
    M, 5.86, CW, 0.5, { size: 12.5, color: MUTED });
  foot(s, '结果：Fig2_DAPI_双视野.png 与其水平镜像副本的图间终验输出');
}

// ============ 10 像素级双闸与三态 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '09 · 终验', '几何一致还不够：结构像素双闸与三态判定');
  const ix = 1.8, iw = 5.95, ih = iw / 1.4649, iy = 1.76;
  ['图 A 验证区', '图 B 验证区', '重叠区结构像素'].forEach((t, i) => hv(s, t, ix + i * (iw / 3), 1.45, iw / 3, 0.28, { size: 12.5, bold: true, color: MUTED, align: 'center' }));
  [['verified', OK], ['candidate', WARN], ['rejected', ACCENT]].forEach(([t, c], i) =>
    chip(s, t, M, iy + i * (ih / 3) + 0.5, { fill: c, color: WHITE, h: 0.34, size: 12.5 }));
  framed(pres, s, 'fig_gate.png', ix, iy, iw, ih);
  caption(s, '红点 = 参与相关的结构像素（σ = 1 模糊后 |Laplacian| 前 10%）；红线 = 验证区多边形', M, iy + ih + 0.14, 7.2);
  const rx = 8.1, rw = 4.68;
  box(s, rx, 1.45, rw, 1.0, { line: P4 });
  para(s, [{ t: '通过条件（满足其一）', size: 12.5, bold: true, color: PRIMARY, after: 3 },
    { t: 'Pearson NCC ≥ 0.80', size: 12.5, code: true }, { t: '或 Spearman ≥ 0.85 且 Pearson ≥ 0.50', size: 12.5 }], rx + 0.16, 1.45, rw - 0.32, 1.0, { valign: 'middle' });
  let yy = 2.62;
  for (const [n, c, d] of [
    ['verified', OK, 'Fig2 DAPI · B→B：106 内点 · NCC 0.953 / rank 0.937 → 双闸通过'],
    ['candidate', WARN, 'Fig1 · G→G：1252 内点 · NCC 0.581 / rank 0.608 → 几何一致、像素相关中等，转人工复核'],
    ['rejected', ACCENT, 'Fig1 · R→R：64 内点 · NCC 0.135 → 双闸未过'],
  ]) yy = row(s, rx, yy, rw, { name: n, desc: d, color: c, nameSize: 13.5, descSize: 12.5, pad: 0.12 });
  T(s, '实测：真副本 NCC ≈ 0.94–0.99，巧合簇可低至 0.055——双闸之间留出「待复核」缓冲带，而不是强行二分。',
    rx, 5.52, rw, th('实测：真副本 NCC ≈ 0.94–0.99，巧合簇可低至 0.055——双闸之间留出「待复核」缓冲带，而不是强行二分。', 12.5, rw) + 0.02, { size: 12.5 });
  foot(s, '数值：演示集图内检测结果（fig_gate）；经验分布见 ALGORITHM.md §3.7');
}

// ============ 11 区域增长 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '10 · 区域增长', '从内点凸包长到真实的复制边界');
  framed(pres, s, 'fig_grow.png', M, 1.45, CW, 1.85);
  caption(s, '左右为重复区域两侧：蓝框 = 内点包围盒，黄色虚线 = 区域增长后的 poly_a / poly_b；亮点为内点抽样', M, 3.4, CW);
  let yy = 3.88;
  for (const [n, d] of [
    ['内点凸包只是下界', '关键点只落在纹理丰富处，平坦区 / 弱纹理区没有关键点，凸包系统性低估复制范围。'],
    ['按块外扩到真实边界', '在种子凸包外扩 60% 的窗口内按块（40–160 px，随图幅自适应）算相关：Pearson ≥ 0.75 或 Spearman ≥ 0.85 接受。'],
    ['捆绑簇分裂复验', '多行重复被捆进一个全局变换时（T18），按内点主轴对半分裂、各自重拟合复验。'],
  ]) yy = row(s, M, yy, 6.2, { name: n, desc: d, nameSize: 14.5, descSize: 12.5, pad: 0.14 });
  const rx = 7.1, rw = 5.68;
  [['1605', '内点'], ['0.860', 'NCC'], ['×1.71', 'A 侧增长倍数'], ['×2.06', 'B 侧增长倍数']].forEach(([a, b], i) => {
    const xx = rx + i * (rw / 4);
    T(s, a, xx, 3.86, rw / 4, 0.55, { size: 30, bold: true, color: PRIMARY });
    T(s, b, xx, 4.44, rw / 4, 0.24, { size: 12, color: MUTED });
  });
  const cy = 4.95, chs = ['内点凸包', '逐块外扩', 'poly_a / poly_b'];
  let xx = rx;
  chs.forEach((c, i) => { const wdt = chip(s, c, xx, cy, { fill: i === 2 ? TINT2 : TINT, line: i === 2 ? BLUE : 'none', color: PRIMARY, h: 0.38, size: 13 }); xx += wdt; if (i < 2) { arrow(s, xx + 0.06, cy + 0.19, xx + 0.36, cy + 0.19, P3, 1.25); xx += 0.44; } });
  T(s, '只保留与种子连通的连通域；被接受块完全包围的空洞计入（黑底也是复制内容）；结果面积单调不减。',
    rx, 5.6, rw, th('只保留与种子连通的连通域；被接受块完全包围的空洞计入（黑底也是复制内容）；结果面积单调不减。', 12.5, rw) + 0.02, { size: 12.5 });
  foot(s, '结果：Fig1_荧光网格_三组.png 的 1 号簇（R → R，direct），重叠比 21.5%');
}

// ============ 12 检索漏斗与库结构 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '11 · 检索', '四级检索漏斗 + 物理隔离的来源单元库');
  const lx = M, lw = 6.3, cx = lx + lw / 2;
  const fun = [
    ['① SHA-256 精确匹配', '命中即 exact：逐字节身份，同图多来源各一条', false],
    ['② 逐来源分片 ANN 投票', '余弦 ≥ 0.90；每个查询特征对每张图只投一票', false],
    ['③ 票数 ≥ 8 的 Top-K', '进入终验的候选对（演示：TopK = 8）', false],
    ['④ 终验（与图间同一函数）', '多簇 RANSAC + 像素双闸 + 区域增长 → MatchResult(kind = library)', true],
  ];
  fun.forEach(([a, b, hi], i) => {
    const wdt = lw - i * 0.45, bx = cx - wdt / 2, by = 1.45 + i * 0.92;
    box(s, bx, by, wdt, 0.72, hi ? { fill: TINT2, line: BLUE } : {});
    para(s, [{ t: a, size: 13.5, bold: true, color: PRIMARY, after: 1 }, { t: b, size: 12 }], bx + 0.16, by, wdt - 0.32, 0.72, { valign: 'middle' });
    if (i < 3) arrow(s, cx, by + 0.74, cx, by + 0.9, P3, 1.25);
  });
  T(s, '①–③ 只产生候选，④ 是唯一 verdict 来源；每层耗时与命中数写入 stats。设计中的全局哈希 / 语义嵌入层同样只产候选（嵌入缺省关闭）。',
    lx, 5.18, lw, th('①–③ 只产生候选，④ 是唯一 verdict 来源；每层耗时与命中数写入 stats。设计中的全局哈希 / 语义嵌入层同样只产候选（嵌入缺省关闭）。', 12.5, lw) + 0.02, { size: 12.5, color: MUTED });
  const rx = 7.2, rw = 5.58;
  box(s, rx, 1.45, rw, 2.22, { line: LINE });
  const tree = [['<library_root>/', ''], ['  library.json', '清单缓存，损坏可扫描重建'], ['  global/hashes.sqlite', '跨来源精确去重表'],
    ['  sources/<source_id>/', '一次导入 = 一个来源单元'], ['    source.json', '元数据 + 图片清单 + 追溯链'],
    ['    vectors/shard_0000/', '200 万向量 / 片，自动开新片'], ['    global.f16 / embed.f16', '全局特征 / 可选嵌入'],
    ['    media/', '像素副本：原文件移走仍可终验']];
  tree.forEach(([a, b], i) => { T(s, a, rx + 0.18, 1.57 + i * 0.25, 2.5, 0.24, { size: 12, code: true, bold: i === 3, color: i === 3 ? PRIMARY : TEXT }); T(s, b, rx + 2.78, 1.57 + i * 0.25, 2.65, 0.24, { size: 12, color: MUTED }); });
  let yy = 3.85;
  for (const t of ['删除来源 = 删目录 + 删该 source_id 的哈希行，其他来源零接触', '来源内 SHA 幂等、可追加导入；跨来源同图允许并存（各有价值的命中）']) {
    sq(s, rx + 0.02, yy + 0.08, P3); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12.5, rw - 0.24) + 0.02, { size: 12.5 }); yy += th(t, 12.5, rw - 0.24) + 0.12;
  }
  table(s, [['来源单元', '图', '局部特征'], ['投稿稿件（PDF）', '4', '21,433'], ['已发表图集', '6', '32,620'],
    ['补充材料（PPTX，含 1 张低信息）', '4', '7,463'], ['大数据集（32MP）', '1', '9,000']],
    rx, 5.02, rw, [3.5, 0.8, 1.28], { rowH: 0.28, boldFirst: true, align: 'right' });
  foot(s, '依据：ALGORITHM.md §11、ARCHITECTURE.md §3；演示库共 4 个来源 / 15 张图 / 70,516 个局部特征');
}

// ============ 13 图间验证区重构 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '12 · 图间验证区', '局部贴图为什么曾整批漏检，又如何修好');
  const lx = M, lw = 7.65;
  framed(pres, s, 'fig_cross_region.png', lx, 1.45, lw, 2.2);
  caption(s, '把 Fig. 3A 的一块面板贴进新图：整幅足迹 NCC 仅 0.09，内点凸包 1.00，外扩 16 px 后回落到 0.81', lx, 3.8, lw);
  let yy = 4.3;
  for (const [n, d, c] of [
    ['问题（T24）', '验证区取「源图四角映射」的整幅足迹，局部重复时 92–98% 是不重复内容，NCC 被稀释到闸下；结构像素按目标图选取，谁当目标决定分数。', ACCENT],
    ['对策', '验证区 = 内点凸包 + 逐级外扩 4–32 px，取第一个够证据的最小区域；双向取优；频带匹配（σ ≤ 2.5）+ ±1 px 错位搜索，级联只在未过闸时加码。', OK],
    ['同批：投影退化闸（T23）', '极线穿过内点集或局部缩放比 > 3 的共识直接清除：512 个假簇闸掉 505 个，验证段 22.3 s → 1.3 s，真结果逐位不变。', BLUE],
  ]) yy = row(s, lx, yy, lw, { name: n, desc: d, color: c, nameSize: 13.5, descSize: 12.5, pad: 0.1 });
  const rx = 8.5, rw = 4.28;
  s.addChart(pres.charts.BAR, [
    { name: '改造前', labels: ['镜像', '旋转', 'JPEG', '真实同源', '小图对', '合计'], values: [0, 0, 0, 33.3, 0, 20] },
    { name: '改造后', labels: ['镜像', '旋转', 'JPEG', '真实同源', '小图对', '合计'], values: [100, 100, 100, 100, 100, 80] }],
    chartBase({ x: rx - 0.1, y: 1.4, w: rw + 0.2, h: 3.35, barDir: 'col', chartColors: [P4, PRIMARY], barGapWidthPct: 40,
      showLegend: true, legendPos: 't', showValue: true, dataLabelPosition: 'outEnd', dataLabelFormatCode: '0"%"', dataLabelFontSize: 12,
      valAxisMaxVal: 125, valAxisMajorUnit: 25, valAxisLabelFormatCode: '0"%"', catAxisLabelFontSize: 12,
      showTitle: true, title: '检出率 · 93 例带真值评测集', titleFontSize: 13 }));
  hv(s, '13 / 65 → 52 / 65', rx, 4.86, rw, 0.46, { size: 24, bold: true, color: PRIMARY });
  T(s, '正样本检出（改造前 → 改造后）', rx, 5.34, rw, 0.24, { size: 12, color: MUTED });
  hv(s, '0 / 28 → 0 / 28', rx, 5.66, rw, 0.46, { size: 24, bold: true, color: ACCENT });
  T(s, '负样本误报，没有增加', rx, 6.14, rw, 0.24, { size: 12, color: MUTED });
  T(s, '余下 13 例漏检均为真匹配内点 < 16', rx, 6.44, rw, 0.24, { size: 12, color: MUTED });
  foot(s, '数据：ALGORITHM.md §3.7c / T24、T37 评测记录；左图为该演示对验证区 NCC 的逐级复算');
}

// ============ 14 取证标记 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '13 · 取证标记', '不重复，也可疑：像素与元数据层面的线索');
  framed(pres, s, 'ui_forensic_cropped.png', M, 1.42, 6.2, 5.4);
  const rx = 7.0, rw = 5.78;
  ['原图', 'ELA 重压缩差值', '噪声残差不一致'].forEach((t, i) => hv(s, t, rx + 0.06 + i * (5.66 / 3), 1.44, 5.66 / 3, 0.26, { size: 12, bold: true, color: MUTED, align: 'center' }));
  framed(pres, s, 'fig_forensic.png', rx, 1.75, rw, 0.95);
  let yy = 2.9;
  for (const [n, d, c] of [
    ['AI 生成 / 修改嫌疑', '频域周期峰、生成器元数据标签、C2PA 清单', BLUE],
    ['PS / 编辑拼接痕迹', 'ELA 误差分析、噪声残差一致性、JPEG 重压缩曲线、编辑软件元数据', ACCENT],
    ['元数据异常', 'EXIF 为空、生成器 / 编辑软件标签', WARN]]) yy = row(s, rx, yy, rw, { name: n, desc: d, color: c, nameSize: 14, descSize: 12.5, pad: 0.14 });
  box(s, rx, 5.0, rw, 0.98, { fill: TINT, line: 'none' });
  para(s, [{ t: '标记是「线索」，不是「结论」', size: 14, bold: true, color: PRIMARY, after: 3 },
    { t: '每条标记带分类、置信度与证据图，需人工复核；AI 检测为启发式，深度模型接口已预留。', size: 12.5 }], rx + 0.16, 5.0, rw - 0.32, 0.98, { valign: 'middle' });
  T(s, '演示说明：Fig11 的 DALL·E / Photoshop 元数据为人工合成样例。', rx, 6.12, rw, 0.24, { size: 12, color: MUTED });
  foot(s, '截图：演示集 19 张图的取证标记结果；证据图（ELA / 噪声残差）由引擎生成');
}

// ============ 15 统一结果与叠加查看器 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '14 · 结果', '一个 MatchResult，贯穿图内 / 图间 / 库命中');
  framed(pres, s, 'ui_detail_cross.png', M, 1.45, 6.5, 4.2);
  caption(s, '叠加查看器：A（PDF 第 2 页内嵌图）与 B（镜像副本）——mirror_h · 1127 内点 · NCC 1.00；双侧区域多边形 + 同色连线，可拖拽缩放', M, 5.8, 6.5);
  const rx = 7.35, rw = 5.43;
  box(s, rx, 1.45, rw, 3.3, { line: P4 });
  const code = ['MatchResult', '  kind         intra | cross | library', '  verdict      level: verified | candidate',
    '               | rejected  + exact', '               reason "NCC 0.74 < 0.80"',
    '  geometry     transform_type  matrix', '               inliers  spread_ok',
    '  similarity   ncc  rank_ncc  votes', '  regions      poly_a  poly_b',
    '               overlap_frac_a / _b', '  evidence     matches_sample (<=300)', '               view_paths'];
  code.forEach((t, i) => T(s, t, rx + 0.2, 1.59 + i * 0.235, rw - 0.3, 0.24, { size: 12.5, code: true, bold: i === 0, color: i === 0 ? PRIMARY : TEXT }));
  let yy = 4.95;
  for (const t of ['原始分数一律保留，不做离散化；reason 写明过了哪道闸、卡在哪道',
    'rejected 只保留进入终验的候选，RANSAC 淘汰的巧合簇不外露',
    'results.json 自足：含 config_snapshot，可独立重绘']) {
    sq(s, rx + 0.02, yy + 0.07, BLUE); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12, rw - 0.24) + 0.02, { size: 12 }); yy += th(t, 12, rw - 0.24) + 0.12;
  }
  foot(s, '结构：ARCHITECTURE.md §2.1；截图为真实界面');
}

// ============ 16 变换鲁棒性 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '15 · 鲁棒性', '五种常见「洗图」变换，全部 verified');
  const items = [
    ['robust_1.png', '水平镜像', 'mirror_h · 1127 内点 · NCC 1.000 · 重叠 64.9%', 'Fig2_DAPI_双视野 → Fig6_DAPI_双视野_镜像'],
    ['robust_2.png', '旋转 90°', 'homography · 8624 内点 · NCC 0.980 · 重叠 83.7%', 'Fig1_荧光网格_三组 → Fig9_荧光网格_旋转90'],
    ['robust_3.png', '0.7× 缩放 + JPEG', 'homography · 2276 内点 · NCC 0.998 · 重叠 84.1%', 'Fig3_文献对比图 → Fig7_文献对比图_缩放70'],
    ['robust_4.png', '通道换色（R↔B + 增益）', 'homography · 6803 内点 · NCC 0.983 · 重叠 79.5%', 'Fig1_荧光网格_三组 → Fig10_荧光网格_换色'],
    ['robust_5.png', '局部裁剪贴图', 'homography · 828 内点 · NCC 0.999 · 仅占目标图 13.8%', 'Fig3_文献对比图 → Fig8_局部复用_裁剪拼图'],
  ];
  items.forEach(([f, n, m, p], i) => {
    const yy = 1.42 + i * 1.06;
    if (i) hline(s, M, yy - 0.04, CW);
    framed(pres, s, f, M + 0.05, yy + 0.04, 4.9, 0.92, { align: 'left', light: true, pad: 0.04 });
    para(s, [{ t: n, size: 15, bold: true, color: PRIMARY, after: 2 }, { t: m, size: 13, after: 1 }, { t: p, size: 12, color: MUTED }],
      5.85, yy + 0.04, 6.93, 0.92, { valign: 'middle' });
  });
  foot(s, '结果：CopyCatch 对演示副本对的图间终验输出（RTX 4080 SUPER，GPU 精确 KNN）');
}

// ============ 17 特征库溯源 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '16 · 以图查重', '一张裁剪图，回溯到库里的原图与出处');
  const lx = M, lw = 7.7;
  framed(pres, s, 'fig_lib_trace.png', lx, 1.45, lw, 3.3);
  caption(s, '查询：脑切片裁剪（2445×2149）；库内命中：32MP 多通道拼图（5763×5600），命中区域占库图 16.5%', lx, 4.86, lw);
  const tr = '裁剪查询 → 来源单元「大数据集（32MP）」→ FigS1_多通道脑切片拼图.png → 重复区域多边形';
  T(s, tr, lx, 5.32, lw, th(tr, 13, lw, true) + 0.02, { size: 13, bold: true, color: PRIMARY });
  [['11,060', '内点'], ['0.9986', 'NCC'], ['5,111', '投票'], ['12 / 8', '命中 / verified']].forEach(([a, b], i) => {
    const xx = lx + i * 1.925;
    T(s, a, xx, 5.86, 1.9, 0.44, { size: 24, bold: true, color: PRIMARY });
    T(s, b, xx, 6.32, 1.9, 0.24, { size: 12, color: MUTED });
  });
  const rx = 8.5, rw = 4.28;
  framed(pres, s, 'ui_library_query_mirror.png', rx, 1.45, rw, 2.8);
  caption(s, '镜像查询：SHA-256 精确重复单列；镜像同源命中经终验后列出', rx, 4.34, rw);
  let yy = 4.98;
  for (const t of ['整图或局部裁剪均可作查询；查询侧按三通道 × {direct, mirror_h} 重提取',
    '自命中（查询图自身已入库）标 self，不计入「检出他人」', '终验读来源目录 media/ 像素副本，原文件移走仍可验证']) {
    sq(s, rx + 0.02, yy + 0.07, P3); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12, rw - 0.24) + 0.02, { size: 12 }); yy += th(t, 12, rw - 0.24) + 0.12;
  }
  foot(s, '结果：演示库（4 个来源 / 15 张图 / 70,516 特征）上的检索；ANN 2.2 s，总计 12.4 s');
}

// ============ 18 性能工程 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '17 · 性能', '从「1 小时跑不完」到 3 分钟出全量结果');
  const stats = [['860×', '排除掩码向量化', '32MP 图：688 s → 0.8 s，新旧实现逐位一致'],
    ['2.05–2.9×', '确定性进程池', '图片1 199→97 s；图片10 47→16 s'],
    ['90 → 37 s', '单张 32MP（图内 + 取证）', '19 簇基线保持，两跑 md5 一致'],
    ['0.1–0.2 s', '常驻引擎响应', '旧 onefile 每次 spawn 约 2 s']];
  stats.forEach(([a, n, d], i) => {
    const yy = 1.45 + i * 1.32;
    if (i) hline(s, M, yy - 0.06, 5.5);
    T(s, a, M, yy, 2.45, 1.1, { size: i === 0 ? 32 : 28, bold: true, color: PRIMARY, valign: 'middle' });
    para(s, [{ t: n, size: 14, bold: true, color: TEXT, after: 2 }, { t: d, size: 12, color: MUTED }], M + 2.55, yy, 2.95, 1.1, { valign: 'middle' });
  });
  const rx = 6.4, rw = 6.38;
  s.addChart(pres.charts.BAR, [{ name: '图间比对耗时', labels: ['T31 磁盘特征缓存', 'T30 单图延迟二轮', 'T29 GPU 全程', '改造前（1 h 未完成）'], values: [3.32, 4.1, 9.65, 60] }],
    chartBase({ x: rx, y: 1.4, w: rw, h: 3.5, barDir: 'bar', varyColors: true, chartColors: [PRIMARY, P3, P4, ACCENT],
      showValue: true, dataLabelPosition: 'outEnd', dataLabelFormatCode: '0.0" 分"', dataLabelFontSize: 12,
      valAxisMinVal: 0, valAxisMaxVal: 70, valAxisMajorUnit: 20, catAxisLabelFontSize: 12, layout: { x: 0.3, y: 0.16, w: 0.66, h: 0.74 },
      showTitle: true, title: '18 图批量（含 2×30MP）图间比对耗时', titleFontSize: 13 }));
  let yy = 5.1;
  for (const t of ['两级缓存实测：32MP 18 作业 KNN 2.400 s → 0.038 s（GPU 热缓存）；CPU 路径 1MP 首跑 11.55 s → 二跑 2.27 s',
    '32MP 调参重跑 25.8 s → 14.5 s；热跑结果与冷跑 md5 逐位一致']) {
    sq(s, rx + 0.02, yy + 0.08, BLUE); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12.5, rw - 0.24) + 0.02, { size: 12.5 }); yy += th(t, 12.5, rw - 0.24) + 0.14;
  }
  foot(s, '数据：ALGORITHM.md §7、ARCHITECTURE.md §10、app/README.md（RTX 4080 SUPER + 28 核，本机实测）');
}

// ============ 19 确定性并行与两级缓存 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '18 · 并行与缓存', '并行不变质：每一步都保持逐位确定性');
  const lx = M, lw = 7.45;
  [['线程池', '抽图 / 掩膜 / 取证 / 图内 SIFT 9 连发：无 RNG 的计算才进线程池，结果与串行逐位一致。'],
   ['进程池', 'KNN + RANSAC 作业：每个作业开头 cv2.setRNGSeed 固定种子，保序聚合；RANSAC 的 RNG 是线程局部的，线程池不可行。'],
   ['GPU 仅主进程', 'torch cdist + topk 分块 KNN；子进程各建 CUDA 上下文曾把 WDDM 驱动拖崩——池子一律 CPU，异常粘性回退。']].forEach(([n, d], i) => {
    const yy = 1.45 + i * 1.2;
    box(s, lx, yy, lw, 1.05, { fill: TINT, line: 'none', radius: 0.1 });
    hv(s, n, lx + 0.2, yy, 1.95, 1.05, { size: 14, bold: true, color: PRIMARY });
    hv(s, d, lx + 2.25, yy, lw - 2.45, 1.05, { size: 12.5 });
  });
  framed(pres, s, 'ui_progress_cropped.png', lx, 5.05, lw, 0.78, { light: true });
  caption(s, 'JSON-lines 进度协议：引擎逐阶段上报进度，界面实时显示、可随时中止；[perf] 配置节外置 workers / threads / device', lx, 5.9, lw);
  const rx = 8.25, rw = 4.53, cx = rx + rw / 2;
  [['内存 LRU', 'PixelCache 2 GB：像素解码；FeatCache 4 GB：通道特征（惰性检测）'],
   ['磁盘 · 内容寻址 npz（8 GB）', '键 = 媒体字节 SHA-256 × kind × 参数摘要（含 cv2 / numpy 版本）']].forEach(([n, d], i) => {
    const yy = 1.45 + i * 1.3;
    box(s, rx, yy, rw, 1.0);
    para(s, [{ t: n, size: 14, bold: true, color: PRIMARY, after: 2 }, { t: d, size: 12.5 }], rx + 0.16, yy, rw - 0.32, 1.0, { valign: 'middle' });
    if (i === 0) arrow(s, cx, yy + 1.02, cx, yy + 1.28, P3, 1.25);
  });
  box(s, rx, 3.98, rw, 1.2, { line: ACCENT, lw: 1.25 });
  para(s, [{ t: '红线', size: 12.5, bold: true, color: ACCENT, after: 2 },
    { t: '只缓存「同输入必同输出」的确定性产物；阈值判定 / RANSAC / NCC 验证永不缓存。', size: 12.5 }], rx + 0.16, 3.98, rw - 0.32, 1.2, { valign: 'middle' });
  let yy = 5.38;
  for (const t of ['同路径重复运行：GPU 两跑、CPU 两跑，matches 逐位一致（md5 相同）', '32MP 调参重跑 25.8 s → 14.5 s；缓存只补「每图每通道首次检测」']) {
    sq(s, rx + 0.02, yy + 0.07, BLUE); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12, rw - 0.24) + 0.02, { size: 12 }); yy += th(t, 12, rw - 0.24) + 0.12;
  }
  foot(s, '依据：ARCHITECTURE.md §10（T29–T36）；复跑对照：本机同输入 GPU × 2、CPU × 2');
}

// ============ 20 桌面壳与工程化 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '19 · 桌面壳', '两种桌面壳，同一份渲染层');
  framed(pres, s, 'ui_daylight_intra.png', M, 1.45, 6.95, 4.5);
  caption(s, '晴空（浅色）主题 · 单批分析 · 图片内重复页签：每张图列出图内重复簇数，点开进入叠加视图', M, 6.08, 6.95);
  const rx = 7.75, rw = 5.03;
  s.addChart(pres.charts.BAR, [
    { name: 'Electron', labels: ['.app 包体', '.dmg 安装包', '常驻内存'], values: [509, 200, 410] },
    { name: 'Tauri 2', labels: ['.app 包体', '.dmg 安装包', '常驻内存'], values: [222, 90, 97] }],
    chartBase({ x: rx, y: 1.4, w: rw, h: 2.6, barDir: 'col', chartColors: [P4, PRIMARY], barGapWidthPct: 40, showValue: true,
      dataLabelPosition: 'outEnd', dataLabelFontSize: 12, valAxisMaxVal: 600, valAxisLabelFormatCode: '0" MB"', catAxisLabelFontSize: 12,
      showLegend: true, legendPos: 't', showTitle: true, title: 'Tauri 2 vs Electron（M2）· 单位 MB', titleFontSize: 13 }));
  let yy = 4.15;
  for (const t of ['Electron：无边框窗口 + 液态玻璃 v2 + 透明磨砂窗口（desktopCapturer 取底 + WDA_EXCLUDEFROMCAPTURE 自排除）',
    '零闪烁策略：只在窗口失焦时截屏，清晰度 / 磨砂度可调可记忆',
    'Tauri 2：tauri-bridge 造同形 window.api，渲染层零改动；原生 NSVisualEffectView 磨砂',
    '如实说明：Tauri 页面就绪无优势（291–413 ms vs 334–355 ms）', '打包瘦身：onedir 约 283 → 237 MiB（−17%）']) {
    sq(s, rx + 0.02, yy + 0.08, BLUE); T(s, t, rx + 0.24, yy, rw - 0.24, th(t, 12, rw - 0.24) + 0.02, { size: 12 }); yy += th(t, 12, rw - 0.24) + 0.12;
  }
  foot(s, '数据：ARCHITECTURE.md §6.2 / §6.3 / §10（M2 实测）；截图为真实界面');
}

// ============ 21 验证与质量保证 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '20 · 质量保证', '合成用例、真实基线与回归验收全绿');
  const lx = M, lw = 6.25;
  s.addChart(pres.charts.BAR, [{ name: 'verified 簇', labels: ['图片1（32MP）', '图片2', '图片3', '图片10', 'Chen 对比图'], values: [19, 13, 1, 9, 2] }],
    chartBase({ x: lx, y: 1.4, w: lw, h: 2.95, barDir: 'col', varyColors: true, chartColors: [PRIMARY, P2, P3, P2, P3], showValue: true,
      dataLabelPosition: 'outEnd', valAxisMinVal: 0, valAxisMaxVal: 22, valAxisMajorUnit: 5, catAxisLabelFontSize: 12,
      showTitle: true, title: '真实图基线 · 图内 verified 簇数', titleFontSize: 13 }));
  caption(s, '阈值全部外置（TOML）：ncc_thr / min_inliers / top_k 界面可调，config_snapshot 随结果落盘', lx, 4.42, lw, { size: 12.5, color: TEXT });
  framed(pres, s, 'ui_settings_cropped.png', lx, 5.1, lw, 1.68, { light: true });
  const rx = 7.1, rw = 5.68;
  [['12 / 12', 'selftest：6 个合成用例 × panels / whole 两模式（平移、缩放、镜像、换色、低对比、非线性调色）'],
   ['11 / 11', 'masktest：合成柱状 / 折线 / 表格 / UI / 自然 / 荧光六例'],
   ['PASS', 'hardtest：15% 重叠全过；含缩放后有效 ≈10.8% 的压力项（123 内点 · NCC 0.9995）'],
   ['59 / 59', 'P0 38/38、P1 48/48、P1 收尾 59/59：改动前后 canonical digest 逐位一致']].forEach(([a, d], i) => {
    const yy = 1.45 + i * 1.33;
    if (i) hline(s, rx, yy - 0.06, rw);
    T(s, a, rx, yy, 2.45, 1.15, { size: 28, bold: true, color: PRIMARY, valign: 'middle' });
    hv(s, d, rx + 2.6, yy, rw - 2.6, 1.15, { size: 12.5 });
  });
  foot(s, '数据：ALGORITHM.md §6，ARCHITECTURE.md §10（T34–T36 验收记录）');
}

// ============ 22 局限与展望 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '21 · 局限与展望', '现在做不到什么，下一步做什么');
  const lx = M, lw = 6.0;
  T(s, '已知局限', lx, 1.45, lw, 0.24, { size: 12.5, bold: true, color: MUTED });
  let yy = 1.75;
  for (const [n, d] of [
    ['真匹配太少', '内点 < 16 的小块直接漏检；评测余下 13 例均属此类'],
    ['强非线性调色 / 严重 JPEG 损伤', '结构像素相关掉到 0.8 以下，只能给 candidate'],
    ['无纹理平坦区', '结构像素 < 300（小图 120）直接拒判'],
    ['< 10% 重叠未测试', '已验证下限 15%；缩放后有效 ≈10.8% 的压力项通过'],
    ['AI 检测为启发式', '只给「嫌疑」与置信度；旧 Office 中重编码的内嵌图可能漏抽']]) yy = row(s, lx, yy, lw, { name: n, desc: d, color: ACCENT, nameSize: 14.5, descSize: 12.5, pad: 0.1 });
  const rx = 6.95, rw = 5.83;
  T(s, '升级路径', rx, 1.45, rw, 0.24, { size: 12.5, bold: true, color: MUTED });
  s.addShape(pres.shapes.LINE, { x: rx + 0.2, y: 2.0, w: 0, h: 3.15, line: { color: P4, width: 1.5 } });
  [['SuperPoint + LightGlue', '学习型匹配器；引擎已可插拔（返回 dict 即约定）'],
   ['IVF-PQ 分片索引', '单来源分片超 50 万向量后原地重建，接口不变'],
   ['深度取证模型', 'models/ 放权重并接入 run_ai_model() 即可启用'],
   ['语义嵌入推理', 'DINO / CLIP 接口已留：只产候选，永不出结论']].forEach(([n, d], i) => {
    const y2 = 1.8 + i * 1.05;
    s.addShape(pres.shapes.OVAL, { x: rx, y: y2, w: 0.4, h: 0.4, fill: { color: i === 0 ? ACCENT : PRIMARY }, line: { color: WHITE, width: 1.5 } });
    hv(s, String(i + 1), rx, y2, 0.4, 0.4, { size: 13, bold: true, color: WHITE, align: 'center' });
    para(s, [{ t: n, size: 14.5, bold: true, color: PRIMARY, after: 2 }, { t: d, size: 12.5 }], rx + 0.6, y2 - 0.04, rw - 0.6, 0.9);
  });
  box(s, rx, 5.95, rw, 0.8, { fill: TINT, line: 'none' });
  para(s, [{ t: '本期非目标', size: 12.5, bold: true, color: PRIMARY, after: 2 },
    { t: '网络爬取入库 · OCR 内容比对 · 跨机分布式检索 · 嵌入模型训练（只留推理接口）', size: 12.5 }], rx + 0.16, 5.95, rw - 0.32, 0.8, { valign: 'middle' });
  foot(s, '依据：ALGORITHM.md §8、ARCHITECTURE.md §1（非目标）');
}

// ============ 总结 ============
{
  const s = pres.addSlide(); dark(s);
  T(s, '总结', 0.75, 0.72, 5, 0.3, { size: 13, bold: true, color: BLUE });
  T(s, '四句话记住 CopyCatch', 0.75, 1.0, 6.2, 0.6, { size: 30, bold: true, color: ON_DARK });
  [['01', '认得准', '队形、像素两道关都过才算；长得像但不是抄的，0 组被冤枉'],
   ['02', '藏不住', '镜像、旋转、缩放、换色、只抄一块，都认得出'],
   ['03', '说得清', '每条结论都画出来：抄了哪一块，来自哪个文件哪一页'],
   ['04', '跑得动', '32MP 大图约 40 秒，18 张图的批量比对约 3 分钟']].forEach(([n, a, b], i) => {
    const yy = 1.95 + i * 1.12;
    T(s, n, 0.75, yy, 0.7, 0.36, { size: 20, bold: true, color: BLUE });
    T(s, a, 1.5, yy, 5.3, 0.32, { size: 17, bold: true, color: ON_DARK });
    T(s, b, 1.5, yy + 0.36, 5.3, th(b, 13, 5.3) + 0.02, { size: 13, color: ON_DARK_MUTED });
  });
  framed(pres, s, 'ui_library_query_scaled_tall.png', 7.0, 1.15, 5.8, 5.3, { frame: '1A2130', line: '2E3A52' });
  T(s, 'CopyCatch · 学术图源核查 · 2026 年 12 月', 0.75, 6.6, 6, 0.26, { size: 13, color: ON_DARK_MUTED });
  foot(s, '', true);
}

// ============ 附录 · 系统架构图（技术版） ============
{
  const s = pres.addSlide(); light(s);
  head(s, '附录 · 系统架构图（技术版）', '一份领域内核，两种编排外壳');
  const x0 = M, wL = 8.55, pad = 0.14, cx = x0 + wL / 2;
  // 接入层
  box(s, x0, 1.40, wL, 0.80, { fill: TINT, line: 'none', radius: 0.1 });
  T(s, '接入层', x0 + pad, 1.46, 2, 0.24, { size: 12, bold: true, color: MUTED });
  const bw = (wL - 2 * pad - 2 * 0.12) / 3;
  ['Electron 桌面端 · Windows', 'Tauri 2 桌面壳 · macOS', 'CLI / 常驻引擎 · JSON-lines'].forEach((t, i) => {
    const bx = x0 + pad + i * (bw + 0.12);
    box(s, bx, 1.75, bw, 0.36); hv(s, t, bx, 1.75, bw, 0.36, { size: 12, bold: true, color: PRIMARY, align: 'center' });
  });
  arrow(s, cx, 2.22, cx, 2.40);
  // 编排层
  box(s, x0, 2.42, wL, 1.04, { fill: TINT, line: 'none', radius: 0.1 });
  T(s, '编排层 · 两种外壳', x0 + pad, 2.48, 3, 0.24, { size: 12, bold: true, color: MUTED });
  const ow = (wL - 2 * pad - 0.14) / 2;
  [['模式一 · 单批分析（无状态）', '图内重复 + 图间同源 + 取证标记 → 会话报告'],
   ['模式二 · 特征库（有状态）', '来源单元建库 + 以图查重 → 双侧追溯链']].forEach(([a, b], i) => {
    const bx = x0 + pad + i * (ow + 0.14);
    box(s, bx, 2.74, ow, 0.62);
    para(s, [{ t: a, size: 13.5, bold: true, color: PRIMARY, after: 1 }, { t: b, size: 12 }], bx + 0.14, 2.74, ow - 0.28, 0.62, { valign: 'middle' });
  });
  arrow(s, cx, 3.48, cx, 3.66);
  // 领域内核
  box(s, x0, 3.68, wL, 1.66, { fill: TINT2, line: 'none', radius: 0.1 });
  T(s, '领域内核 core · 两模式 100% 共享，无模式概念', x0 + pad, 3.74, 5, 0.24, { size: 12, bold: true, color: PRIMARY });
  const stages = [
    ['① ingest', '解析抽图', '图片与文档内嵌图，记录出处'],
    ['② preprocess', '自然图像掩膜', '排除底色/文字/线条，判低信息'],
    ['③ features', '分层特征', 'SHA-256 · dHash · SIFT 3×3'],
    ['④ match', '候选 + 终验', 'KNN · RANSAC 多簇 · 像素双闸'],
    ['⑤ render', '叠加渲染', '源区蓝 / 重复区红，出报告'],
  ];
  const sw = (wL - 2 * pad - 4 * 0.24) / 5, sy = 4.02, sh = 1.24;
  stages.forEach(([en, cn, d], i) => {
    const bx = x0 + pad + i * (sw + 0.24);
    box(s, bx, sy, sw, sh, i === 3 ? { fill: WHITE, line: BLUE } : {});
    para(s, [{ t: en, size: 12, bold: true, color: BLUE, after: 1 }, { t: cn, size: 13, bold: true, color: PRIMARY, after: 3 }, { t: d, size: 12 }],
      bx + 0.08, sy + 0.09, sw - 0.16, sh - 0.14);
    if (i < 4) arrow(s, bx + sw + 0.03, sy + sh / 2, bx + sw + 0.21, sy + sh / 2, P3, 1.25);
  });
  arrow(s, cx, 5.36, cx, 5.46);
  // 存储层
  box(s, x0, 5.46, wL, 0.56, { fill: TINT, line: 'none', radius: 0.1 });
  hv(s, '存储层 index', x0 + pad, 5.46, 1.25, 0.56, { size: 12, bold: true, color: MUTED });
  hv(s, 'EphemeralIndex（模式一临时）≈ PersistentLibrary（模式二）：sources/<id>/ 来源单元物理隔离 · vectors 分片 · hashes.sqlite',
    x0 + 1.5, 5.46, 6.85, 0.56, { size: 12 });
  // 三条铁律（全宽）
  box(s, x0, 6.10, CW, 0.74, { fill: WHITE, line: P4, radius: 0.1 });
  const lw = (CW - 0.4) / 3;
  [['① 候选与终验分层', '哈希 / 全局 / 嵌入只产候选；verified 只出自局部特征 + 几何 + 像素双闸'],
   ['② 掩膜先于一切局部特征', 'natural_mask 是局部特征的强制前置；被忽略区域的关键点不进特征、不进索引'],
   ['③ 结果结构唯一', '图内 / 图间 / 库命中全部输出同一个 MatchResult，三态判定 + exact']].forEach(([a, b], i) => {
    const bx = x0 + 0.1 + i * (lw + 0.2);
    para(s, [{ t: a, size: 12.5, bold: true, color: ACCENT, after: 1 }, { t: b, size: 12 }], bx, 6.15, lw, 0.66);
  });
  // 右栏：能力 / 工程特性 / 产出
  const rx = 9.35, rw = 3.43;
  T(s, '能力', rx, 1.40, rw, 0.24, { size: 12, bold: true, color: MUTED });
  ['图内重复 · 单图内复用视野与拼贴', '图间同源 · 跨文件比对含镜像/旋转', '特征库溯源 · 以图查重回溯出处',
   '精确重复 · SHA-256 逐字节身份', '取证标记 · ELA/噪声/元数据线索', '叠加查看器 · 区域与连线可缩放'].forEach((t, i) => {
    const yy = 1.70 + i * 0.35; sq(s, rx + 0.02, yy + 0.09, BLUE); T(s, t, rx + 0.24, yy, rw - 0.24, 0.28, { size: 12.5 });
  });
  T(s, '工程特性', rx, 3.90, rw, 0.24, { size: 12, bold: true, color: MUTED });
  [['确定性并行', '两级缓存'], ['GPU / CPU 双路', '内存自适应'], ['常驻引擎', '同路径可复现']].forEach((cs, i) => {
    let xx = rx; cs.forEach((c) => { xx += chip(s, c, xx, 4.18 + i * 0.36) + 0.1; });
  });
  T(s, '统一产出', rx, 5.34, rw, 0.24, { size: 12, bold: true, color: MUTED });
  T(s, 'MatchResult · 叠加查看器 · results.json', rx, 5.62, rw, 0.26, { size: 12 });
  foot(s, '依据：ARCHITECTURE.md §0–§4（v2 设计）及 as-built 实现');
}

// ============ 24 附录 · 复刻陷阱清单 ============
{
  const s = pres.addSlide(); light(s);
  head(s, '附录 · 复刻陷阱清单', '每条都有真实失败案例背书（节选）');
  table(s, [['#', '现象', '根因', '对策'],
    ['T2', '镜像重复只找到几十个巧合内点，NCC ≈ 0.05', '映射回原坐标再 RANSAC，真实变换是反射；MAGSAC 拒绝反射', '在翻转坐标系内 RANSAC，验证后把 F 折叠进 M'],
    ['T3', '翻转图上的关键点对不上', '关键点不具镜像对称性', '翻转图上重新原生检测 SIFT'],
    ['T13', '镜像变体全是「恒等、NCC = 1」的假簇', '点与镜像孪生点距离 ≈ 0、描述子相同', '近距候选在 Lowe 比值之前剔除 + 平凡自映射检查'],
    ['T17', '绿信号通道整通道没参与匹配', '整图通道按方差只取前 2', '通道取前 3；非线性色差由 Spearman 闸兜底'],
    ['T19', 'exe 路径下真簇时隐时现', '抽图丢 alpha 致掩膜漂移；线程池下 RNG 不定', '全程保 alpha；匹配串行 + 固定种子'],
    ['T23', '99% 的图间簇是「内点几百、NCC ≈ 0」', '噪声点上的单应塌缩成扇形', '投影退化闸：极线穿内点集或缩放比 > 3 即清除'],
    ['T24', '「贴一块」12 例全部漏检', '验证区取整幅足迹，NCC 被稀释', '内点凸包 + 逐级外扩，取最小够证据区域，双向取优'],
    ['T25', '小图对时好时坏', '特征缓存键缺升采样倍率', '键加入倍率；逐通道检测加锁']],
    M, 1.45, 8.7, [0.5, 2.55, 2.8, 2.85], { rowH: 0.56, size: 12 });
  const rx = 9.5, rw = 3.28;
  framed(pres, s, 'fig_degenerate.png', rx, 1.45, rw, 1.4);
  caption(s, 'T23 投影退化（示意）：源图一大片点被压进目标图一小块，目标点够密时成百上千点落进容差成为「内点」。', rx, 2.9, rw);
  para(s, [{ t: '判据', size: 12.5, bold: true, color: PRIMARY, after: 2 },
    { t: '极线（分母 w = 0）穿过内点集，或内点集上局部缩放 sqrt|det J| 的 max / min > 3。真实副本 ≈ 1.00，退化簇常 > 10。', size: 12.5 }],
    rx, 3.95, rw, 1.2);
  T(s, '完整清单见 ALGORITHM.md §5（T1–T25）。', rx, 5.5, rw, 0.5, { size: 12, color: MUTED });
  foot(s, '依据：ALGORITHM.md §5 复刻陷阱清单');
}

L.total = pres.slides.length;
pres.writeFile({ fileName: OUT }).then(() => console.log('slides:', pres.slides.length, '->', OUT));
