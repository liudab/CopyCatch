# 安装、定位与排障

## 一键 setup（推荐）

```bash
python scripts/setup.py --dry-run     # 预览：什么都不写
python scripts/setup.py               # 引擎 + mcp 包 + MCP 注册 + 自检
python scripts/setup.py --remove-mcp  # 只摘掉我们注册的 MCP 条目
```

它做什么：探测引擎 → 缺就获取（`--from <路径或 URL>` → `COPYCATCH_DOWNLOAD_URL` →
`~/.copycatch/agent.json` 的 `download_url` → `~/Downloads` 里 `copycatch*.zip|exe`）→ 校验
sha256（`--sha256` / 同名 `.sha256.txt` / URL 同级 `.sha256.txt`）→ 装到
`~/.copycatch/runtime/` → 写 `~/.copycatch/agent.json` → 缺 `mcp` 就 `pip install mcp`
→ 注册 MCP（改前备份、幂等、回读校验）→ 自检（`doctor` + `--selftest` + 真实 MCP 握手）。

常用开关：`--agents none|zcode,claude,opencode,codex`、`--scope user|workspace`、
`--config-path AGENT=PATH`、`--no-download`、`--no-local`、`--no-pip`、`--no-register`、
`--no-selftest`、`--kind zip|engine|installer|dir`。

**要发布可下载的产物**：在仓库里跑 `python agent/package_runtime.py`，得到
`dist_runtime/copycatch-engine-<版本>-<平台>.zip` + `.sha256.txt`（只含引擎 onefile，约 100 MB），
传到任意 HTTP(S) 地址后，目标机器执行
`python scripts/setup.py --from https://<地址>/copycatch-engine-<版本>-<平台>.zip`。

**各 agent 的 MCP 配置位置**（setup 会自动挑已装的）：

| agent | 文件 | 键 |
|---|---|---|
| ZCode | `~/.zcode/cli/config.json`（或 `<repo>/.zcode/config.json`） | `mcp.servers.copycatch`（stdio：`command` 字符串 + `args[]`；schema 严格、未知键会被丢；`${...}` 不展开 → 必须绝对路径） |
| Claude Code | 项目 `.mcp.json`（用户级建议 `claude mcp add --scope user`） | `mcpServers.copycatch` |
| OpenCode | `~/.config/opencode/opencode.json` 或项目 `opencode.json` | `mcp.servers.copycatch`（`type:"local"` + `command` 数组 + `disabled`） |
| Codex | `~/.codex/config.toml` | `[mcp_servers.copycatch]`（**格式未核实**，只有 `--agents codex` 显式点名才写） |

## 环境要求

| 组件 | 要求 |
|---|---|
| 桥（`scripts/cc_agent.py`、`cc_report.py`） | Python ≥ 3.8，**只用标准库**（不需要 numpy/cv2） |
| 引擎（源码模式） | Python ≥ 3.11（`tomllib`）+ `pip install -r requirements.txt`；可选 `-r requirements-optional.txt` |
| 引擎（打包 exe） | 无需 Python 依赖；随包含 numpy/cv2/PIL/PyMuPDF/c2pa/faiss，默认不含 onnxruntime 与 torch |
| MCP server | 额外 `pip install mcp`（可选；CLI 桥不受影响） |

## 定位引擎（桥的发现顺序）

1. `--engine <路径>` → 环境变量 `COPYCATCH_AGENT_ENGINE`
2. `COPYCATCH_HOME`（内含 `dist/copycatch_engine.exe` 或 `copycatch_engine.py`）
3. `~/.copycatch/agent.json`：`{"home": "...", "engine": "...", "python": "..."}`
4. 已知安装目录（Windows）：`%LOCALAPPDATA%\Programs\CopyCatch`、
   `%ProgramFiles%\CopyCatch`、`%ProgramFiles(x86)%\CopyCatch` 下的 `dist\copycatch_engine.exe`
5. `PATH` 上的 `copycatch_engine(.exe)`
6. 开发态：从桥所在目录或 cwd 向上找 `copycatch_engine.py`

源码模式用哪个 Python：`COPYCATCH_PYTHON` → `agent.json` 的 `python` → 桥自己的解释器 → `PATH`。

**macOS 安装布局未验证**——桥不猜路径，`doctor` 会标 unknown；请用 1/2/3 显式指定。

## 读 doctor

