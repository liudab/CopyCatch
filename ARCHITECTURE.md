# CopyCatch 软件架构与功能设计（v2）

> 本文定义双模式（单批分析 / 库检索）的模块划分、数据模型、索引方案、匹配流程与
> UI 信息架构。算法细节（掩膜/特征/验证闸/区域增长/陷阱清单）以 `ALGORITHM.md`
> 为准，本文不重复，只引用。配套读者：后续实现本设计的 agent / 开发者。
> 本文档只做设计，不含实现代码。

---

## 0. 设计总览

**核心思路：一份领域内核，两种编排外壳。**

```
┌──────────────────────── 接入层 ────────────────────────┐
│  Electron GUI（双模式页面）      CLI / 引擎进程         │
└──────────────┬──────────────────────────┬──────────────┘
┌──────────────▼──────────────┐ ┌─────────▼──────────────┐
│ 编排层 A：session（模式一）   │ │ 编排层 B：library（模式二）│
│ 无状态单批 → 会话报告        │ │ 建库（来源单元）+ 检索    │
└──────────────┬──────────────┘ └─────────┬──────────────┘
┌──────────────▼──────────────────────────▼──────────────┐
│ 领域内核 core（两模式 100% 共享，无模式概念）              │
│  ingest 解析 → preprocess 掩膜 → features 分层特征        │
│  → match 候选+终验 → render 渲染                          │
├─────────────────────────────────────────────────────────┤
│ 存储层 index：统一 IndexWriter/Reader 接口                │
│  EphemeralIndex（模式一临时） ≈ PersistentLibrary（模式二） │
└─────────────────────────────────────────────────────────┘
```

三条铁律（对应规格硬约束）：

1. **候选与终验分层**：内容哈希 / 全局特征 / 语义嵌入只产生候选（candidate），
   唯一例外是内容哈希的**逐字节身份**（exact，transform=identity，不是"相似性
   结论"）。一切 verified 结论必须出自局部特征 + 几何一致性 + 像素双闸
   （`ALGORITHM.md` §3.5/§3.7 的闸，原样复用）。
2. **掩膜先于一切局部特征**：`natural_mask` 是局部特征提取的强制前置步骤，
   被忽略区域的关键点不进 FeatureSet、不进索引；整图低信息时局部层为空。
3. **结果结构唯一**：模式一、模式二、图内、图间、库命中全部输出同一个
   `MatchResult` 结构（§2.1），只是 `kind` 不同。

### 现状映射（现有代码 → 目标位置）

| 现有 | 去向 | 说明 |
|---|---|---|
| `selfdup_detect.py` 全部 | `core/match/verify` + `core/preprocess` + `core/render` | 算法内核，保持自包含契约（ALGORITHM.md 与代码一一对应），**不拆散**；对外只暴露现有函数面 |
| `cc_excel_forensics` | `forensics/excel` | **数据核查**：OOXML 解析（公式+缓存值+numFmt+元数据）→ 表块/列分类/量纲组/精度 → 五层痕迹检测（公式/偏移参数/序列后缀/分布精度/结构元数据）；口径只查偏移参数，不查数据间计算关系（设计见 docs/数据核查设计.md） |
| `copycatch_engine.extract_images` | `core/ingest/extract` | 抽图逻辑（直读/docx/pptx/xlsx/pdf/旧 Office）两模式共用 |
| `copycatch_engine._dhash` 等 | `core/features/hashes` | 全局粗筛哈希 |
| `copycatch_engine.similar_pair / _feature_cache` | `core/match/verify`（薄封装 sd.*） | 图间终验与库终验统一为一个函数 |
| `copycatch_engine.detect_similar` | `core/match/candidates`（暴力全对策略） | 退化为候选生成策略之一（小批量），不再自带验证 |
| `copycatch_db.Shard` | `index/vectors` | 分片向量格式不变，改为按来源单元分区存放 |
| `copycatch_db.MetaDB` | `index/catalog`（库级）+ `sources/*/source.json`（源级） | 元数据拆两层（§4） |
| `copycatch_db.FeatureStore.search` | `library/searcher` + `core/match/candidates`（索引投票策略） | 漏斗统一 |
| 引擎 stdout JSON-lines 进度协议、GUI `media://` 协议、canvas 叠加视图 | 原样保留 | 进程边界与渲染资产不动 |

物理布局建议演化为包结构（迁移期允许保持三文件平铺，按 §9 阶段推进）：

```
copycatch/
  core/
    model.py            # §2 全部数据结构（dataclass，纯数据）
    config.py           # §8 配置装载：默认值 ← config 文件 ← CLI/GUI 覆盖
    ingest/  expand.py extract.py locator.py
    preprocess/ natural_mask.py quality.py channels.py
    features/ hashes.py globalfeat.py localfeat.py embed.py extract.py
    match/   candidates.py verify.py selfmatch.py dedupe.py
    render/  overlay.py report.py
  index/    base.py vectors.py catalog.py
  session/  runner.py            # 模式一编排
  library/  builder.py manager.py searcher.py   # 模式二编排
  engine/   cli.py               # 进程入口 + JSON-lines 协议
app/                            # Electron GUI（§7）
```

---

## 1. 模块职责

### core（领域内核，两模式共享）

| 模块 | 职责 | 关键约束 |
|---|---|---|
| `ingest/expand` | 输入（文件/多选/目录）→ 源文件清单；跳过输出目录自身；扩展名白名单 | 纯枚举，不读内容 |
| `ingest/extract` | 源文件 → `[ImageAsset]`（含像素副本路径）；图片直读、docx/pptx/xlsx zip 流、PDF=PyMuPDF、旧 Office 签名扫描 | 中文路径字节读写（ALGORITHM.md §3.1）；RGBA 保 alpha（T19） |
| `ingest/locator` | 为每张图构造 `ProbeLocator`（文档内位置，尽力采集：pdf 页码+页内 bbox、zip 媒体名、流偏移） | 追溯链的物理来源，采集不到的字段为 None，不猜测 |
| `preprocess/natural_mask` | **自然图像掩膜**：输出 keep 掩膜 + `natural_ratio`；覆盖底色/透明/文字（现有三规则）+ 纯色块/规则长直线/网格表格/条带周期/低纹理高定向块（§6 新增） | 向量化实现（688s 教训，ALGORITHM.md §7）；掩膜产物挂在 ImageAsset 上 |
| `preprocess/quality` | 低信息图判定：`natural_ratio < low_info_thr` → `low_info=True` | 判定只依赖掩膜统计，不看特征结果 |
| `preprocess/channels` | 通道选择（面板级 best_channel / 整图 top3） | 现有逻辑平移 |
| `features/hashes` | 内容哈希（像素 SHA-256，身份/去重）+ 感知哈希（dHash/pHash，全局粗筛） | 哈希计算在掩膜**之前**、且不受掩膜影响（身份比对需要全图） |
| `features/globalfeat` | 全局特征向量（粗筛层；初期=dHash/pHash 海明空间，预留池化向量） | 只产候选，永不出结论 |
| `features/localfeat` | 局部特征：B/G/R 三通道 × {direct, mirror_h, mirror_v}，SIFT 参数沿用；**强制吃掩膜**：keep==0 的点直接丢弃 | 掩码过滤后不足 4 点的通道/变体置空 |
| `features/embed` | 可选语义嵌入（DINO/CLIP 接口，缺省关闭，权重即启用） | 只产候选 |
| `features/extract` | 编排单图：`natural_mask → low_info? → {hashes, global, [local], [embed]}` 一次性产出 `FeatureSet` 挂到 ImageAsset | low_info=True 时 local 层**整层为空**（一个点都不提） |
| `match/candidates` | 候选生成，接口 `generate(probes, gallery_index) → [CandidatePair]`。两种策略：**暴力全对**（dHash 预筛，小批量）与**索引投票**（分片 ANN 按图计票，库/大批量） | 只输出候选+原始票数/分数，不判 verified |
| `match/verify` | 成对终验：精确 KNN + 双模型 RANSAC + 展布检查 + 镜像折叠 + 双闸 NCC + 区域增长 → `MatchResult`。图内（detect_whole）与图间走同一闸 | 引擎可插拔（SIFT 现役，SP+LightGlue 预留，返回 dict 即约定，ALGORITHM.md §8） |
| `match/selfmatch` | 自匹配排除规则（§5.4，三层） | 候选层与终验层各拦截一次 |
| `match/dedupe` | 簇去重/合并：包围盒双向重叠 > 0.6 且变换一致；重复关系连通分量分组（cross_reuse 沿用） | |
| `render/overlay` | 连线图/区域图/交叉总览（`sd.render_*` 现有规范，ALGORITHM.md §3.9） | 可视化规范勿增删 |
| `render/report` | `matches[] + flags[] + 统计 + 配置快照` → results.json（schema v2，§2.4） | 报告自足：不依赖库或原文件即可重绘（--viz-only 沿用） |

### index（存储层）

| 模块 | 职责 |
|---|---|
| `index/base` | `IndexWriter / IndexReader` 接口：add(assets)、exact_lookup(sha)、global_screen(probe)、local_vote(probe)、stats()。两个实现：`EphemeralIndex`（内存/临时目录，模式一）与 `PersistentLibrary`（库目录，模式二）。**模式一的"图间复制"与模式二的"检索"通过此接口共用候选漏斗与终验** |
| `index/vectors` | 向量分片（现 `Shard` 格式：vectors.f16 + ids.i64 追加写、memmap 读、faiss FlatIP 或 numpy 暴力）；分片属于单个来源单元 |
| `index/catalog` | 库级目录：`library.json` 清单（来源列表 + next_feature_id，可重建的缓存）、`global/hashes.sqlite` 跨来源精确去重表 |

### session（模式一：单批分析，无状态）

`runner.run(input, options, outdir)`：expand → extract → 特征 → 建临时索引 →
intra（逐图 detect_whole）+ cross（候选漏斗 + 终验）→ 聚合去重 → 渲染 →
会话报告。**除 outdir 外零落盘、零库依赖**；同输入同配置可完整复现。

### library（模式二：库检索，有状态）

| 模块 | 职责 |
|---|---|
| `builder` | 建库：一次导入 = 新建来源单元或向既有来源追加；expand → extract → 特征 → 写入该来源目录 + 全局哈希表；来源内 SHA 幂等，跨来源允许同图并存 |
| `manager` | 来源单元增删改查、元数据（名称/备注）、一致性校验（manifest 重建、哈希表↔目录对账）、存储统计 |
| `searcher` | 检索：查询输入（文件/目录/图片，与模式一同法 expand+extract+特征）→ 漏斗（exact → 全局 → 可选嵌入 → 局部投票，扇出全部来源）→ 终验 → `MatchResult(kind=library)` + 双侧追溯 |

### 非目标（本期不做）

网络爬取入库、OCR 内容比对、跨机分布式检索、语义嵌入的训练（只留推理接口）。
取证（forensic）保留为模式一可选检测项与检索附加信息，数据结构独立（§2.3），
不进库、不进 MatchResult。

---

## 2. 数据模型（core/model.py）

### 2.1 MatchResult —— 统一判定结构（两模式唯一结果类型）

