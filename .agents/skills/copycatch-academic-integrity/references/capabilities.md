# 能力与判定语义

引擎是 CopyCatch（`copycatch_engine.py`），桥只做定位/调用/出报告。四类能力对应
`--modes` 的四个值，默认全开。

## 1. 图内重复（`intra`）

单张图内部找"同源重复"：两个面板截自同一张原图，或一块区域被复制/缩放/镜像/调色后贴到别处。
整图自匹配（免分割），自动避开底色、透明区、文字标签；多簇逐个验证；同迁移簇会合并。

- 产出：`matches[]` 中 `kind="intra"`，`side_a`/`side_b` 指向同一 `asset_id`。
- 每簇带 `cluster`、`channel`（如 `B->B`）、`merged_from`（被合并进来的簇）。
- 无头模式不渲染叠加图；桥在源码模式下会用 `selfdup_detect.py --viz-only` 重绘
  `整图交叉重复总览.png`（只新增 PNG，不改 `results.json`）。

## 2. 图间相似（`simil`）

同一文件内与跨文件的两两比对：先候选（内容哈希逐字节相同 + 全对特征），再终验
（多簇、四通道组合、双闸、模糊复验封顶 candidate、区域增长）。

- 产出：`kind="cross"`；逐字节相同的条目 `transform_type="identity"`、`model="sha256"`，
  那是**身份**不是相似性结论。
- 需要 ≥2 张图；单图输入时该模式不出结果。

## 3. 取证（`forensic`）

单图标记，独立于匹配结果。每图一个 `ai_verdict`：

| level | 徽标 | 含义 |
|---|---|---|
| `confirmed` | 已确认 | 可信签名的 C2PA 凭证声明 AI 生成 |
| `declared` | 自带标识 | 国标 AIGC 标识 Label 1 / 明确声明 |
| `likely` | 疑似 | Label 2 等较强声明 |
| `suspect` | 可疑 | 弱声明或参数块线索 |
| `none` | 无标识 | 没有标识层证据（**不能反证**） |

`flags[].type` 全清单：

- 启发式：`ela_anomaly`、`noise_inconsistency`、`ai_freq_suspect`、`jpeg_recompress`
  （前两者带证据图 `evidence/*.png`）
- C2PA：`c2pa_valid`、`c2pa_camera`（真实拍摄）、`c2pa_tampered`（签名后被改）、`c2pa_manifest`
- 国标 AIGC：`aigc_label`（带 `label`/`content_producer`/`produce_id` 等）
- 出图参数与标签：`gen_params`、`ai_generated_tag`、`ps_edit_tag`、`metadata_stripped`
- 水印：`sdxl_watermark`（带 `payload`/`ber`/`nbits`/`mode`/`blocks`）
- 像素模型：`ai_model`（需自备 `models/<名>/manifest.json` + `.onnx`；未放置时该层不参与）

`suspicious` 是启发式/模型/徽标的汇总布尔；图片解码失败时该键缺失（桥标 `decode_failed`）。

## 4. 数据核查（`excel`）

对 xlsx/xlsm（`.csv` 需 `--excel-csv`）做数值痕迹检测，写 `excel_checks` 段。

级别：**强证据 / 中置信 / 弱线索 / info**。finding `type` 实测清单：

- 公式层：`rand_formula`、`formula_overview`、`offset_formula`、`formula_cache_mismatch`、
  `total_mismatch`、`formula_no_cache`、`formula_chain_break`
- 结构层：`col_duplicate`、`col_offset`、`row_duplicate`、`row_offset`
- 偏移/后缀层：`arith_drift`、`near_arith`、`suffix_match`、`suffix_step_shift`、`col_frac_match`
- 分布与精度层：`digit_preference`、`rng_fingerprint`、`precision_inconsistent`、
  `precision_unrounded`、`precision_group_mismatch`、`precision_implausible`
- 复用与元数据：`seq_reuse`、`workbook_meta`

**口径**：只查**偏移参数**（整体加减常数 / 固定步长漂移）+ 随机数/末位/精度痕迹；
**明确不检测数据之间的计算关系**（加减派生、仿射、三元组、差值等差）。

## 判定三态（唯一实现 `cc_model.dual_gate`）

| level | 条件 |
|---|---|
| `verified` | Pearson NCC ≥ `ncc_thr`；或 秩相关 ≥ `ncc_thr`+`rank_offset` 且 Pearson ≥ 0.5；或内容哈希逐字节身份 |
| `candidate` | 未过双闸，但几何一致且像素相关中等（Pearson ≥ 0.45 或 rank ≥ 0.5） |
| `rejected` | 相关不足；或结构像素不足（证据下限按图幅分档：≥0.4MP 为 300px，小图 120px） |

默认阈值：`ncc_thr=0.8`、`rank_offset=0.05`、`min_inliers=16`（可用 `--ncc-thr` /
`--min-inliers` / `--config` 改；**阈值只参与判定，不改写原始分数**）。
图内簇合并：`[intra] merge_overlap=0.05`、`merge_resid_px=6.0`。

## 特征库（`--db`）

| 操作 | 桥命令 | 读写 |
|---|---|---|
| 入库 | `library import --path … --source-name … --confirm` | **写** |
| 列来源 | `library sources` | 读 |
| 来源详情 | `library detail --source-id …` | 读 |
| 删来源 | `library remove --source-id … --confirm` | **写** |
| 一致性校验 | `library verify` | 读 |
| 以图查重 | `query --image … [--top-k N]` | 读 |

检索返回两层：`candidates[]`（ANN 粗扫，`votes`/`score`，**不构成结论**）与
`matches[]`（终验，与实时检测同一套闸）。库命中侧 `side_b` 内联资产摘要；
`self_hit=true` 表示查询图本身就在库里。粗扫候选层强制 `candidate` 并给中文理由。

## 支持格式

- 图片：jpg / jpeg / png / webp / gif（首帧）/ bmp / tif / tiff / jfif
- 文档（自动抽内嵌图）：docx / pptx / xlsx / xlsm（zip 媒体流）、pdf（PyMuPDF）、
  doc / ppt / xls（二进制流签名扫描，尽力抽取）
- 数据核查：xlsx / xlsm（`.csv` 可选）

## 常用配置节（TOML）

`[verify]` 判定阈值 · `[intra]` 簇合并 · `[features]` 特征 · `[candidates]` top_k ·
`[db]` 库检索 · `[mask]` 自然图像掩膜 · `[forensic]` 取证开关（含 `c2pa_trust_pem`、
`pixel_model`）· `[excel]` 数据核查阈值与语义白名单 · `[perf]` 线程/设备/缓存。
生成带注释模板：`python copycatch_engine.py --outdir <目录> --write-config <路径>`。
