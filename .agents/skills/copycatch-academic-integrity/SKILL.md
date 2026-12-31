---
name: copycatch-academic-integrity
description: 用 CopyCatch 核查学术造假/学术不端线索——论文图片查重（图内重复、图间同源、特征库以图查重）、AI 生成与编辑取证（C2PA/国标 AIGC 标识、SDXL 水印、ELA/噪声痕迹）、Excel 数据核查（偏移参数、随机数、末位与精度痕迹）。只要用户提到论文/稿件/实验图/拼图重复、同一视野、镜像翻转、PS 痕迹、是不是 AI 生成、图表数据像不像编的、投稿前自查、撤稿核查、学术不端，就用它——即使没说"查重"或"CopyCatch"。全程离线，只产出证据与痕迹，不下造假结论。
---

# CopyCatch 学术核查

用 CopyCatch 引擎核查学术图片与数据的可疑痕迹，产出**人可读报告**（主交付）加一份精简摘要。
全程离线，不上传任何文件。

**三条硬规则，先记住：**

1. 只提供**证据与痕迹**，**不下"造假/学术不端"结论**——那是作者、期刊、机构的流程。
2. `candidate` 必须人工复核；**未检出不等于证明无误**。
3. 报告里的路径都是绝对路径，对外转发前提醒用户脱敏。

## 何时用

- 论文/稿件/预印本的**图片查重**：图内重复（同一张图里两处区域同源）、多面板拼图同源、跨图同源、镜像/缩放/调色后贴入。
- **AI 生成与编辑取证**：C2PA 内容凭证、国标 GB 45438 AIGC 隐式标识、A1111/ComfyUI 参数块、SDXL 隐形水印、ELA/噪声/频域/JPEG 重压缩痕迹。
- **Excel 数据核查**：偏移参数（一组数据在另一组基础上整体加减常数或固定步长漂移）、随机数/公式套用、末位与精度痕迹。
- **特征库以图查重**：拿一张图（整图或局部裁剪）去库里找同源。

不适用：非学术场景的通用图片相似度、文本查重、PDF 文字比对、统计重算。

## 准备：一键 setup（推荐先跑）

```bash
python "<skill目录>/scripts/setup.py" --dry-run   # 先预览要改什么
python "<skill目录>/scripts/setup.py"             # 引擎 + mcp 包 + MCP 注册 + 自检
```

`setup.py` 会：① 探测引擎（已有就跳过）② 缺引擎时自动获取（`--from <路径或 URL>` /
`COPYCATCH_DOWNLOAD_URL` / `~/.copycatch/agent.json` 的 `download_url` / `~/Downloads` 里的
`copycatch*.zip|exe`），**下载后校验 sha256** ③ 装到 `~/.copycatch/runtime/` 并写
`~/.copycatch/agent.json` ④ 缺 `mcp` 包就 `pip install mcp`（`--no-pip` 关闭）⑤ 把 MCP server
注册进本机已装的 agent（zcode / claude / opencode；codex 格式未核实，需 `--agents codex`
显式点名）⑥ 自检：桥 `doctor` + `copycatch_mcp.py --selftest` + 一次真实 MCP 握手。

常用开关：`--agents none`（不写任何配置）、`--no-register`、`--remove-mcp`（摘掉我们注册的条目）、
`--scope workspace`、`--config-path zcode=<路径>`（改写位置）。所有写动作都先备份、幂等。

如果用户不想自动装东西，就退回手动：`doctor` 看现状 → 按 [references/troubleshooting.md](references/troubleshooting.md)
的定位顺序装/指定引擎。

## 准备：先自检

```bash
python "<skill目录>/scripts/cc_agent.py" doctor
```

`doctor` 会报出引擎位置、Python、可选依赖。**退出码 4 = 找不到引擎**：不要硬跑，先用上面的
`setup.py`（或把 `doctor` 输出里的安装指引转给用户）。

## 主流程

```bash
# 1) 跑一次（路径给绝对路径；--json 让 stdout 变成结构化摘要）
python "<skill目录>/scripts/cc_agent.py" analyze \
    --input "<绝对路径：图片/文档/目录>" --json

# 2) 读报告（人可读，主交付）
#    摘要里的 report_path 指向 <outdir>/report.md
```

常用参数：`--modes intra,simil,forensic,excel`（默认全开）、`--device cpu`（默认，别改成
auto——GPU/CPU 在压线边界簇上结果可能不同）、`--outdir <绝对目录>`（缺省临时目录）、
`--ncc-thr` / `--min-inliers`（改判定不改原始分数）、`--config <toml>`、`--timeout`（默认 3600s）。