```
MatchResult
  result_id          # 会话/检索内稳定 id，UI 联动用
  kind               # intra（图内）| cross（图间，模式一）| library（库命中，模式二）
  side_a, side_b     # SideView（见下）；intra 时两侧指向同一 ImageAsset
  geometry
    transform_type   # identity | translation | similarity | homography
                     #   | mirror_h | mirror_v（镜像折叠后并入的最终类型）
    matrix           # a→b 3×3（含反射折叠，ALGORITHM.md §3.5）
    inliers          # 内点数（identity 时 = 全部像素，无意义则 0 并注明）
    spread_ok        # 内点空间展布检查结果
  similarity         # —— 原始分数一律保留，不做离散化 ——
    ncc              # 结构像素 Pearson（None=纹理不足不给结论）
    rank_ncc         # Spearman
    global_score     # 候选层分数（dHash 海明距 / 全局余弦 / 嵌入相似度），
                     #   字段标注 candidate-only，UI 显示为"粗筛分"
    votes            # 局部 ANN 命中票数（索引路径时）
  regions
    poly_a, poly_b   # 双侧区域多边形（区域增长后）
    overlap_frac_a   # poly_a 面积 / a 图面积
    overlap_frac_b
  verdict
    level            # verified | candidate | rejected（三态，非布尔）
    reason           # 闸门明细：过了哪道/卡在哪道、差多少（如 "NCC 0.74 < 0.80"）
  evidence
    matches_sample   # ≤300 对抽样特征点（GUI 连线）
    view_paths       # 可视化产物路径（连线图/区域图）

SideView             # —— 命中可追溯到的"一侧" ——
  asset              # ImageAsset（含缩略/像素副本路径）
  locator            # ProbeLocator（文档内位置 + 来源单元 id）
```

规则：

- `verified` 只能由 `match/verify`（局部+几何+像素闸）或内容哈希身份（identity）
  产生；global/embed 路径最高只能到 `candidate`，reason 必须注明
  "仅全局相似，未通过/未进入局部验证"。
- `rejected` 只保留**进入终验**的候选对（RANSAC 内部淘汰的巧合簇不外露，防噪声
  爆炸）；保留时带 reason 与全部原始分数，供召回层排查（沿用 panels 模式
  "未验证对也输出"的惯例）。
- exact（逐字节相同）：transform_type=identity、ncc=1.0、区域=双侧整图框、
  inliers=0。这是**身份判定**而非相似性结论，不受"全局不得单独作结论"约束，
  但 UI 需与 verified 区分徽标。
- 低信息图（low_info）参与的对：无局部层 → 永远到不了 verified，最高
  candidate，reason 注明"低信息图，仅全局特征可用"。

### 2.2 资产与特征

```
ImageAsset
  asset_id           # 会话/库内唯一
  sha256, width, height, dhash
  pixel_path         # 像素副本（保 alpha 的 PNG；模式一在 outdir/media，模式二在来源目录 media/）
  loader             # {kind: direct|docx|pptx|xlsx|pdf|legacy, file_path, media_name?, page?, byte_span?}
  natural_ratio      # 自然图像区占比（掩膜统计，0~1）
  low_info           # natural_ratio < low_info_thr
  features           # FeatureSet?（按需填充）

FeatureSet           # —— 分层，按需填充，层缺失即"该图不支持该层" ——
  content            # sha256（永远有）
  global             # {dhash, phash?, gvec?}   低信息图只有这层
  local              # [(channel, variant, kpts, desc)]  掩膜过滤后；low_info 或全被滤时为空
  embedding          # vec?（可选层，缺省关闭）

ProbeLocator         # —— 追溯链的节点 ——
  source_unit_id     # 模式二=来源单元 id；模式一=会话 id
  file_path          # 源文件（docx/pdf/图片本体）
  file_kind
  page?              # PDF/PPTX 页码（1-based）
  page_bbox?         # 图片在页面上的 [x,y,w,h]（pdf 可采集：get_image_rects；其余 None）
  media_name?        # zip 内部路径
  byte_span?         # 旧 Office 流偏移
  citation?          # {label, caption} 可选：图号/题注（"Figure 3E"），人工或后续解析补充
```

### 2.3 取证结构（独立于 MatchResult）

```
ImageFlags           # 单图性质标记，非"对"关系
  asset_id
  flags[]            # {type, confidence, detail, evidence_path?, …结构化字段}
                     #   PS 类：ps_edit_tag / ela_anomaly / noise_inconsistency / jpeg_recompress
                     #   AI 嫌疑：ai_generated_tag / ai_freq_suspect / ai_model{model,prob,windows}
                     #   标识类（2026-12-28）：c2pa_valid / c2pa_camera / c2pa_tampered / c2pa_manifest
                     #     {generator,issuer,source_types,instance_id,failures}、aigc_label
                     #     {label,content_producer,produce_id,content_propagator,propagate_id,where}、
                     #     gen_params{generator,key,params}、sdxl_watermark{payload,ber,nbits,mode}
                     #   元数据：metadata_stripped（仅 JPEG；有 C2PA 凭证时不报）
  ai_verdict         # {level: confirmed|declared|likely|suspect|none, generator,
                     #  ids[{kind,label,value}], basis[flag type…]}  三层证据汇总（ALGORITHM §12）
  ai_model           # 像素模型原始结果（flag dict）或 None
  suspicious         # 汇总布尔：启发式可疑 ∨ 模型命中 ∨ verdict≥suspect ∨ 凭证被改
```
数值类 flag 只保留 conf≥0.3；凭证/标识/水印/模型类是"有或无"的事实，恒保留。

### 2.4 报告 schema v2（results.json）

```
{ version: "2.0",
  mode: "session" | "library-build" | "library-search",
  input, created_at,
  config_snapshot,          # 本次运行全部阈值（可复现）
  assets: [ImageAsset…],    # 含 locator / low_info / natural_ratio
  matches: [MatchResult…],  # intra+cross（模式一）或 library（模式二），统一结构
  flags: [ImageFlags…],     # 模式一可选
  stats: { sources, images, low_info, verified, candidate, rejected, exact, clusters } }
```

会话报告与检索报告是同一 schema 的两种 mode 取值——GUI 结果页因此可复用。

---

## 3. 索引方案

### 3.1 库目录布局（来源单元物理隔离）

```
<library_root>/
  library.json              # 清单缓存：来源列表、next_feature_id、库级配置快照；
                           #   损坏可由扫描 sources/ 重建（manager.verify）
  global/
    hashes.sqlite           # 唯一的跨来源文件：(sha256, source_id, image_id) 联合唯一
                           #   精确查询/幂等判定用；删除来源 = 删该 source_id 的行
  sources/
    <source_id>/            # ★ 来源单元：一次导入一个，物理目录隔离
      source.json           # 来源元数据：名称/备注/创建时间/导入记录
                           #   + 图片清单（ImageAsset + ProbeLocator + 统计）
      vectors/              # 该来源的局部特征分片（Shard 格式不变）
        shard_0000/         #   vectors.f16 + ids.i64（追加写，2M 向量/片自动开新片）
      global.f16            # 该来源的全局特征矩阵（每图一行，dHash/gvec）
      embed.f16             # 可选语义嵌入（同布局）
      media/                # 图片像素副本（保 alpha PNG）——库自足：原文件移走仍可
                           #   终验与渲染；随来源删除一起消失，无悬空引用
```

关键性质：

- **来源单元 ↔ 索引文件一一对应**：删除来源 = `rm -rf sources/<id>/` +
  `DELETE FROM hashes WHERE source_id=?` + 更新 library.json。其他来源的文件
  零接触（物理隔离天然满足"删除不得影响其他来源"）。
- **增量**：向既有来源追加导入 = 在其 `vectors/` 追加分片或新开分片 +
  source.json 增行 + hashes 增行。跨来源同图允许并存（不同文献引用同一图
  本身是有价值的命中，且各自独立可删）。
- **feature_id 全局分配**（library.json 记 next_feature_id，单调递增，删除后
  空洞不回收）——保持 ids.i64 兼容，跨来源合并候选无需二次映射。
- **分片格式不变**：现有 `Shard`（f16 追加写 + ids.i64 + faiss FlatIP/numpy
  暴力双路）直接复用，只是分片归属从"全局池"改为"来源私有"。
- 升级路径不变：单来源分片超阈值后原地重建 IVF-PQ，接口不变（ALGORITHM.md §11）。

### 3.2 EphemeralIndex（模式一临时索引）

同一 `IndexWriter/Reader` 接口的内存实现：`dict` 元数据 + 内存向量块（不落盘，
或落 outdir 供调试）。模式一的"图间复制"把批内全部图建进临时索引，再对每图
做一次检索式查询（每图既是 probe 也是 gallery，对称去重后走同一漏斗）——
由此图间复制与库检索**共享候选生成与终验的全部代码**。
小批量（配对数 ≤ full_pair_cap，默认 60）时允许走暴力全对策略跳过建索引
（等价于暴力 ANN，更快）；两策略产出同一 CandidatePair 结构。

### 3.3 检索漏斗（两模式统一，只描述库/大会话路径）

```
① content hash 精确：sha256 ∈ hashes.sqlite → exact 命中（全部包含该 sha 的来源）
② 全局粗筛：dHash 海明 ≤ thr / gvec 余弦 ≥ thr → 候选对池（低信息图只能走这条）
③ 可选嵌入 ANN：语义近邻 → 追加候选池（只加池，不判决）
④ 局部投票：逐来源分片扇出 ANN（余弦 ≥ COS_THR）→ 按 image_id 计票
   （局部复制天然贡献成簇票）→ 票数 ≥ MIN_VOTES → 候选对池
⑤ 终验：候选对逐对 verify（几何+像素双闸+区域增长）→ MatchResult
```

①–④ 只产生 candidate；⑤ 是唯一 verdict 来源。每层耗时/命中数记入 stats
（现有 ann_ms/took_ms 惯例保留）。

---

## 4. 匹配流程

### 4.1 模式一（session，无状态）

```
expand(输入) → [源文件]
extract → [ImageAsset + ProbeLocator]（像素副本 → outdir/media）
features.extract：逐图 natural_mask → low_info 判定 → FeatureSet 分层
intra：逐资产 detect_whole（现有整图自匹配全套：近距排除/迭代RANSAC/镜像折叠/
       双闸/区域增长）→ 映射为 MatchResult(kind=intra, side_a=side_b=asset)
cross：建 EphemeralIndex → 候选漏斗（小批量暴力/大批量投票）→ verify
       → MatchResult(kind=cross)
聚合：dedupe + 重复关系连通分量（cross_reuse 分组沿用）
渲染：连线图/区域图/交叉总览 + results.json（schema v2）
```

低信息图在 intra 中跳过局部自匹配（无点可提），在 cross 中只参与哈希/全局层。

### 4.2 模式二建库（builder）

```
import(input, target_source?):
  source = target_source 或新建 <source_id>
  expand → extract → 逐图特征
  来源内幂等：sha 已在该来源 → 跳过（记日志）
  写入：vectors/ 追加分片 + global.f16 追加行 + source.json 增行
        + hashes.sqlite 增行（跨来源同图并存）
  更新 library.json（统计与 next_feature_id）
```

建库阶段**不做匹配**，只做解析与入库（含掩膜过滤——被忽略区域的关键点
不进索引，由 FeatureSet 保证）。

### 4.3 模式二检索（searcher）

