# CopyCatch 学术图源与数据核查

> 面向论文插图与实验数据的**取证式核查工具**：查同源重复、查 AI 生成与编辑痕迹、查 Excel 数值痕迹。
> 全程离线，不上传任何文件。**只产出证据与痕迹，不判定学术不端**——判定属于作者、期刊与机构的流程。

*CopyCatch — offline forensic screening for duplicated figures, AI-generated/edited images and spreadsheet data traces in scientific manuscripts. It produces evidence, not verdicts.*

## 能力

| 能力 | 做什么 | 输出 |
|---|---|---|
| **图内重复** | 单图内部两处区域同源（复制/缩放/镜像/调色后贴入、多面板同源），自动避开底色、透明区与文字标签 | `verified` / `candidate` / `rejected` 三态 + 重叠多边形 |
| **图间相似** | 文件内与跨文件两两比对；逐字节相同单列为"身份"而非相似性结论 | 同上 |
| **AI 生成与编辑取证** | C2PA 内容凭证（解析+验签）、国标 GB 45438 AIGC 隐式标识、A1111/ComfyUI 参数块、SDXL 隐形水印（抗裁剪搜索）、ELA/噪声/频域/JPEG 重压缩、可插拔 ONNX 像素模型 | 每图一个徽标：已确认 / 自带标识 / 疑似 / 可疑 / 无标识 |
| **Excel 数据核查** | 偏移参数（整体加减常数、固定步长漂移）、随机数与公式套用、末位与精度痕迹 | 强证据 / 中置信 / 弱线索 |
| **特征库** | 建库（来源单元）+ 以图查重（整图或局部裁剪） | 粗扫候选 + 终验命中 |

三态口径：`verified` = 像素级双闸通过；`candidate` = 几何一致但像素相关中等，**必须人工复核**；`rejected` = 未过闸。

## 快速开始

### Windows 桌面版

从 [Releases](../../releases) 下载 `CopyCatch-Setup-<版本>-x64.exe`：按用户安装、免管理员，需要 Microsoft Edge WebView2 运行时。

### 从源码运行

```bash
pip install -r requirements.txt                 # 可选：-r requirements-optional.txt
python copycatch_engine.py --input <图片/文档/目录> \
    --modes intra,simil,forensic,excel --device cpu --outdir <绝对目录>
# 结果：<outdir>/results.json（完整数据，含多边形坐标与全部原始分数）
```

### 给 coding agent 用（skill + MCP）

```bash
python .agents/skills/copycatch-academic-integrity/scripts/install_skill.py   # 装到本机 agent 并自动 setup
python .agents/skills/copycatch-academic-integrity/scripts/setup.py --dry-run # 只预览要改什么
```

- **CLI 桥**：`scripts/cc_agent.py`（只用标准库）→ 产出 `report.md`（人可读报告）+ `agent_summary.json`（精简摘要），退出码语义见 `agent/README.md`
- **MCP server**：`scripts/copycatch_mcp.py`（5 个工具；`pip install mcp`）
- 目标机器没有引擎时，`setup.py` 可自动下载安装引擎 runtime（校验 sha256），并把 MCP 注册进本机已装的 agent

## 支持格式

- 图片：jpg / jpeg / png / webp / gif（首帧）/ bmp / tif / tiff / jfif
- 文档（自动抽取内嵌图）：docx / pptx / xlsx / xlsm、pdf、doc / ppt / xls（尽力抽取）
- 数据核查：xlsx / xlsm（`.csv` 可选）

## 仓库结构

```
selfdup_detect.py        算法内核（与 ALGORITHM.md 一一对应）
copycatch_engine.py      检测引擎 CLI（--modes intra,simil,forensic,excel + 特征库命令）
copycatch_server.py      常驻引擎服务（stdin/stdout JSON-lines）
cc_*.py                  配置、分层特征、库、数据模型、性能、取证三层、数据核查与测试套件
agent/                   agent 接入层：桥、报告生成、同步与打包脚本
copycatch_agent.py       桥的便捷入口      copycatch_mcp.py   MCP server
.agents/skills/          可分发 skill（SKILL.md + references + scripts）
app-tauri/               桌面壳（Tauri 2，macOS 与 Windows）
app/                     早期 Electron 壳（保留参考）
installer/               Windows 安装包（Inno Setup）构建与冒烟脚本
perf_research/           验收脚本、验收记录与历史研究材料
docs/                    设计文档与成品重建脚本
```

