# CopyCatch agent 接入（CLI 桥 + MCP）

给 coding agent / 脚本用的稳定入口。**只做三件事**：定位引擎 → 跑一次 → 把
`results.json` 变成人可读报告与精简摘要。检测逻辑、阈值、判定全部仍在引擎里，
桥不碰。

| 文件 | 作用 | 依赖 |
|---|---|---|
| `agent/cc_agent.py` | 桥：子命令、引擎发现、超时/日志、退出码 | 仅标准库 |
| `agent/cc_report.py` | `results.json` → `report.md` + `agent_summary.json` | 仅标准库 |
| `copycatch_agent.py`（根） | `python copycatch_agent.py …` 的便捷 shim | — |
| `copycatch_mcp.py`（根） | MCP stdio server（工具化同一套能力）；布局无关，skill 里带一份副本 | `mcp` 包（可选） |
| `agent/package_runtime.py` | 打可发布产物：`dist_runtime/copycatch-engine-<版本>-<平台>.zip` + `.sha256.txt` | 仅标准库 |
| `agent/sync_skill.py` | 把 `agent/*.py` 与 `copycatch_mcp.py` 同步进 skill 的 `scripts/`（`--check` 校验逐字节一致） | 仅标准库 |
| `.agents/skills/copycatch-academic-integrity/` | 可分发 skill：SKILL.md + references + `scripts/`（桥/报告/MCP 副本 + `setup.py` + `install_skill.py`） | — |

## 快速开始

```bash
python copycatch_agent.py doctor                      # 环境自检
python copycatch_agent.py analyze --input <路径> --json   # 跑一次，摘要 JSON 打到 stdout
python copycatch_agent.py query --db <库> --image <图>
python copycatch_agent.py library --db <库> sources
python copycatch_agent.py report --results <outdir>/results.json   # 只重生成报告
```

## 子命令

```
doctor                       引擎/Python/依赖自检 + 安装指引
analyze  --input <路径>      单批检测；--modes intra,simil,forensic,excel（默认全开）
         [--device cpu] [--config <toml>] [--ncc-thr F] [--min-inliers N]
         [--excel-min-relation/-stats/-drift N] [--excel-max-findings N] [--excel-csv]
         [--model-dir <dir>] [--render-views auto|off] [--fail-on-verified]
query    --db <库> --image <图> [--top-k N] [--fail-on-verified]
library  --db <库> {import|sources|detail|remove|verify}
         [--path <文件或目录>] [--source-name] [--source-id] [--confirm]
report   --results <results.json> [--out report.md] [--summary agent_summary.json]
```

通用：`--engine <路径>`、`--outdir <目录>`、`--timeout <秒，默认 3600>`、`--json`。

- `--device` 默认 **cpu**。GPU 与 CPU 路径在恰好压线的边界簇上结果可能不同（已知未修问题），
  CPU 与随包 exe 一致，可复现。
- `--outdir` 缺省 `<temp>/copycatch_agent_<时间戳>`；**相对路径会被转成绝对**（相对路径会让
  results 里的 media 路径缺盘符）。
- `--render-views auto`（默认）：源码模式下用 `selfdup_detect.py --viz-only` 重绘图内叠加总览
  `整图交叉重复总览.png`——**只新增 PNG，不动 results.json**；打包 exe 模式没有该脚本，自动跳过。
- 写操作（`library import` / `remove`）必须显式 `--confirm`。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功（**有无发现都是 0**，发现写在报告里） |
| 2 | 用法错误（含引擎 argparse 参数错误、写操作缺 `--confirm`、非法 `--modes`） |
| 3 | 输入不存在 / 格式不支持 |
| 4 | 找不到引擎（附安装指引） |
| 5 | 引擎失败或超时（附 `engine.log` 路径与尾部） |
| 6 | `results.json` 缺失或无法解析 |
| 7 | 报告生成失败 |
| 10 | 仅当显式 `--fail-on-verified` 且存在 verified 发现 |

## 引擎发现顺序

1. `--engine` → 环境变量 `COPYCATCH_AGENT_ENGINE`
2. `COPYCATCH_HOME`（内含 `dist/copycatch_engine.exe` 或 `copycatch_engine.py`）
3. `~/.copycatch/agent.json`：`{"home": "...", "engine": "...", "python": "..."}`
4. 已知安装目录（Windows）：`%LOCALAPPDATA%\Programs\CopyCatch`、
   `%ProgramFiles%\CopyCatch`、`%ProgramFiles(x86)%\CopyCatch` 下的 `dist\copycatch_engine.exe`
5. `PATH` 上的 `copycatch_engine(.exe)`
6. 开发态：从桥所在目录或 cwd 向上找 `copycatch_engine.py`

源码模式用哪个 Python：`COPYCATCH_PYTHON` → `~/.copycatch/agent.json` 的 `python` →
桥自己的解释器 → `PATH` 上的 `python3`/`python`。