```
query(input)：与模式一同法 expand → extract → 特征（查询侧三通道 ×
  {direct, mirror_h} 重提取，镜像召回沿用现有做法）
漏斗：hashes 精确 → 全局 → [嵌入] → 逐来源分片投票 → 候选
自命中排除：exact 命中查询图自身（同 sha 且同像素来源）→ 标 self，
  不计入"检出他人"；查询批内部的 intra/cross 照常可选运行
终验：verify（读来源目录 media/ 像素副本，不依赖原文件）→ MatchResult(kind=library)
输出：命中 + 双侧追溯链（source_unit → file → page/bbox → region）
```

### 4.4 自匹配排除（三层，规格硬约束）

| 层 | 场景 | 规则 |
|---|---|---|
| 图内近距 | intra 自匹配 | 关键点距离 < max(12px, 1%·对角线) 的候选在 Lowe 比值**之前**剔除 + 折叠后平凡自映射剔除（sd 现有，T13） |
| 图间同资产 | cross/library | 同一 ImageAsset 不与自身配对；同 file 同 page 同 page_bbox 的两资产视为同物，跳过 |
| 检索自命中 | library-search | 查询图已入库 → exact 命中自身标 self=true；"空间过近"另含命中区域 < 最小结构像素下限（300，现有）不算结论 |

镜像的显式处理收敛为一个 `variant ∈ {direct, mirror_h, mirror_v}` 参数贯穿
特征层（翻转图原生检测，T3）、终验（翻转坐标系内 RANSAC 后折叠 F，T2）、
MatchResult.transform_type（折叠后类型）三处，禁止任何一处隐式省略。

---

## 5. 自然图像掩膜扩展（算法硬约束 #1 的落点；2026-09-27 阶段 3 已落地）

现有 `exclusion_mask`（底色/透明/文字三规则，ALGORITHM.md §3.8-①）保留为
基础，`cc_features.natural_mask` 在其上叠加（**as-built**——按实测校准后
的最终形态，与最初设计的差异均有数据背书）：

| 类别 | 实现 | 计量 |
|---|---|---|
| 内部平坦区（纯色块） | 下采样 ≤2048 分析图上 16px 块灰度 std<2.0 → 2×2 块开运算（保护 ≤32px 小平滑物体） | **中性**（不参与匹配，不计入低信息——黑底是真实显微图的结构） |
| 规则长直线 | Canny+Hough：长度 ≥ max(25%·max边, 120px) → 7px 排除带；**只取近水平/垂直段**（`line_max_skew`=0.2，2026-09-27 T23：斜向"长线"多为显微斑驳背景的边缘链被 Hough(maxLineGap) 缝合——图片5 斜线占线长 85% 误吃 44% 画面；发表图轴线/表格线/面板框必轴对齐；旋转图的斜线由基础掩膜细条规则兜底） | 覆盖物 |
| 文字/小标记 | 基础掩膜三规则（含笔画宽度）；**白色水印规则加双重上下文豁免**（2026-09-27 T24，见下） | 覆盖物 |
| ~~图表类块~~ | **已删除**（T21）：在合成图表上从不触发、在荧光上边缘误触发，纯害无益；图表类由 平坦+直线+文字 组合覆盖 | — |
| ~~网格结构填充~~ | **未实现**（风险 > 收益：3×4 面板拼图会被整体填充）；表格由线条带+文字+平坦覆盖 | — |
| UI 截图 | 平坦面板 + 边框线 + 文字规则的组合涌现 | 覆盖物 |

**白色水印规则的双重上下文豁免（T24）**：亮场显微图里被密集暗斑切碎的
亮组织小片（2-8px）与白色水印文字同形，曾被整块误判文字（图片5 红框区
96% 被排除、关键点只剩 3 个）。豁免条件（缺一不可，否则维持文字判定）：
① **环带无画布**——画布定义为"与图像边缘连通的连片底色"（参数无关；
视野内部 ≥245 散点高光也是 nearbg 但从不贴边，按像素膨胀做环带会被
散点涂满整区）；② **邻域对比 <60**（15px 窗 std，组件均值）——文字
笔画切碎的白片邻域对比极高（黑字 vs 白底，合成 UI 实测 ~79），组织
碎片邻域对比中等（图片5 实测 ~34）。暗底荧光的白色水印环带≈黑底 →
仍按文字排除（原用途不回归）。

**低信息判定（双条件，T22）**：`content_ratio < 0.15` 且 `强结构像素
（|Laplacian|>8 ∧ keep）< 8000`，或内容区 < 1e4 px。其中
`content_ratio = 厚实自然区 / (厚实自然区 + 覆盖物)`，厚实区 = 对
(keep − 平坦区膨胀 1 块的记账带) 腐蚀 4px——细笔画/抗锯齿残渣/块网格
边界假框消失，成片信号区存活（膨胀只进记账，绝不进 keep，T20）。
实测分离度：图表/UI 强结构 0-3k px，自然/荧光 22k-4M。

- 掩膜三路生效：intra（`detect_whole(mask=…)` 注入）、图间
  （`sift_match(maskA/maskB)` 关键点过滤 + NCC exclude）、库
  （入库/查询特征过滤，`local_for_index` 低信息返回空）。
- 像素证据下限按图幅分档（T25，2026-09-27）：`structure_correlations`
  的三道 300px 下限（多边形面积/允许像素/P90 结构像素）对 <0.4MP 小图
  相对收紧约 6 倍——同物理内容的小图重复区会卡死在"结构像素不足"
  （图片5 红框凸包 in_ov≈3000 恰差一步）。分档：≥0.4MP 保持 300，
  小图 120；现有基线全部 ≥0.4MP，零回归。
- 小图检测前 2× 升采样（T26，2026-09-27）：<0.4MP 的图在
  `detect_whole` 入口 INTER_CUBIC 2×（掩膜最近邻同步放大），检测/验证
  全程在升采样坐标系，记录/可视化前统一折回原坐标（单应
  diag(k,k,1)·M·diag(1/k,1/k,1)、仿射平移 ×k、多边形/内点 ×k）。
  动机：低分辨率图小结构关键点不足（图片5 黄对 30×119px 窄条孤立仅
  10 内点；2× 后各对关键点 3-5×，四组人工标注重复对全部检出：
  94/46/39/26 内点、NCC 0.978-0.992）。升采样路径的验证证据下限
  显式传 120（否则图幅超 0.4MP 误跳回 300 档把小凸包再饿死一次）。
  ≥0.4MP 逐位不变（基线资产全部在此之上）。
- 独立测试集 `cc_masktest.py`（合成柱状/折线/表格/UI/自然/荧光六例，
  11 项断言）+ 真实基线（图片1/2/3/10 掩膜前后逐簇对比）。
- 低信息图语义：只保留哈希/全局层；exact 身份对仍可判定（候选层
  exact_pairs 覆盖全部资产对）；verdict 封顶 candidate。
- 已知保守局限：细长弯曲笔画（折线图曲线）保留在 keep——整图仍判低信息，
  混合图中由 NCC 闸兜底。
- 低信息绝对下限按图幅自适应（T27，2026-09-28）：`min_content_px` 的
  绝对分支对 <250k 的小图/裁剪片段等比收紧会整层误杀（130×110 组织
  裁剪、300×500 稀疏点状荧光裁剪的 denom 5-9k 都曾被判低信息——
  查询侧特征归零 = "以图查重"失明，入库侧同样存不进特征）。自适应：
  `min(10000, max(1500, 0.04·H·W))`；图表/UI 仍由双条件分支拦截
  （实测 content_ratio≤0.13 且 strong≤5.4k，与绝对分支无关）。
- 图间/库终验与图内同杠杆（T27，2026-09-28）：`similar_pair`（cross 与
  library 共用）此前只有单通道验证、无升采样——与图内路径的三项差距
  补齐：①双侧均 <0.4MP 的小图对先 2× 升采样再匹配（同倍缩放保持相对
  尺度），矩阵/多边形/连线抽样折回原坐标；②终验未过时 B/G/R 九通道
  组合复验（发现几何的通道未必是信号最强通道，换色副本召回）；③升采样
  路径证据下限显式 120。调用方（detect_similar / cc_library.search）
  透传 BGR 原图。实测：整图查询反查库内裁剪片段（461 内点 0.993 定位
  5.8%）、裁剪查询溯源原图（381 内点 0.993）、docx 内嵌图跨格式身份
  命中全部打通。
- 图间局部相似＝多簇终验（T28，2026-09-28）：用户要求"图间局部重复也
  要能找"——单簇版（sift_match 只取一个最佳共识）在高自相似点云上会被
  错误全局共识垄断（图片3 查库：121 内点 NCC 0.047 的点噪声共识吸收
  一切），且几何发现锁死在两图各自的全图最佳通道（局部内容所在通道
  未必方差最大）。`sd.pair_clusters` + `similar_pair_multi`：迭代抽簇
  （抽出即移除内点，T16 杠杆）× 同通道 4 组合发现（gray/B/G/R，跨组合
  按 bbox-IoU 去重）× 逐簇双闸/九通道复验/区域增长。verified 全收、
  rejected 每对保留最优一条（防淹没）。实测：setB 裁剪↔全图 42→109
  内点；图片2 局部面板裁剪查库 → verified 240 内点 NCC 0.9995 定位
  14.2%。**图片3 查库无命中是正确结论**——三种独立方法（SIFT 多簇/
  整图多尺度模板/切块模板，平坦块过滤防退化）证明其与库内图片无任何
  尺度、位置的像素级重复，属同论文"家族相似"（同类染色相似纹理）。

---

## 6. UI 信息架构（Electron，演进现有 app/）

顶层从"单页四 tab"改为**双模式导航 + 设置**；结果组件全部复用。

```
顶栏: [单批分析] [特征库] [设置⚙]
────
单批分析（现有布局演进）
  ① 输入区    选文件/目录；检测项开关（图内重复/图间复制/取证标记）；
              高级折叠面板（NCC 阈值/最小内点/设备/配置文件路径）
  ② 展开预览  侧栏源文件→图片树；图片行带 low_info 徽标、尺寸、natural_ratio；
              可勾除个别图（会话内剔除）
  ③ 进度      阶段化进度条 + 消息行（JSON-lines 协议沿用）
  ④ 会话报告
     总览卡片  源文件数/图数/低信息图数/verified/candidate/exact/簇数
     结果列表  MatchResult 行：缩略图对 + verdict 徽标 + 相似度(ncc) + 内点数
              + 变换类型徽标；分组切换：按重复簇 / 按图 / 按严重度
     详情页    并排 canvas 叠加视图（源区蓝/重复区红多边形 + 同色连线，
              平移缩放 + 图层开关——现有组件）
              证据表：ncc/rank/votes/global_score 原始值、内点、变换类型+矩阵、
              双侧区域占比、verdict reason
              追溯链（两侧）：文件 → 页码/页内位置 → 图片 → 区域
     操作      打开输出目录 / 导出 HTML/JSON
────
特征库
  左栏  来源单元列表：卡片（名称/备注/时间/文件数/图数/特征数/磁盘占用）
        操作：导入追加 / 重命名备注 / 删除（确认文案明示"仅删除本来源，
        其他来源不受影响"）/ 详情
  右上  检索区：查询输入（文件/目录/图片）+ top-K + 参数 + 运行
  右侧  检索报告（复用会话报告组件，差异点）：
        - 命中行多一枚"来源徽标"（命中自哪个来源单元）
        - exact / candidate / verified 三分区
        - 追溯面板：完整链 source_unit → 文件 → 页/页内 bbox → 区域框，
          库内像素副本叠加显示（同一 canvas 组件）
  来源详情视图  source → file → position → image 树 + 图片网格（low_info 标注）
  库维护  统计 / 一致性校验（重建 manifest、哈希表对账）/ 存储迁移（预留）
────
设置  阈值面板（分节映射 config 文件：掩膜/特征/候选/验证/渲染/索引）、
      设备选择、可视化默认项；读写同一 config 文件（与引擎 --config 同源）
```