```bash
python scripts/cc_agent.py doctor          # 人可读
python scripts/cc_agent.py doctor --json   # 结构化
```

看三件事：`engine`（找没找到、exe 还是 py、来源）、`engine_runs`（`--help` 能不能跑）、
`modules`（源码模式下必需/可选依赖是否齐）。`hints` 里是安装指引，直接转给用户。

## 退出码与处置

| 码 | 含义 | 处置 |
|---|---|---|
| 0 | 成功（有无发现都是 0） | 读 `report_path` |
| 2 | 用法错误（含引擎 argparse 报错、写操作缺 `--confirm`、非法 `--modes`） | 修参数 |
| 3 | 输入不存在 / 格式不支持 | 核对路径与后缀（见 capabilities 的支持格式） |
| 4 | 找不到引擎 | 转达安装指引；或用 `--engine` / 环境变量指定 |
| 5 | 引擎失败或超时 | 看 `<outdir>/engine.log` 尾部；库检索崩溃见下方已知缺陷 |
| 6 | `results.json` 缺失或无法解析 | 看 `engine.log`；引擎 rc=0 却没结果通常是中途异常 |
| 7 | 报告生成失败 | `report --results <json>` 单独重生成 |
| 10 | 仅 `--fail-on-verified` 且有 verified 发现 | 按需分支 |

## 常见失败

- **输入是目录但一张图都没抽出来**：目录里只有不支持的格式；或全是低信息图（会跳过局部自匹配，
  但仍进 assets）。看 `engine.log` 里的 `warn` 行。
- **只有 excel 输入**：`--modes` 默认含 excel，无需图片；纯表格会落在数据核查段。
- **超时**：大图/大目录会慢（32MP 图 CPU 约十几秒到一分钟量级，GPU 更快但结果可能与 CPU 在压线簇上不同）。
  用 `--timeout` 放宽，或先跑单图确认链路。
- **相对路径**：桥会把 `--outdir` / `--input` 转绝对；但**给用户的报告路径请用绝对路径**，
  相对路径会让 results 里的 media 路径缺盘符。
- **stdout 不能解析**：直跑引擎时 `selfdup_detect` 的 `print` 会混进 JSON-lines。桥不看 stdout，
  只以 `results.json` 落盘为准——自己调引擎时也请这样判断。

## 已知缺陷 / 限制

- **库检索可能崩溃**：`cc_library.py` 约 710-715 行 `round(np.float32…)` 会让某些裁剪图的
  `--db-query` 抛 `TypeError: Object of type float32 is not JSON serializable`。桥会转成结构化错误
  （退出码 5 + 日志尾部 + 提示），不会静默产出空结果。绕开：换查询图或用整图查询；根治需改源码
  （`float(...)` 包裹）并重建三个 PyInstaller 包。
- **GPU 与 CPU 在压线边界簇上结果可能不同**（已知未修）。桥默认 `--device cpu`；不要对外说"跨设备逐位一致"。
- **像素层模型未内置**：没有 `models/<名>/manifest.json` + `.onnx` 时该层静默不参与结论。
- **未装 c2pa**：`c2pa_manifest` 降级为"未验签"（置信 0.5）。
- **桥需要 Python**：目标机器完全没有 Python 时用不了桥（要把桥打成第 4 个 PyInstaller 包才行，未做）。
- **MCP 客户端**：官方 SDK 的 `stdio_client` 在部分 Windows 环境会挂住；服务端本身可用
  （可用原始 JSON-RPC 验证）。遇到就退回 CLI 桥。
- **改了引擎源码**：`perf_research/acceptance.py` 的 `--packaging` 会比对 exe↔python，
  必须重建三个包再跑，否则会挂。桥与报告不改引擎输出，不涉及。

## skill 安装与同步

```bash
python scripts/install_skill.py --list            # 候选目录与状态
python scripts/install_skill.py                   # 装进所有已存在的候选目录
python scripts/install_skill.py --target <目录>    # 装进指定 skills 根目录
python scripts/install_skill.py --check           # 校验已安装副本逐字节一致
```

仓库内维护时：`python agent/sync_skill.py`（同步桥脚本副本）、`python agent/sync_skill.py --check`
（校验副本与 SKILL.md frontmatter）。**不要直接改 skill 里的 `scripts/cc_agent.py` / `cc_report.py`**，
它们是 `agent/` 下同名文件的逐字节副本。