**交给用户时至少给三样**：① 一句话结论（多少条 verified / candidate / 取证徽标 / 数据核查痕迹）；
② `report.md` 的路径（并说明这是可直接转发的报告）；③ 需要人工复核的具体条目与证据图路径。
不要只甩 JSON。

## 特征库

```bash
python "<skill目录>/scripts/cc_agent.py" query --db "<库目录>" --image "<查询图>" --json
python "<skill目录>/scripts/cc_agent.py" library --db "<库目录>" sources
python "<skill目录>/scripts/cc_agent.py" library --db "<库目录>" import --path "<文件或目录>" --source-name "<名称>" --confirm
```

`import` 与 `remove` **会写磁盘**。执行前必须先向用户确认目标库目录与来源名称，拿到同意再加
`--confirm`；不要替用户决定建库位置。

## 怎么解读结果

- **三态判定**：`verified` = 像素级双闸通过（强，但仍需人工看图确认）；`candidate` = 几何一致
  但像素相关中等，**优先人工复核**，可能是重渲染/缩放/通道差异的真实副本；`rejected` = 未过闸
  （报告只给计数）。
- **逐字节相同**（`transform=identity`）是内容哈希身份，不是"相似性结论"；库检索里的
  **库自命中**说明查询图本身就在库里，别当成外部重复。
- **取证徽标** `ai_verdict.level`：`confirmed` 已确认 / `declared` 自带标识 / `likely` 疑似 /
  `suspect` 可疑 / `none` 无标识。`none` **不能**反证不是 AI 生成（裁剪重存会丢标识）。
- **数据核查级别**：强证据 / 中置信 / 弱线索 / info——都是痕迹，不是造假判定；口径只查偏移参数，
  **不查数据之间的计算关系**。
- 低信息图（图表/纯文本）会被跳过局部自匹配，报告里会写明数量。

字段细节见 [references/capabilities.md](references/capabilities.md)；
报告结构与摘要字段见 [references/report-format.md](references/report-format.md)。

## 必须遵守的口径

- 不说"这是造假""图片是伪造的""数据是编的"。说"检出同源重复区域，需人工复核""发现偏移参数痕迹"。
- 不把 `candidate` 说成结论，也不因为只有 candidate 就说"没问题"。
- 不承诺"逐位可复现"跨设备——只说同设备同路径重复运行一致。
- 不联网、不上传；不要把用户的图片/表格贴到外部服务。
- 报告含绝对路径与文件哈希，提醒用户对外分发前脱敏。

完整边界见 [references/limits-and-ethics.md](references/limits-and-ethics.md)。

## 失败处置

| 退出码 | 含义 | 怎么办 |
|---|---|---|
| 0 | 成功（有无发现都是 0） | 读 `report_path` |
| 2 | 用法错误 | 修参数；写操作补 `--confirm` |
| 3 | 输入不存在/格式不支持 | 核对路径与格式 |
| 4 | 找不到引擎 | 转达 `doctor` 的安装指引 |
| 5 | 引擎失败或超时 | 看 `<outdir>/engine.log` 尾部；库检索崩溃见 troubleshooting 的已知缺陷 |
| 6 | `results.json` 缺失或不可解析 | 看 `engine.log` |
| 7 | 报告生成失败 | 用 `report --results <json>` 单独重生成 |

不要因为一次失败就改阈值重跑掩盖问题；先把日志尾部给用户。

## MCP（可选）

skill 自带 `scripts/copycatch_mcp.py`（与仓库根同名文件逐字节一致）。`setup.py` 已把它注册进
本机 agent；宿主支持 MCP 时可直接用工具 `copycatch_analyze` / `copycatch_query_library` /
`copycatch_library` / `copycatch_report` / `copycatch_doctor`，行为与脚本一致（同一套桥）。
没注册就用脚本，两者不要混着改参数。

## 参考文件

- [references/capabilities.md](references/capabilities.md) — 四类能力、判定语义、字段含义、支持格式
- [references/report-format.md](references/report-format.md) — `report.md` 章节与 `agent_summary.json` 字段
- [references/limits-and-ethics.md](references/limits-and-ethics.md) — 口径、边界、不能说的话
- [references/troubleshooting.md](references/troubleshooting.md) — 安装/定位引擎、退出码、已知缺陷

脚本说明：`scripts/cc_agent.py`、`scripts/cc_report.py`、`scripts/copycatch_mcp.py` 是仓库
（`agent/` 与根目录）同名文件的**逐字节副本**（`python agent/sync_skill.py --check` 校验），
只用标准库；`scripts/setup.py` 与 `scripts/install_skill.py` 是 skill 自带的。**不要在 skill 副本里直接改**。