**共享组件清单**（两模式结果页同一数据源 schema v2）：
OverlayViewer（canvas 叠加）、MatchRow、EvidencePanel、TraceChain、
VerdictBadge（verified/candidate/rejected/exact 四态）、TransformBadge
（translation/similarity/homography/mirror_h/mirror_v/identity）、
LowInfoBadge、ProgressRow、AssetTree。

引擎进程边界不变：GUI 仍 spawn 引擎 exe/py、stdout JSON-lines 进度、
results.json 落地后读取。库管理通过扩展引擎 CLI 参数实现：
`--db-create/--db-import <input> [--source <id>]`、`--db-sources`（列表）、
`--db-remove <id>`、`--db-query <input>`、`--db-verify`。

### 6.1 窗口形态与外观 as-built（2026-10-09，T33）

参考 ainice-fence `docs/ui-design-spec.md`（液态玻璃）重做视觉与窗口：

- **无边框窗口**（`frame:false`）+ **菜单栏不显示但不删**（`autoHideMenuBar`，
  保住 Ctrl+R/F12）。顶栏兼任标题栏：`#app-topbar` 整条 `-webkit-app-region:
  drag` 可拖动/双击最大化，`.topbar-actions`/`#mode-nav`/所有按钮划 `no-drag`。
- **右上角控件**（顺序即优先级）：缩放下拉 → 主题切换 → 窗口三键
  （− □ ✕，仅关闭键 hover 用 err 语气）。缩放为**预设档** 50%~400%
  （词表单一来源在 main.js，preload 镜像给下拉），按钮显示 webContents
  **实际 zoomFactor**（Ctrl+滚轮改过也如实，打开下拉即刷新）；选档 =
  写 `userData/settings.json`（原子写） + `setZoomFactor`，开窗时经
  `webPreferences.zoomFactor` 恢复（先生效再渲染，不跳档）；越界值回落
  100%。窗口三键走闭集合 IPC（`window-action`），最大化图标由主进程
  maximize/unmaximize 事件**推送**（双击标题栏也跟手）。
- **主题**：`midnight`（默认暗）/ `daylight` 两套全套 CSS 令牌（`:root` +
  `[data-theme]`），`index.html` 首帧同步引导 + localStorage 持久。
  组件零硬编码色值；语义色不换色相只调明暗（浅色底压暗保对比度）。
- **防遮挡层级**：`#app-topbar` z-index 30 < `.pop-menu__list` 60 <
  `#detail-modal` 100；顶栏不设 overflow 裁剪；浮层用实心底 + shadow-pop。
  验收含 elementFromPoint 三点探针（下拉上/中/下命中均在菜单内）。
- **窗口尺寸服从工作区**（DIP）：高 DPI 屏（如 200% 缩放的 4K）逻辑桌面
  可能只 960×540，固定 1480×940 会超屏把控件顶出可见区——窗口与最小
  尺寸都按 `screen.workAreaSize` 收窄并居中。
- 浏览器预览兜底（规范 §9.6）：`app.js` 桥缺失时用惰性桩渲染页面
  （缩放显示"—"），渲染层目录 `python -m http.server` 即可做视觉验收。
  已知环境差异：IAB/合成鼠标点击会被 `-webkit-app-region: drag` 区吞掉
  （真实用户点击不受影响）——自动化验收用页面内派发点击。
- **preload 桥的命名陷阱**（2026-10-09 实战）：`contextBridge.exposeInMainWorld`
  定义的 `window.api` 是**不可配置的全局属性**，渲染层再写
  `const api = ...` 会触发早期 SyntaxError（**整个 app.js 解析失败，
  所有按钮一起失效**，浏览器预览因无该属性反而正常）。补预览桩必须
  走 `if (!window.api) { window.api = {...} }`，绝不声明同名标识符。

### 6.2 液态玻璃 v2 + 透明磨砂窗口 as-built（2026-10-20，LabPan 方案移植）

> 完整复现文档（自包含关键代码/常量/踩坑根因，供其他 agent 复刻）：
> `docs/UI复现说明.md`。以下为 as-built 摘要。

依据 LabPan `docs/UI复现说明.md` 重做美术并移植「透明磨砂」窗口效果：

- **CSS 玻璃设计系统**（`renderer/style.css`，全量令牌重做）：
  - 圆角体系 10/12/14/24/28（控件→卡片→弹窗）+ `--window-radius` 26px；
  - 三层玻璃 `--glass-soft`（顶栏/侧栏/页签条）→ `--glass`（卡片）→
    `--glass-strong`（弹窗/下拉），配亮描边 + 顶部 1px 内高光
    （`--glass-inner`）+ 蓝调软阴影（浅色）；
  - 滤镜令牌 `--glass-filter`（chrome 24px/1.85~1.9x）与 `--card-filter`
    （卡片 16px/1.5x，卡片多、模糊半径收敛）；统一过渡
    `--transition` 220ms cubic-bezier(0.22,1,0.36,1)。
- **透明磨砂**（透出桌面被模糊，与焦点无关，不用系统 Acrylic/Mica）：
  - `main.js`：`transparent:true` 无边框窗口（设置 `transparency` 关闭则回
    实底，重启生效）；`capture-backdrop` IPC 用 `desktopCapturer` 截窗口
    背后桌面（四周扩 900 物理像素、半分辨率 + JPEG78 压缩）；
  - **自窗排除**：Electron `setContentProtection` = WDA_MONITOR（截屏留
    黑块，不可用），经 **koffi**（FFI，N-API 预编译）直调
    `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`，截前 70ms 生效、
    截后恢复；
  - `renderer/backdrop.js`：几何换算（物理像素 ÷ devicePixelRatio 含缩放档）、
    拖动 `move` 事件 rAF 合并只平移 transform（GPU 合成不重截）；
    重截调度（2026-10-20 用户实测迭代）：**只发生在静默期**——move 事件流
    停手 350ms / moved·resized·缩放档变化防抖，加进行中互斥 + 1500ms 冷却；
    **自激循环断链**（用户实测约 3s 一闪，两轮迭代）：① 截屏的排除属性切换会
    引发无位移的合成 move/moved 事件——主进程只转发"边界真实变化"的事件
    （位移为零的丢弃，截屏期间的真实变化挂起截完补发）；② 慢速拖动中 ≥350ms
    的微停顿会骗过渲染层静默期造成**拖动中截屏**（微停顿截屏 ~1.5s + 冷却
    1.5s = 每 ~3s 一闪）——主进程**拖动静默门**：最后一次真实移动 800ms 内
    一律拒绝截屏，真实结束由计时器补一次；被拒的尝试不占用冷却；聚焦刷新
    要求"真实离开 >1.5s"再回归；缩略图上限 2560px 缩短单次截屏耗时；
    ③ **按需截屏（免闪烁策略，最终态 = 用户方案）**：**失焦时截屏为主力刷新**
    （注意力离开本窗口的瞬间换图不会被看见，任何点其他窗口/桌面都触发）；
    点击/聚焦/普通拖动零截屏；仅两类正确性兜底例外——覆盖不足（大幅拖动/
    窗口变大超出已截余量，纯平移不再正确）与缩放档变化（dpr 变，几何必须
    重算）；背景图换图是稀有事件且多数发生在用户不看本窗口的时刻；
    换图先解码再上画布，贴位优先 move 最新位置（防截屏期间旧坐标覆盖）；
    换算全部在渲染层用实测 devicePixelRatio 完成（主进程只发物理原始值，
    采样后重读窗口位置）；
    坐标在排除生效后紧贴采样时刻读取；显示器严格按 display_id 匹配，
    多屏匹配不上宁可降级实底（回落 sources[0] 会整图截错屏）；
    **display.size 是 DIP 不是物理像素**（4K@200% 实测 size=1920×1080、sf=2，
    物理需用 bounds×scaleFactor 自算——误用会把截图 2 倍拉伸，坐标全错）；
    **图层定位符号 = capture_x − window_x**（LabPan §3.3，写反则整图偏移
    2×窗口位置且窗口左上盖不满）；磨砂层画布四周外扩 720 物理像素做九宫格
    边缘延伸（窗口贴屏幕边/拖动后仍铺满全窗口，blur 采样不越界淡出）；
    换算全部在渲染层用实测 devicePixelRatio 完成（主进程只发物理原始值，
    采样后重读窗口位置，解码期间有 move 则用最新位置防旧坐标覆盖）；
    `COPYCATCH_BACKDROP_DEBUG=<dir>` 落盘截屏 JPEG + 几何元数据排障
    （LabPan LABPAN_CAPTURE_DEBUG 同款）；
    **禁止任何轮询**（LabPan §8 回归红线：轮询重截/透明守护都会闪屏）；
  - `index.html`：全部内容包进 `#app-shell` 窗口壳（圆角由 CSS
    `clip-path: inset(0 round 26px)` 裁切，合成层逃逸 border-radius 的根因
    见 LabPan §4.4；最大化收直角），`.window-backdrop` 桌面图层 +
    `#app-shell::before` 雾面层（主题底色+渐变团）。
- **降级链**（任何一环失败都停在实底观感，无黑块/闪屏）：浏览器预览无桥 /
  koffi 缺失 / 截屏失败（含 DXGI 不可用，2026-10-20 沙箱冒烟实测：空缩略图
  守卫返回 null）/ 设置关闭 → `html:not(.backdrop-ready)` 雾面用实底
  `--bg`、窗口无圆角、玻璃用加浓档底色；`@supports` 兜底 backdrop-filter
  不支持的环境。
- 层级铁律保留：内容抬升用 `:where()` 零特异性（不得压过 `#app-topbar`
  z30 / `.pop-menu__list` 60 / `#detail-modal` 100）。
- 设置页新增「透明磨砂窗口」开关（重启生效，写 settings.json）与
  **「透明度 / 磨砂程度」滑杆**（LabPan §6）：纯 CSS 变量实时生效、无需重截屏
  ——磨砂 pct→`--frost-blur` 0~42px，透明度 pct→雾面 alpha 在主题
  `--fog-a-min/max` 间插值（RGB 与 alpha 令牌分离，滑杆与主题正交）；
  localStorage 记忆（cc_alpha / cc_frost）。

---

## 6.3 Tauri 2 桌面壳（macOS）as-built（2026-11-20）

Electron 壳之外新增 `app-tauri/`（与 `app/` 并存，共用同一 Python 引擎）：
`ui/tauri-bridge.js` 造出与 preload 同形的 `window.api`，renderer 零改动；
仅顶栏拖拽改 `data-tauri-drag-region`（WKWebView 不支持 CSS app-region，实测
`CSS.supports` 为 false），磨砂改原生 `NSVisualEffectView`（不提供
captureBackdrop，backdrop.js 自动停用——零截屏天然满足零闪烁铁律）。