**macOS 安装布局未验证，桥不猜路径**——请用 2/3/1 显式指定，`doctor` 会标 unknown。

## 产物

```
<outdir>/
  results.json          引擎产物（桥只读）
  report.md             人可读核查报告（主交付）
  agent_summary.json    agent 精简摘要
  engine.log            引擎 stdout+stderr（stdout 会被 print 污染，不可解析）
  media/ evidence/ intra/   引擎产物（证据图、图内 report.json、叠加总览）
```

`report.md` 章节：概要 → 需人工复核的发现（verified / candidate 分列，rejected 只计数）→
取证标记 → 数据核查 → **局限与口径（固定）** → 复核建议 → 附录。

`agent_summary.json` 字段：

| 字段 | 含义 |
|---|---|
| `schema` | `copycatch-agent-summary/1` |
| `mode` / `input` / `results_path` / `report_path` / `summary_path` | 运行上下文 |
| `engine` | 引擎指纹：kind（exe/py）、path、size、mtime、python、seconds |
| `thresholds` | 生效阈值（`ncc_thr` / `rank_offset` / `min_inliers` / `modes` / `device` / `config_file` + intra/forensic/excel 节选） |
| `stats` | 计数（`total`/`verified`/`candidate`/`rejected`/`exact`/`forensic_flagged`/`low_info`/…） |
| `findings[]` | **仅 verified + candidate**；每条含 `id`/`kind`/`level`/`reason`/双侧 `a`·`b`/`transform`/`inliers`/`ncc`/`rank_ncc`/`votes`/`overlap_frac_a·b`/`cluster`/`channel`/`verify_path`/`exact_identity`/`evidence[]`（绝对路径） |
| `rejected_count` | 未过闸条数（不逐条给） |
| `forensic[]` | 每图：`verdict`（confirmed/declared/likely/suspect/none）、`generator`、`ids`、`basis`、`suspicious`、`flags[]`（type/confidence/detail/evidence/extra） |
| `excel` | `summary`（强证据/中置信/弱线索/info）+ 每文件 `findings[]` |
| `candidates` / `sources` / `detail` | 库模式附加段 |
| `evidence_files[]` | 全部证据文件绝对路径 |
| `views` / `log_path` | 桥侧补充：叠加图重绘结果、引擎日志路径 |
| `limits[]` / `next_steps[]` | 固定口径声明与复核建议 |

**原始分数原样保留**（ncc / rank_ncc / votes / inliers），阈值只出现在判定理由里。

## MCP

```bash
pip install mcp                 # 未安装时 MCP 不可用，CLI 桥不受影响
python copycatch_mcp.py --list-tools   # 不起客户端即可看工具清单
python copycatch_mcp.py --selftest     # 自检（工具规格 + 参数校验 + 桥可用性）
python copycatch_mcp.py                # stdio server
```

工具：`copycatch_doctor`、`copycatch_analyze`、`copycatch_query_library`、
`copycatch_library`（import/remove 需 `confirm=true`）、`copycatch_report`。
schema 直接取 `TOOL_SPECS`（低层 `Server` API），不做签名推断——参数类型/枚举不会被推错。

**一键接入**（skill 侧）：`python .agents/skills/copycatch-academic-integrity/scripts/setup.py`
——探测/获取/安装引擎（sha256 校验）、确保 `mcp` 包、把 server 注册进本机已装的 agent
（zcode / claude / opencode；codex 格式未核实，需显式 `--agents codex`），最后跑
`doctor` + `--selftest` + 真实 MCP 握手。`--dry-run` 预览、`--remove-mcp` 摘除。
可发布产物：`python agent/package_runtime.py` → `dist_runtime/*.zip` + `.sha256.txt`。

## 硬约束

1. **桥只读 `results.json`**，不改引擎输出——`perf_research/acceptance.py` 对
   matches/flags/assets 做规范化摘要比对（硬编码基线 + `--packaging` 比 exe↔python）。
2. **只用标准库**，不 import numpy/cv2/cc_*——只有引擎 exe 的机器也能跑。
3. **口径不越界**：报告固定带「局限与口径」章节——只提供证据与痕迹，不判定学术不端；
   数据核查只报痕迹；取证「没有标识 ≠ 不是 AI 生成」。

## 已知限制

- 桥需要目标机器有 Python（≥3.8，标准库即可）。要做到「无 Python 也能用」，需把桥打成
  第 4 个 PyInstaller 包并改安装包——未做。
- 库检索已知缺陷：`cc_library.py` 约 710-715 行 `round(np.float32…)` 会让某些裁剪图的
  `--db-query` 崩溃（JSON 序列化）。桥会把它转成结构化错误（退出码 5 + 日志尾部 + 提示），
  不会静默产出空结果。
- 像素层 AI 鉴定需自备 `models/<名>/manifest.json` + `.onnx`，未放置时该层不参与结论。
