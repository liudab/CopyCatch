# 报告与摘要格式

一次运行产出（都在 `--outdir` 下，路径都是绝对路径）：

```
<outdir>/
  results.json          引擎产物（桥只读；完整数据，含多边形坐标与全部原始分数）
  report.md             人可读核查报告 —— 主交付
  agent_summary.json    面向 agent 的精简摘要
  engine.log            引擎 stdout+stderr（stdout 会被 print 污染，不要解析）
  media/ evidence/ intra/   证据图、图内 report.json、叠加总览
```

## report.md 章节

1. **概要**：模式、输入、检测模式、设备、判定阈值（`ncc_thr`/`rank_offset`/`min_inliers`）、
   配置文件、源文件数/图片数/低信息图数、判定统计、取证标记数、数据核查计数、内存档位、缓存命中。
2. **需人工复核的发现**：`2.1 已验证（verified）` 与 `2.2 候选（candidate）` 分列，`2.3 未过闸` 只给计数与分布。
   每条给：编号 `result_id`、类型（图内重复/图间相似/特征库命中）、两侧位置（文件名 + 页码/内嵌件名）、
   判定与理由、变换类型（含 model/variant）、证据量（内点/NCC/秩相关/votes）、重叠比例、附加（簇/通道/
   验证路径/合并来源）、**证据文件绝对路径**（缺失会标注）。
3. **取证标记**：按图片分组，`ai_verdict` 徽标 + `suspicious` + 生成器/标识 ID/判定依据/像素模型，
   再列每条 flag（类型/置信/说明/证据图/附加字段）。
4. **数据核查**：按文件列工作表与痕迹（级别/类型/范围/说明），末尾重申口径。
5. **局限与口径**（固定章节，10 条，不可省）。
6. **复核建议**：按本次结果生成的下一步人工动作。
7. **附录**：`results.json`/报告/摘要路径、生效配置节选、证据文件清单。

库模式（`library-search` 等）中段换成：粗扫候选表 → 终验命中 →（来源列表/详情/入库/删除/校验结果）。

## agent_summary.json 字段

| 字段 | 说明 |
|---|---|
| `schema` | `copycatch-agent-summary/1` |
| `mode` | `session` / `library-search` / `library-build` / `library-sources` / `library-source-detail` / `library-remove` / `library-verify` / `write-config` |
| `input` / `results_path` / `report_path` / `summary_path` | 运行上下文（绝对路径） |
| `engine` | 引擎指纹：`kind`（exe/py）、`path`、`source`、`size`、`mtime`、`python`、`seconds` |
| `thresholds` | `ncc_thr`/`rank_offset`/`min_inliers`/`modes`/`device`/`config_file` + `intra`/`forensic`/`excel` 节选 |
| `stats` | `sources`/`images`/`low_info`/`intra_images_with_dup`/`intra_clusters`/`total`/`verified`/`candidate`/`rejected`/`exact`/`forensic_flagged`/检索耗时等 |
| `findings[]` | **只含 verified + candidate**。每条：`id`/`kind`/`level`/`reason`/`a`/`b`（各含 `asset_id`/`name`/`file`/`page`/`media_name`/`media_path`/`sha256`）/`same_asset`/`same_file`/`self_hit`/`transform`/`model`/`variant`/`inliers`/`ncc`/`rank_ncc`/`votes`/`global_score`/`overlap_frac_a`/`overlap_frac_b`/`region_grown`/`cluster`/`channel`/`merged_from`/`verify_path`/`exact_identity`/`evidence[]` |
| `rejected_count` | 未过闸条数（不逐条给，省 token） |
| `forensic[]` | 每图：`asset_id`/`name`/`verdict`/`generator`/`ids`/`basis`/`suspicious`/`decode_failed`/`ai_model`/`flags[]`（`type`/`confidence`/`detail`/`evidence`/`extra`） |
| `excel` | `summary`（强证据/中置信/弱线索/info）+ 每文件 `findings[]`（`type`/`level`/`cells`/`detail`/`evidence`） |
| `candidates` / `sources` / `detail` | 库模式附加段 |
| `evidence_files[]` | 全部证据文件绝对路径 |
| `views` / `log_path` | 桥侧补充：叠加图重绘结果、引擎日志路径 |
| `limits[]` / `next_steps[]` | 固定口径声明、复核建议 |

## 读法建议

- 先看 `stats`（有没有东西）与 `findings[].level` 分布，再看 `forensic[].verdict` 与 `excel.summary`。
- 要给人看就打开 `report.md`（已经排好版、可直接转发），不要自己重排 JSON。
- 需要多边形坐标、全部匹配点样本或完整配置快照时，读 `results.json`（`regions.poly_a/poly_b`、
  `evidence.matches_sample`、`config_snapshot`）。
- `exact_identity=true` 是逐字节相同（内容哈希身份）；`self_hit=true` 是库自命中——两者都不要
  当成"外部重复"。
- 原始分数（`ncc`/`rank_ncc`/`votes`/`inliers`）永不被阈值改写；阈值只出现在 `reason` 里。