实测（M2）：`.app` 509→**222 MB**、`.dmg` 200→**90 MB**、常驻内存
410 MB/4 进程→**97 MB/1 进程**；页面就绪 334–355→291–413 ms（**无优势**）。
端到端与 Electron 同输入同结果（mirror_h / 3091 内点 / NCC 1.0）。细节见
`app-tauri/README.md`。

---

## 7. 配置外置（阈值全部离开代码）

单一配置文件（TOML/JSON），分节：

```
[mask]      笔画宽度阈值、直线长度阈、网格/条带判据、low_info_thr
[features]  SIFT 参数、每通道入库上限、通道数、镜像变体开关
[candidates] dHash 海明阈、COS_THR、MIN_VOTES、full_pair_cap、top_k
[verify]    min_inliers、ncc_thr、rank 偏移、reproj、展布阈值、结构像素下限
[intra]     图内同迁移簇合并：merge_overlap（区域重叠下限）、merge_resid_px（迁移一致残差上限）
[forensic]  AI 生成鉴定：credentials（标识层开关）、watermark / watermark_deep（SDXL 水印及裁剪搜索）、
           pixel_model / pixel_thr / pixel_thr_high（像素模型与门槛）、c2pa_trust_pem（额外信任根）
[index]     SHARD_MAX、IVF-PQ 触发阈值
[render]    抽样上限、透明度等（ALGORITHM.md §3.9 规范项）
```

装载顺序：内置默认 ← 配置文件 ← CLI/GUI 运行时覆盖。**每次运行的
config_snapshot 原样写入 results.json**（复现性）。MatchResult 永远携带
原始分数（ncc/rank_ncc/votes/global_score/inliers），阈值只影响 verdict
判定，不改动分数本身。

---

## 8. 硬约束对照表（设计自查）

| 规格条目 | 落点 |
|---|---|
| 单批无状态、不写库 | session 只写 outdir；零 library_root 依赖 |
| 建库增量导入=来源单元、独立可增删索引 | sources/<id>/ 物理隔离；追加=源内追加分片（§3.1） |
| 来源→文件→图片→引用位置层级 | SourceUnit / ImageAsset.loader / ProbeLocator（§2.2） |
| 两模式共享解析/区域过滤/特征/验证/渲染 | core 层唯一实现；编排层只调不实现（§0 现状映射表） |
| 掩膜先于局部特征、忽略区关键点不入索引 | features/extract 强制前置；low_info 整层不提（§5） |
| 低信息图只留全局 | low_info 规则 + 检索语义封顶 candidate（§2.1/§5） |
| 四层特征、终判=局部+几何 | FeatureSet 分层；漏斗 ①–④ 只产候选，⑤ 唯一 verdict（§3.3） |
| 排除空间过近自匹配 | 三层规则（§4.4） |
| 显式镜像 | variant 贯穿特征/终验/结果三处（§4.4） |
| 阈值外置 + 原始分数 | config 文件 + config_snapshot + 原始分数字段（§7） |
| 相似度/内点/变换类型/区域框 | MatchResult.similarity/.geometry/.regions（§2.1） |
| 索引增量、来源↔索引 1:1、删除隔离 | §3.1 |
| 命中双侧追溯（文件/文档位置/区域） | SideView.locator + regions（§2.1） |
| 模式一/二统一结果结构 | MatchResult 唯一 schema v2（§2.4） |

---

## 9. 迁移路径（分阶段，基线不回退）

每阶段验收统一包含：合成自检 12 例全 PASS；图片1/2/3/10 与 Chen et al 打假图
基线落在 `ALGORITHM.md` §6 容差内；两跑 verified 行 md5 一致（确定性不回退）。

**落地状态（2026-09-27）**：阶段 1、2 已完成并通过等价性验证。

1. ~~**数据模型统一**~~ ✅ 已落地（cc_model.py + results schema v2 + GUI 适配；
   敏感度控件全路径贯通；新旧引擎同输入语义等价 setA 22/22、setB 6/6、
   库检索 16/16；exe 重打包）。
2. ~~**特征分层与配置外置**~~ ✅ 已落地（cc_config.py：TOML 配置 + 模板导出
   + CLI 覆盖语义 + 全量快照；cc_features.py：natural_mask/dhash/
   local_for_index 入库查询共享 + local_for_pair；candidate_pairs 暴力策略
   拆分；natural_ratio 入资产报告。默认值=历史行为，等价性 setA/setB/db
   全 MATCH；配置文件生效实测 22→34 verified）。
3. ~~**掩膜扩展 + 低信息图**~~ ✅ 已落地（2026-09-27）。as-built 与原设计
   的差异：图表块规则被实测数据否决删除（T21）、网格填充因面板拼图风险
   未实现、低信息判定改双条件（T22）、平坦区膨胀只进记账（T20）。
   掩膜测试 11/11；selftest 12/12；真实基线 图片1 19≥18 簇（无掩膜全
   保留，多数内点/NCC 三位小数一致）、图片2 12=12、图片3 1=1（逐位）、
   图片10 9=9；确定性两跑 md5 一致；已知代价：418b webp 上 3 个 18-24
   内点边缘镜像簇重组（显著性地板，记录在案）。
4. ~~**库重构**~~ ✅ 已落地（2026-09-27，`cc_library.py`）。来源单元物理分区
   + 跨来源同图并存 + 删除隔离（实测：删源后校验 0 问题、他源结果不变、
   image_id 不回收）；CLI 扩展 --db-import/--db-sources/--db-remove/
   --db-verify/--source-name/--source-id（--index 兼容别名）；入库带 alpha
   掩膜。as-built 与原设计的差异：imgids.i64 直接映射特征→全局 image_id
   （取代旧 sqlite features 表，投票免查表）；EphemeralIndex 未单独实现
   ——会话批量沿用暴力+dHash 候选策略（与索引投票同属候选层，接口可
   互换，dHash 海明比对在千级图下已足够且省一次全量特征提取）；全局
   feature_id 分配取消（无下游消费）。旧 copycatch_db.py 退役删除。
   Windows 坑：np.memmap 未释放锁文件，删源前必须 close（实测教训）。
5. ~~**GUI 双模式 IA**~~ ✅ 已落地（2026-09-27），同日按用户反馈**重构**：
   全局详情弹层（两模式共用查看器，Esc/✕/返回关闭——取代"库命中借道
   单批页"的模式跳转）；单批顶栏两段式（常用在首行、NCC/内点/设备收进
   ⚙ 参数折叠，偏离默认亮黄点）；特征库改干净卡片+子页签（🔍检索 /
   📦来源详情——检索栏带查询图缩略预览，来源操作移入详情工具条）；
   设置页加"常用默认值"表单（localStorage cc_defaults，应用于各界面
   输入框初始值）+ TOML 编辑器。**根因修复**：全 CSS 补
   `[hidden]{display:none!important}`——此前缺失，所有 flex 容器的
   hidden 属性被 display 覆盖，三个模式页/弹层/折叠面板全部叠显
   （用户看到的"UI 不合理"主因）。查看器重复打开的窗口监听/RO 累积
   已加 cleanup。

5. ~~**GUI 双模式 IA**~~ ✅ 已落地（2026-09-27）。重构前的首版形态：顶层
   模式导航；来源单元卡片；TOML 设置页（首版详情查看借道单批页——已被
   上方重构取代）。遗留：来源重命名无后端命令。

**阶段 5 之外补齐**：15% 小重叠硬指标系统测试 `cc_hardtest.py`（2026-09-27
全 PASS：20%/15% 平移、15% 镜像 内点 164-304 NCC≥0.999；压力项有效
≈10.8% 重叠缩放用例也过）——规格的 15%–20% 检出承诺兑现。

---

## 10. 性能与并行 as-built（2026-09-29，T29）

**GPU 铁律（事故换来的）**：torch CUDA 只允许主引擎进程持有——此前
`detect_whole` 把 `use_cuda` 随载荷传进 ProcessPoolExecutor 的 7 个子进程，
每个子进程各自 `import torch` + 建 CUDA 上下文 + 并发跑 40k×40k 分块
cdist（每块 ~640MB），多进程时间片互相践踏 + 显存峰值打爆，直接把 WDDM
驱动拖崩（重启级故障）。现架构：**池子负载一律 CPU**；主进程 GPU 调用经
`sd._GPU_LOCK` 串行 + `mem_get_info` 自适应分块步长 + 异常粘性回退 CPU
（同一次运行内设备一致，保确定性、绝不向调用方抛 CUDA 异常）。

分层并行（全部保持逐位确定性：无 RNG 计算才进线程池；RANSAC 只在
主线程串行或带逐作业种子复位的进程池内核里；保序聚合）：

| 层 | 机制 | 说明 |
|---|---|---|
| 抽图/掩膜/取证/门控 | 线程池（`cc_perf.map_lim`，[perf] threads，auto=min(8,cpu/2)） | cv2/numpy 释放 GIL、逐记录独立 |
| 图内 SIFT 9 连发 | 线程池（3 通道 × 3 变体） | 检测无 RNG，结果与串行逐位一致 |
| 图内 KNN+RANSAC | **双路径**：GPU=主进程 KNN（cdist+topk，载荷瘦身为匹配三元组）→ 池跑 `_ransac_kernel`；CPU=整段 `_match_kernel` 进池（KNN 是内存带宽型，单进程跑不满，等价旧形态） | 逐作业种子复位，与旧版逐位等价 |
| 图间终验 | 每对独立线程编排 + **per-image SIFT 缓存**（`cc_features.PairFeatureCache`，键=媒体路径 × 通道 × 变体 × 升采样，惰性检测、字节预算 LRU）+ 主进程 GPU KNN + 重启作业进池（`_pair_restart_kernel`） | 旧版每对终验重检测 B 侧 9 次（restarts×变体）+ KNN 3 次——拆出 `pair_detect`/`pair_matches` 后每图只做一次 |
| 库建库/检索 | 建库计算趟逐图并行（写入串行保 id/分片/sqlite 顺序）；检索候选分块并行、块边界按候选序做闸门与追加 | 与串行输出一致（超闸候选白算即弃，上限一块） |
| 像素缓存 | `cc_perf.PixelCache`（[perf] pixel_cache_mb，LRU） | 同一媒体 PNG 在掩膜/特征/图内/图间/库验证被反复解码（32MP 一次 ~1s），detect_whole 增 `preloaded` 参数直取 |

簇内复验并行（图内九通道组合、图间九通道 + 模糊阶梯 σ）为"并行计算、
按原顺序串行择优"——择优依赖随更新演进的分数，必须保序，语义与串行
版逐位一致。

**[perf] 配置节**（阈值外置同 §7）：workers（RANSAC 池，auto=min(12,cpu/2)）、
threads（auto=min(8,cpu/2)）、device（auto/cpu/cuda，CLI --device 优先）、
pixel_cache_mb=2048、feat_cache_mb=4096；config_snapshot 照录。

