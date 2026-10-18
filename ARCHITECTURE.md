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
  asset_id, flags[]  # {type, confidence, detail, evidence_path}
  suspicious         # 汇总布尔
```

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

---

## 7. 配置外置（阈值全部离开代码）

单一配置文件（TOML/JSON），分节：

```
[mask]      笔画宽度阈值、直线长度阈、网格/条带判据、low_info_thr
[features]  SIFT 参数、每通道入库上限、通道数、镜像变体开关
[candidates] dHash 海明阈、COS_THR、MIN_VOTES、full_pair_cap、top_k
[verify]    min_inliers、ncc_thr、rank 偏移、reproj、展布阈值、结构像素下限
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

---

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