说明：

- 桌面版与引擎二进制（`dist/`、`dist_onedir/`、`dist_installer/`）不入库，通过 Releases 分发。
- 验收用的测试图与特征库（`_testset/`、`_bench/subset/`、`perf_research/ref/` 等）体积大且含第三方素材，**不入库**；`perf_research/acceptance.py` 的部分步骤需要自备数据。
- `perf_research/` 里除 `acceptance.py` 与 `proto/canon.py` 外，多为历史研究探针，含本机绝对路径，**不属于受支持接口**。

## 文档

| 文档 | 内容 |
|---|---|
| [ALGORITHM.md](ALGORITHM.md) | 算法详解、参数与复刻陷阱清单 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 双模式架构、数据模型与信息架构 |
| [docs/数据核查设计.md](docs/数据核查设计.md) | 数据核查口径与落地差异 |
| [docs/UI复现说明.md](docs/UI复现说明.md) | 透明磨砂窗口链路的复现指南 |
| [agent/README.md](agent/README.md) | 桥与 MCP 的契约：子命令、退出码、摘要字段 |
| [app-tauri/README.md](app-tauri/README.md) / [installer/README.md](installer/README.md) | 桌面壳与安装包构建 |

## 验收与测试

```bash
python perf_research/acceptance.py [--full] [--suites] [--packaging]
python cc_masktest.py && python cc_hardtest.py && python cc_mergetest.py
python cc_forensictest.py && python cc_exceltest.py
python selfdup_detect.py --selftest
```

`--packaging` 会比对打包 exe 与源码运行结果的规范化摘要（逐位一致）。

## 已知边界

- **没有标识 ≠ 不是 AI 生成**：C2PA、国标 AIGC 标识与出图参数块在裁剪、重存、重新编码后会丢失。
- SDXL 水印对任意比例缩放、旋转、JPEG 4:2:0 色度抽样敏感；不覆盖 SynthID 与各厂商私有水印。
- 像素层模型权重不随包分发，需自备 `models/<名>/manifest.json` + `.onnx`；未放置时该层不参与结论。
- C2PA 校验全程离线（不拉远程清单、不查 OCSP）；"未受信"只说明签名链不在本机信任锚内，不等于伪造。
- 低信息图（图表/纯文本）会跳过局部自匹配；极小重叠、强缩放或重渲染的副本可能漏检。**未检出不等于证明无误。**
- 数据核查只报痕迹，**不检测数据之间的计算关系**；痕迹 ≠ 造假。
- 可复现性限**同设备同路径**：GPU 与 CPU 路径在恰好压线的边界簇上结果可能不同（桥默认走 CPU）。

## 发行版

Releases 提供 Windows 安装包与引擎 runtime 压缩包（`copycatch-engine-<版本>-<平台>.zip` + `.sha256.txt`，供 skill 的 `setup.py` 自动下载安装）。**只保留最新 3 个发行版。**

## 许可

源码公开，但**不是 OSI 认可的开源许可**：见 [LICENSE](LICENSE)（CopyCatch Non-Commercial + No Claude License, MITNC-NC 1.0）。要点：

- 仅限非商用（个人学习、学术研究、教学、公益）；商用需另行书面授权
- 对特定 AI 工具方保留全部权利（含文本与数据挖掘的明示退出）
- 再分发与衍生作品必须保留上述限制

商用授权联系：Bohan Liu <liubohan@hunau.edu.cn>

## 第三方组件

numpy、OpenCV、Pillow、PyMuPDF（必需）；faiss-cpu、c2pa-python、onnxruntime、mcp（可选）；桌面壳基于 Tauri 2 与 Electron。各自许可见其项目主页。