**基准（18 图子集，含 2×30MP；RTX 4080S / 28 核）**：旧代码 cross 阶段
1 小时未完成（30MP 对每对 6-20 分钟，全量预估小时级）；改造后 GPU 全程
**9 分 39 秒**（intra 5.1 分钟 / cross 4 分钟），纯 CPU 全程 29 分钟
（cross 最后一对 30MP×30MP 独占 ~15-20 分钟——cross 的 KNN 始终在主进程，
无 GPU 机器上此为已知短板，可选升级是把大对的 KNN 也派发进池）。

**T31 磁盘特征缓存 + 大对 KNN 池化（2026-10-08，"1+2"）**：
①`cc_diskcache.py`——内容寻址 npz 缓存（键 = 媒体文件字节 sha256 ×
kind × 参数摘要[含 cv2/numpy 版本与 CACHE_VER]），fkey 由引擎在 PNG
编码时顺手计算（cv2 编码确定性 → 重跑媒体副本逐字节相同 → 跨会话
命中；文件字节天然携带 alpha）。接入三处：mask 趟（keep+ratios+low_info）、
detect_whole 的 9 连发 SIFT（sift9）、PairFeatureCache 通道层（pairch，
ns 含 up）；库导入把 fkey 落进 source.json，检索侧查询/候选都接缓存。
语义红线：只缓存"同输入必同输出"的确定性产物，阈值判定/RANSAC/NCC
验证永不缓存。[perf] 新键：feat_disk_cache/disk_cache_mb=8192/cache_dir
（默认 ~/.copycatch/featcache）。实测：单张 32MP 调参重跑 25.8s→**14.5s**
（md5 与冷跑逐位一致）；库查询热跑 1.5s；同批全量重跑 4m06s→3m19s
（磁盘层只补"每图每通道首次检测"，跑内去重 T29 已做）。
②图间大对 KNN 池化：|A|·|B| ≥ 4e8 且无 GPU 时，每变体一个池作业
（`_pair_match_kernel`，多 worker 并行吃内存带宽——**一个作业装全部
变体会退化成单 worker 串行，实测踩过**）；`_pool_submit` 加 force 参数
（单作业也进池）。30MP×30MP 纯 CPU 大对：KNN 主进程串行 20min+ 未完
→ 池化后整对 similar_pair_multi **~10min**。GPU 路径不受影响（KNN 在
主进程 GPU）。

**T32 验证流程并行化（2026-10-09）**：detect_whole 验证段两阶段——阶段一
按簇并行（NCC/多通道复验/区域增长/渲染全程无 RNG、簇间互不依赖，结果与
串行逐位一致；双向 grow_region 也并行）；阶段二"拒绝簇分裂复验"是验证
流程唯一消耗主线程 RNG 的环节（其 RANSAC 无种子复位、依赖此前消耗序），
串行按簇序执行保 RNG 序列与旧版一致。记录改为返回值按簇序聚合（分裂
子簇集中排在主簇后，与旧版逐簇交错不同但内容一致——报告排序变化）。
取证阶段与图内/图间检测重叠执行（后台线程，全程无 RNG、证据文件互不相
交）。**实测（32MP 单图，GPU，对照实验）**：热跑 16.1s→**12.0s**（25%，
threads=1/8 同机对照）；全量 18 图与 T31 持平（批量瓶颈在 cross 池/
RANSAC）；260 条排序后与 T31 逐条一致，selftest 12、hardtest 3+压力、
两跑 md5 一致。经验：T30 裁剪后单次 correlation 只剩毫秒级，验证并行
的收益来自簇级聚合而非单次调用——线程数=1 的对照证明此段仍值 4s。

**T30 单图延迟二轮（2026-09-29，"识别一张图要很久"）**：无争抢剖析推翻
两个假设——掩膜仅 2.8s、RANSAC 池仅 1.9s（此前 16s/101s 是并发争抢假象），
单张 32MP 的真大头是**验证阶段 ~55s（每簇每通道组合一次全帧 32MP
warp+σ1 模糊+拉普拉斯）**与**互匹的 Python 逐行循环 ~14s**。修复：
①`structure_correlations`/`grow_region` 邻域裁剪——warp/模糊/拉普拉斯只算
多边形 bbox+16px 边距（掩膜先取整再减整数偏移，防 round(a-b) 的 .5 翻转；
裁剪栅格扫描序与全帧保序，掩膜/分位数/相关逐位等价，唯一差异是 warp
平移复合的插值 ulp，实测 ncc 第 4 位小数 1ulp、260 条中 1 条 rejected↔
candidate 边界翻转）；②`_cross_self_match` 向量化（cumsum 计位取过滤后
前 topk 候选 + 互惠矩阵；两陷阱：距离比较先升 f64 对齐逐行 float() 语义、
输出按 (行,候选位) lexsort 复原逐行序——RANSAC 对点序敏感；实数据 16
组逐位一致）；③detect_whole 加 progress 回调（GUI 单图长跑无反馈的观感
问题）。SIFT 线程结论：thr8×cv28 内部并行已最优（11.3s，cv1 反而 23s），
无需再调。**实测：单张 32MP（intra+forensic）90s→37s（两跑 md5 一致，
19 簇基线保持）；全量 18 图 GPU 9m39s→4m06s，260 条结果与 T29 等价
（verified 64 不变）。**跨设备（cpu↔cuda）边缘簇
可有 ±5 条漂移（KNN 数值序不同，历来接受）；同设备两跑 matches md5 一致。

**基线核对（2026-09-29 T29 重跑）**：图片1=19、图片2=13、图片3=1 与
git HEAD 逐位一致（图片2 的"12"是阶段 3 旧记录，T25-T28 落地后 HEAD
即 13；新旧代码对该图 23 条 intra 记录全等）。跨设备（cpu↔cuda）边缘簇
可有 ±5 条漂移（KNN 数值归约序不同，历来接受）；同设备两跑 matches
md5 一致（GPU 路径实测 260 条两次 md5 全等）。


**T34 / P0 落地（2026-10-19，性能与稳定性；验收 38/38 PASS）**：

- **取证重复段修复**：main() 中取证段曾因复制粘贴出现两份（1024–1038 /
  1085–1098），默认 modes 下每图 `forensic_analyze` 执行 2 次（第一份结果常被
  重绑定丢弃、第二份在检测后串行 join，且 flags 有竞态）。现只保留前置重叠
  版本、聚合段仅 join 一次：32MP 单图暖跑 11.32→9.71s / 15.64→13.11s
  （−14%~−16%），canonical matches/flags/assets 与改动前逐位一致，flags 竞态消除。
- **SIFT/cv2 内存自适应**（`cc_perf.memory_profile`）：ctypes 读物理/可用提交
  内存 → high/mid/low/tiny；high = 改动前行为（SIFT 8 线程、cv2 默认 28），
  mid = 4×8、low = 2×8、tiny = 2×4。引擎启动时装配 sift/verify/cv2 线程并写
  `stats.mem_profile`；`[perf] mem_profile/cv_threads` 可配，`CC_MEM_PROFILE` /
  `CC_SIFT_THREADS` / `CC_CV_THREADS` 可覆盖。32MP 并发 SIFT 峰值内存：
  8×28 档 34.4GB、4×8 档 24.4GB（SIFT +13% 时间）、2×8 档 12.2GB（+42%）；
  常驻场景下 cv2 线程按档位设置，并在 high 档 `cv2.setNumThreads(-1)` 复位默认，
  避免跨请求粘连。
- **常驻引擎 server（P0）**：`copycatch_server.py`（stdin/stdout JSON-lines：
  ready / 请求 / 带 id 进度 / result）+ `app/main.js` 集成。GUI 首次操作懒启动
  一个服务进程，之后每次操作只发一行 JSON 请求，不再每次 spawn/解包；进度行
  字段与旧协议一致；崩溃自动重启一次、连续失败/不可用回退旧 spawn；退出用
  `taskkill /PID <pid> /T /F` 收进程树；`COPYCATCH_NO_SERVER=1` 可禁用。实测
  （图片3 forensic/cpu）：ready 0.15s、请求 0.13–0.15s（直跑 python 冷启 0.32s，
  旧 onefile exe 每次约 1.9–2.3s）；onedir server ready 0.17–0.32s。
- **打包**：`dist/copycatch_engine.exe` 由当前源码重建（2026-10-19，112.1MB，
  含 T30–T34；旧构建 2026-09-28 为 FLANN 路径，1MP 15.9s → 新 12.5s）；新增
  `dist/copycatch_server.exe`（onefile）与 `dist_onedir/copycatch_server/`
  （282.6MiB，GUI 首选）；构建脚本 `copycatch_server.spec` /
  `copycatch_server_onedir.spec`，app/package.json 增 build-server /
  build-server-onedir。
- **P0 验收（38/38 PASS）**：32MP/1MP canonical matches+flags digests 与改动前
  逐位一致、同设备两跑一致；forensic 调用=1；强制 low 档 matches 不变；server
  与打包 smoke 全绿；18 图批量 260 条 matches 摘要与 T32b 基线一致（flags=18）；
  masktest 11/11、hardtest 3/3+压力项、selftest 面板/whole 全 PASS。

**T35 / P1 落地（2026-10-20，缓存与重复计算消除；验收 48/48 PASS）**：

- **KNN raw 磁盘缓存**（selfdup_detect.detect_whole GPU intra 路径）：kind=knn_match，
  键 = fkey × cache_ns（mask/SIFT 参数+cv2/numpy 版本）× 作业(na->nb,variant) ×
  min_dist/topk × torch 版本+GPU 名 × impl；实测 32MP 18 作业 KNN 2.400s→0.038s，
  SIFT 热缓存整跑 12.07→9.37s（−2.7s）；磁盘增量 ~5MB/32MP 图；只缓存 KNN 原始
  观测，RANSAC/NCC 仍现算；CPU 池路径与 simil 路径未改。
- **SIFT 关键点过滤 numpy 化**：cv2.KeyPoint_convert + float64 floor 索引 + 越界防护
  替换三处列表推导；32MP 9 作业过滤 0.17–0.28s→0.065s（2.6–4.3×），点/描述子逐位一致。
- **媒体解码复用**：extract_images 写 media PNG 后回填 PixelCache（ccp.put_pixels），
  forensic 显式走 ccp.pixels；32MP 解码 2→1 次、0.620→0.312s（−0.31s/张），
  pair 4 图 8→4 次；PixelCache 条目字节不变。
- **simil 模糊 σ 缓存**：similar_pair_multi 图对内按 σ 缓存 (bA,bB)（4/8/16 三档）；
  pair 用例 _blur GaussianBlur 12→6、0.361→0.101s（约 2–3% 墙钟）；32MP intra 的
  σ=1 内部模糊（236 次）不受影响；瞬时内存 +≤194MB，与改动前 3σ 并发峰值同量级。
- **P1 验收（48/48 PASS）**：P0 的 canonical digests 全部不变（32mp d356…、1mp 3c91…、
  pair 9b95…），同设备两跑一致；18 图批量 260 条 matches+flags 摘要与 T32b 基线一致；
  server/打包 smoke 全绿；masktest 11/11、hardtest 3/3+压力项、selftest 全 PASS。
  详见 perf_research/P1_ACCEPTANCE.md。

**T36 / P1 收尾（2026-10-20，CPU 缓存/库检索/输出体积/grow_region；最终验收 59/59 PASS）**：

