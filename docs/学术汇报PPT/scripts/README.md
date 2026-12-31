# CopyCatch 学术汇报 PPT · 构建说明

成品：`../CopyCatch_学术汇报.pptx`（25 页，16:9）。素材在 `../assets/`，全部来自真实引擎输出与真实界面截图。

```bash
npm install                 # 安装 pptxgenjs
node build.js               # 重新生成 ../CopyCatch_学术汇报.pptx
python qa_check.py ../CopyCatch_学术汇报.pptx   # 文本溢出 / 重叠 / 越界 / 最小字号检查
```

- `lib.js`：配色、字体与绘图工具；`build.js`：逐页内容（架构图、流程图、表格、原生图表均为 pptx 原生对象，可直接编辑）。
- 页序：1 封面 · 2 背景与问题 · 3 一页看懂（通俗版：算法与核心能力）· 4–22 技术内容页 · 23 总结 ·
  24 附录·系统架构图（技术版）· 25 附录·复刻陷阱清单。
- 增删页面后，同步修改 `build.js` 开头的 `L.total`（页脚“当前页 / 总页数”在生成时就写入，事后改不生效）。
- `prep_assets.py`：把 `pipeline/` 产物裁剪 / 降采样到 `../assets/`。
- `pipeline/`（素材来源，需在仓库根目录运行，依赖本机 Python 环境与 Electron）：
  `make_demo.py` 演示数据集 → `run_chain.sh` 引擎跑批 / 建库 / 查询 → `make_figs.py` 算法图 → `cdp_shots.mjs` 界面截图。
  截图脚本使用实底窗口与独立 userData，不改动应用源码和个人设置。