- **CPU 路径 KNN 磁盘缓存**（selfdup_detect.detect_whole CPU 分支）：main 预查命中 →
  `_ransac_kernel` 小载荷（免描述子 pickle）；未命中 → `_match_kernel` 在 worker 内算完
  落盘（DiskFeatCache(root, 大 budget) 复用；键含 dev=cpu，与 GPU 条目隔离）。1MP CPU：
  首跑 11.55s（hits 2/misses 18）→ 二跑 **2.27s**（命中 18/18）；exe 热缓存 1MP
  3.47–3.61s（含 ~1.9s onefile 启动税）；digest 不变。
- **grow_region 位级等价优化**：全帧 findContours → 窗口画布 + 整数偏移回填；
  connectedComponents+isin 恒等化 → 直接 acc；argsort(argsort(x)) → 单次 argsort+逆置换。
  66/66 真实调用输出 np.array_equal；32MP 1.05×、1MP 1.42×（合计 1.07×）；积分图
  块门控在 32MP 反优化，已回退。
- **库检索投票向量化**：一维复合键 q*stride+imgid 的 np.unique/return_counts；投票核
  **2.33×**（ref 规模）/1.77×（2000 图 4 分片合成）；ref 查询 matches/candidates/assets
  digest 全不变（ann_ms 601→587，噪声内）。
- **candidate_pairs dHash 向量化**：np.bitwise_xor + np.bitwise_count，7 组等价用例逐位
  一致（集合+顺序）；**results.json 去 indent**：2,356,299→1,526,241B（−35.2%）、写盘
  61.4→23.0ms，GUI JSON.parse 兼容。
- **未采纳/转 P2**：验证段 0.5/0.65 门控（0.5 实测丢 1 verified/8 图；0.15 安全档收益
  噪声内且会改 rejected 行输出）；批量纯外并行（实测 1.09×，改流水线需 P2 设计）；
  RANSAC/NCC raw 缓存（待红线裁定）；SuperPoint+LightGlue（待立项）。
- **最终验收 59/59 PASS**：P0+P1 全量回归、CPU/GPU 缓存、库检索、打包、18 图批量 260 条
  matches digest 与 T32b 基线一致、masktest/hardtest/selftest 全绿。
  详见 perf_research/P1_COMPLETE_ACCEPTANCE.md。

**T37 / 图间路径复查与重构（2026-11-24，带真值评测驱动；图内逐位不变）**：

改动前先用 93 例带真值评测集（正 65 / 负 28，含平移/镜像/旋转 90°/缩放/JPEG/色调/
小图对/整图缩放裁剪/真实同源三对 + 合成与真实负样本）量化现状：**正样本只检出
13/65、负样本 0/28**。局部重复（同分辨率把一块内容贴进另一张图）12 例**全部漏检**
——几何找到了，但验证区是"源图四角经 M 映射"的整幅足迹，92–98% 是不重复内容，
NCC 被稀释到闸下。逐项改动与实测：

- **特征缓存键含升采样倍率**（`cc_features.PairFeatureCache.bundle`）：键原先只有
  媒体路径，前置门以 1× 建束后，双侧 <0.4MP 的小图对走 2×（T26/T27）时复用 1× 坐标
  特征——几何在 1× 系拟合、被拿到 2× 图上验证。带平移的小图对在图间与库检索实测
  NCC≈0 判 rejected；修后 verified（978 内点 / NCC 0.9999）。
- **逐通道检测串行化**（`_PairBundle.channel` 逐通道锁 + 双重检查）：原实现在锁外
  检测，12 图的图间阶段执行 65 次通道检测（只需 48 次）；修后 48 次、结果摘要逐位
  一致、该阶段墙钟 −14%（25.0→21.5s）。
- **投影退化闸**（`sd._degenerate_homography` + `_geometry_verify(flag_degenerate=)`）：
  极线穿过内点集或内点集上局部缩放比 >3 的单应共识只清除内点、不记录（同图内平凡簇
  的惯例）。噪声上塌缩的"扇形"单应把源图一大片点压进目标图一小块，目标关键点够密
  即成百上千"内点"而逐像素毫不相关：12 图 62 对抽出 512 簇、**505 个属此类**，基线
  65 条图间 rejected 里 64 条如此。图内 62 个 verified 簇无一退化（缩放比最大 1.82），
  真实跨图重复为 1.00。串行对照：62 对墙钟 91.8→62.2s，验证段 22.3→1.3s，真实记录
  逐位不变；18 图批量图间记录 69→14 条（假簇的 rejected 全部消失）。
- **图间验证区 = 内点凸包 + 逐级外扩**（`copycatch_engine._verify_cross_region`）：
  凸包只覆盖几何一致的内点所在。细长簇（印迹条带、窄条面板、旋转 90° 的条带）的凸包
  只有几十 px 宽、结构像素不足 300 下限，故沿凸包按 4/8/12/16/24/32px 逐级外扩取
  "第一个够证据的最小区域"（实测 translate_220_1：pad 8 → NCC 0.9997，pad 48 跌到
  0.81），全部外扩仍不足才回退整幅足迹（稀疏荧光裁剪的关键点只落在少数亮斑上）。
- **双向验证**：结构像素恒按"目标图"的拉普拉斯选取，分数因此不对称——目标图独有的
  覆盖物（标注框/文字）会抢占结构像素（图片1↔图片2：以缩小版为目标 0.71，以原分辨
  率为目标 0.97）。两个方向各验一次取优（择优沿用多通道复验的 +0.02 规则）。
- **频带匹配 + ±1px 错位搜索**：跨分辨率副本两侧清晰度不同，按基础频带下掩膜内的
  拉普拉斯能量判定哪侧更锐，把较锐一侧模糊到另一侧频带（σ 档 1.0/1.5/2.5 **封顶**，
  更宽即"低频布局相似"区间）；缩放≠1 时几何在低分辨率图上 0.3–0.5px 的定位误差到
  高分辨率图就是 1px，最后在最优频带上做 ±1px 错位搜索（零错位 NCC <0.45 不搜）。
  实现用新增的 `sd.correlation_grid`：源侧每通道只 warp 一次（各错位=栅格平移）、
  目标侧每通道每模糊档只做一次模糊+拉普拉斯，全部档位在固定顺序里取优（确定性）。
- **级联只在未过闸时加码**（过闸即停）：0/2 两级即改动前的全部行为——同分辨率同通道
  的直接副本完全走旧路径、不付额外代价。
- **删除 dHash 预筛**（`candidate_pairs`）：它以固定 128 二值化，暗底/亮底为主的图整串
  为 0（18 张基准图 6 张全零），153 对里 147 对通过阈值 24——既不省时间也不提供保护，
  而"整幅布局不同但共享一块内容"时反而可能挡真候选。`dhash` 字段保留为资产元数据
  （库的 source.json 存它、来源详情展示）。配置项 `dhash_thr`/`full_pair_cap` 随之删除。
- **删除零引用死代码**：`cc_features.local_for_pair`（及其唯一配置项
  `sift_pair_nfeatures`）、`sd.structure_ncc`、`ce._hamming`。
- **实测（93 例评测集）**：正样本 13/65 → **52/65**，负样本 **0/28 不变**；镜像
  （水平/垂直）0/3→3/3、旋转 90° 0/3→3/3、JPEG 重压缩 0/3→3/3、真实同源三对
  1/3→3/3、小图对 0/5→5/5。余下 13 例漏检经逐例诊断**全部是真匹配数不足**
  （1–12 个，低于 min_inliers=16），属检测能力的固有边界（改动前同样漏）。
- **回归**：图内路径**逐位不变**（32MP `d356c5023f6f7f9e` / 1MP `3c91e45de116b3e7`
  matches+flags 全等，退化闸只作用于图间）；18 图批量图内 191 条逐位一致；图间
  重标基线（pair `a206c5b1cccb2555`、库检索 matches `66c5bdd564c53c0b`、
  批量固化在 `perf_research/acceptance/batch_base/`）。
- **打包体积（同一轮审计 + spec 改动，未重建前为算术值）**：onedir 282.58 MiB 起，
  默认剔除 opencv 的 FFmpeg 视频 DLL（30.9 MiB）、`excludes` 掉 lxml/fontTools
  （8.8 MiB）、剔除 PIL 重型插件二进制（8.6 MiB）→ 约 236.5 MiB（−17%）；
  另设 `CC_SPEC_NO_FAISS=1` 可再省 64.5 MiB（库检索退 numpy 分块暴力，实测
  matches/candidates 摘要逐位一致）。

**图内同迁移簇合并（2026-12-28；图间/库路径不变）**：

需求：图内识别出的重复片区，如果物理上有重叠、而且迁移方向和距离一致，就合并
成一个簇。此前图内只有 ⑦ `_dedupe_clusters`（包围盒 IoU>0.6 且变换一致才去重，
在验证之前）和 `cross_reuse`（只给共享区域打徽标），同一复制操作被拆成多簇的
情况会一直留到报告里。新增 `sd.merge_shift_clusters`（ALGORITHM §3.8 ⑧d）：

- **作用点**：`detect_whole` 全部验证（含 ⑧c 分裂复验）之后、交叉总览之前，只读
  记录、无 RNG——上游 RNG 消耗序列与结果逐位不变。
- **规则**：verified 簇两两满足 ①源↔源、重复↔重复 多边形交集各 ≥5%×较小者面积，
  ②内点多的一方模型解释另一方匹配点中位残差 <6px（=2×RANSAC 容差，与 ⑦ 同口径）
  → 并查集成组。另一簇可按正向或反向对齐（自匹配的源/重复角色任意：图片2 的
  C26/C28 是同一对区域正反各报一次）。链式复制 A→B、B→C 只在交叉角色重叠，不并。
- **合并后记录**：主簇（内点最多）的矩阵/模型/NCC，内点求和，源/重复多边形 =
  成员栅格并集外轮廓，`merged_from` 记被并入成员明细；`ccm.make_intra_match` 把
  `merged_from` 带进 results.json，GUI 簇标签显示"合并×n"。配置 `[intra]`
  `merge_overlap`/`merge_resid_px`，CLI `--no-merge`。
- **实测**：图片1 19→17 verified（C6+C17 跨通道同位移、C21+C22），图片2 13→12
  （C26+C28），18 图批量图内 191→187、图间 13 条不变；关闭合并时两图摘要回到旧值
  （`d356c5023f6f7f9e` / `3c91e45de116b3e7`）。新基线 32MP `925740b37644ad1c`、
  1MP/CPU `ba5b5626ec8ece0d`（flags/assets 不变）。测试 `cc_mergetest.py` 35/35
  （记录级 24：同向/反向/平手/阈值边界/传递成组/升采样容差折算/镜像；端到端 11：
  关 `_dedupe_clusters` 模拟跨通道碎片 36→2 簇、不同位移不串并、确定性、面积守恒）。

---

**AI 生成鉴定（2026-12-28；取证层新增三个模块，图间/库路径不变）**：

需求：识别 AI 生成图与主流文生图的内置标识/水印 ID，最好裁剪变换后还能认出。
约束（用户定）：完全离线；像素鉴定只搭接口和评测脚本、不绑定模型；打包 +50 MiB 以内；
海外主流 / 国内主流 / SD·FLUX 系都要。算法细节见 ALGORITHM §12，这里只记落点。

- **模块**：`cc_forensic_ids.py`（容器扫描 + EXIF 最小 TIFF 解析 + C2PA 验签 +
  国标 AIGC 标签 + 参数块 + 生成器名表；除 c2pa 外无依赖）、`cc_forensic_wm.py`
  （SDXL 48 位隐形水印，纯 numpy/OpenCV，抗裁剪搜索）、`cc_forensic_ai.py`
  （ONNX 可插拔后端，`models/<名>/manifest.json`）、`cc_aigc_eval.py`（评测）。
- **引擎**：`forensic_analyze(rec, outdir, model_dir, fcfg)` 加第 4 参 `[forensic]`
  配置；`_metadata_flags` 退役（Pillow 只读 JPEG IFD0 + 4KB XMP 正则）→
  `_identity_flags` 读原始字节。`extract_images` 给记录挂私有 `raw_ref`（zip 成员 /
  PDF xref 流 / 旧版 Office 字节区间），`read_raw()` 按需回读——文档内嵌图首次能查
  凭证（PyMuPDF `insert_image(stream=jpeg)` 与 Word 都保留原 JPEG 字节与 XMP，
  实测 aigc_label 可检出）。`run_ai_model` 改为委托 `cfa.run_pixel_model`。
  顺手修了媒体副本命名的正则 bug（raw 串里 `[^\w…]` 把字母数字全剥掉，副本名成了
  `__000__._.png`；只影响文件名，不影响摘要/缓存键）。
- **离线**：c2pa SDK 默认 `verify.remote_manifest_fetch=true`——有远程清单引用就会
  联网。Context 设置 `remote_manifest_fetch=false, ocsp_fetch=false,
  core.allowed_network_hosts=[]`，进程级单例、Rust 侧线程安全（8 线程共用实测 OK）。
- **离线代价/边界**（都写进了 GUI 标签与 README）：C2PA/国标标签/参数块是元数据，
  裁剪重存会丢；SDXL 水印抗任意像素偏移的裁剪（奇数偏移要把 Haar 配对从奇数位
  开始——第一版漏了，评测脚本 crop50 落在奇数起点一跑就露馅），抗不了任意比例
  缩放与 JPEG 4:2:0；SynthID/厂商私有水印检测器不开放，不覆盖；像素模型只作线索。
- **打包**：三个 spec 加 `collect_dynamic_libs('c2pa')`（DLL 25 MB 按 `c2pa/libs`
  收集，`c2pa/lib.py` 按 `__file__` 旁找得到；Python 层只用标准库，cryptography/
  requests/certifi 不进包），`CC_SPEC_ORT=1` 才带 onnxruntime（惰性 import 也必须显式进
  excludes，否则三个包各多 36 MB）。onefile 引擎 90.4→99.9 MB（+9.5 MB，c2pa_c.dll
  24.4 MiB 压缩后），onedir 服务端 240→264 MiB（DLL 不压缩）；exe 跑 C2PA/水印/国标标签与
  python 结论一致（含自定义信任锚下的受信验签）。
- **测试与基线**：`cc_forensictest.py` 80/80（acceptance --suites 已接）；32MP flags
  摘要 `a3e80c74a9055308` → `7b20cab246124782`（flag 内容不变，记录多 ai_verdict），
  matches 不变；acceptance `--packaging` 新增两项：exe 32MP 取证摘要 == python 基线、
  现场签名样图（受信 C2PA + SDXL 水印）exe flags 摘要 == python。

**数据核查（2026-12-28；Excel 数值痕迹，新增一个模块）**：
- 模块 `cc_excel_forensics.py`（标准库 `zipfile` + XML + numpy；**不引入 openpyxl / scipy**，
  卡方上尾用自实现不完全伽马）；设计文档 `docs/数据核查设计.md`（含 §12 落地差异表）。
- 口径：**只查"偏移参数"**（一组数据在另一组基础上整体加/减固定常数，或沿行/列按固定步长漂移）
  与随机数/末位/精度痕迹；**不检测数据之间的计算关系**（加减派生、仿射、三元组、差值等差
  已按用户要求删除）。结论是痕迹，不是造假判定。
- 五层：L1 公式（随机函数/公式概览/偏移公式/缓存值不符/链断点/合计不符）、L2 偏移参数
  （列常量偏移、完全重复列、整行平移）、L3 序列后缀（等差漂移、近等差、同后缀、同后缀+整步、
  跨列小数尾数一致）、L4 分布精度（末位集中、末位过匀、精度画像、物理常识精度、随机弱指纹）、
  L5 结构元数据（跨 sheet 重复序列、工作簿元数据）。置信四级：强证据/中置信/弱线索/info。
- 接入：`--modes` 默认已含 `excel`（只对 xlsx/xlsm/csv 生效，无表格时零开销、不写段）；结果写
  `results.json` 的 `excel_checks` 段，**不动** `assets`/`matches`/`flags`——现有 32MP/1MP 基线摘要不变。
- UI：两份渲染器同步新增"数据核查"页签 + 顶部复选框（默认勾选）+ 侧边栏列出被核查表格
  （xlsx 无内嵌图时不进 assets）；设置页新增"数据核查默认值"区块（关系/统计最小样本、漂移最小点数、
  每类最多输出、纳入 .csv，持久化 `localStorage.cc_defaults`），运行时经主进程/Tauri 转成
  `--excel-min-relation/-min-stats/-min-drift/-max-findings/--excel-csv`（优先级：界面 > 配置文件 > 内置默认）。
- 配置 `[excel]` 节（`plausibility_rules` 用字符串编码，兼容 `write_template`）；**并修掉既有缺陷**：
  `run-detection`/`run-db-op` 原先不传 `--config`（设置页改的阈值全部不生效），现在渲染层带路径、
  主进程/Tauri 做存在性校验后转 `--config`。
- 测试 `cc_exceltest.py` 54 项（已进 `acceptance --suites`，负样本要求零强证据、零中置信）；
  `acceptance --packaging` 新增 exe 与 python 的 `excel_checks` 逐位一致检查。

---

### 6.4 Tauri 2 壳在 Windows 落地（2026-12-29，Phase 1）

- 目标：一套壳跨双平台。Windows 从 Electron 44 切到 Tauri 2，Electron 壳保留作回退。
- **功能全量对齐**：15 个命令 + 引擎进程管理（server / 单次 spawn 两条路径）已在
  Windows 跑通；实测与 Electron **同输入逐位一致**（32MP `925740b37644ad1c` /
  `7b20cab246124782`，1MP `ba5b5626ec8ece0d` / `4f53cda18c2baa0c`）。
- Windows 专属实现：`tauri.windows.conf.json` 置空 conf 窗口 + Rust 按 settings 动态建窗
  （`transparent` 只能创建时决定，设置页开关因此真实生效）；Electron 设置迁移；
  media 协议走 `http://media.localhost/` 并修掉"解码后再截断 `?`/`#`"的路径误裁；
  `platform` 由 UA 推导、`xlsm` 过滤器、`open_path` 目录/文件分流、`taskkill` 无窗口、
  并发拒绝返回 `{ok:false}`、标题栏双击最大化（桥内监听）、`capabilities/default.json`。
- **验收**：`python _bench/tauri_e2e_verify.py`（真实窗口 + 注入检测 + 基线逐位比对 +
  命令冒烟含 media 真往返 / window-state 事件 / progress 计数）。
- **透明磨砂截屏链（Phase 2，同日落地）**：`app-tauri/src/backdrop.rs`（`#[cfg(windows)]`）
  1:1 移植 `app/main.js` 的 capture/move/refresh 三通道：GDI `BitBlt`+`GetDIBits` 截屏 +
  `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`（截前设、70ms、截后恢复）；
  几何全用物理像素自算（`EnumDisplaySettingsW` + `GetClientRect`/`ClientToScreen`，
  **不碰 DIP**）；节流三件套（互斥 + 1200ms 冷却 + 拖动静默门 800ms 单线程 debounce）；
  合成事件按边界真实变化过滤；无 focus 触发器；失败一律返回 null 走实底降级。
  **实测不需要 DXGI/WGC**：排除/不排除两次抓图做窗口区域差分，排除路径窗口区是桌面
  （均值 RGB 236/239/239、近黑 0%），无黑块。4K@200% 真机：窗口物理 440,86 / 2960×1880，
  `appliedCss.x = (capX−winX)/dpr = −760`；空闲 7s 仅 1 次截屏（init）。
  排障：`COPYCATCH_BACKDROP_DEBUG`（meta/jpg/log.jsonl）+ `COPYCATCH_BACKDROP_NO_EXCLUDE` 对照开关。
- **打包与切换（Phase 3，同日落地）**：
  - Windows 安装包改用 Tauri 产物：`installer/build_installer.ps1` 的 staging 源从 Electron dist
    换成 `app-tauri/target/release/copycatch.exe`（3.5 MiB），引擎与 exe **同级**
    （`dist\` / `dist_onedir\`，命中 Rust `search_roots()` 的 exe 目录分支）；去掉 Chromium locales
    精简与 koffi；`CopyCatch.iss` 加 **WebView2 运行时检测**（`[Code]` 的 `InitializeSetup`——
    本版 Inno Setup 6 是**返回 Boolean 的函数**，返回 False 即中止）。
    产物 `dist_installer/CopyCatch-Setup-1.0.0-x64.exe` **150.8 MiB**（staging 362 MiB，
    主体是引擎 onedir 264 + onefile 95；壳本身 3.5 MiB）。
  - 冒烟改造：Tauri 壳无 CDP，`installer/test_installer.ps1` 改用壳自带 E2E 钩子
    （`COPYCATCH_E2E` 系列环境变量），实测 **16/16 PASS**（安装 → 文件校验 → 已安装 GUI 跑
    `intra,forensic` 真实检测 → `platform=win32`/dpr=2/**磨砂 backdrop-ready**/命令冒烟无错 →
    无残留进程 → 静默卸载清空）。
  - 默认入口切到 Tauri；Electron 壳（`app/`）保留作回退，不再进安装包。
  - **macOS 包已在 Mac 构建机重建**（`.app` 222 MB / `.dmg` 96 MB）：含本轮 Rust 透传
    （`--config` / `--excel-*`）与引擎改动（数据核查、默认模式含 excel、`[excel]` 配置节）；
    Mac 引擎冒烟（onedir server 协议）`ok:true`、modes 快照含 excel；`cc_exceltest.py` 52/52
    （openpyxl 未装，2 项跳过）。三个 spec 已加 **c2pa 守卫**（未安装时跳过动态库收集而不是打包失败）。

## 11. 已知环境约束（实现期注意）

- torch 升级/重装前必须先退出 GUI（spawn 中的引擎进程会锁文件）。
- lightglue 只能本地 tarball 安装；torch hub 缓存文件名规则特殊
  （superpoint/lightglue 权重已在 `~/.cache/torch/hub/checkpoints/`）。
- cv2 5.0：`estimateAffinePartial2D` 不支持 USAC_MAGSAC（T4）；`putText`
  描边与填充必须同 thickness（T5）。
- GitHub 访问不稳，依赖优先本地缓存。
- Windows spawn：任何会被进程池 worker 导入的脚本必须有
  `if __name__ == "__main__":` 守卫（缺守卫时 worker 重复执行主脚本，
  32MP 载荷 ×12 worker 直接内存打爆——2026-09-29 实测连累并发中的
  基准进程 OOM）。
