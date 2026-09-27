# CopyCatch 学术图源核查（Electron GUI）

生物医学科研论文图片查重与取证桌面工具。

## 功能

| 页签 | 内容 |
|---|---|
| **图片间相似** | 文件内两两 + 跨文件比对：SIFT 同源对（内点/NCC/重叠比）与逐字节相同对；点开进入叠加视图——源区（蓝）/重复区（红）半透明多边形 + 每对特征点同色半透明连线，可拖拽/滚轮缩放 |
| **图片内重复** | 单图内部重复视野/拼贴（免分割，自动避开文字/底色/透明区），多簇逐个查看，同一套叠加视图 |
| **特征库查重** | 选择库目录后可「入库」（文件/目录，自动抽图，SHA 幂等）与「以图查重」（整图或局部裁剪）；精确重复（SHA-256）单列；终验通过的同源命中点开进入叠加视图（重复区域多边形+特征点连线），与实时检测同一套验证闸 |
| **取证标记** | ①AI 生成/修改嫌疑（频域周期峰、元数据生成器标签、C2PA 清单）；②PS/编辑拼接痕迹（ELA 误差分析、噪声残差一致性、JPEG 重压缩曲线、编辑软件元数据）；③元数据异常。每条标记带分类、置信度与证据图（点击放大） |

## 支持格式

- **图片**：jpg / jpeg / png / webp / gif（首帧）/ bmp / tif / tiff / jfif
- **文档**（自动抽取内嵌图片）：docx / pptx / xlsx（zip 媒体流）、pdf
  （PyMuPDF）、doc / ppt / xls（二进制流签名扫描，尽力抽取）

## 运行

```bash
cd app
npm install          # 已配置 npmmirror 镜像
npm start
```

### 检测引擎

GUI 优先调用 `../dist/copycatch_engine.exe`（PyInstaller 单文件版，102MB，
含特征库+faiss；KNN 走 CPU FLANN）；不存在时回退 `python copycatch_engine.py`
（支持 `--device auto` 走 torch CUDA 精确 KNN，见 ALGORITHM.md §7）。
特征库 CLI：`--db <库目录> --index <路径>` 入库、`--db <库目录> --db-query <图>
--top-k N` 以图查重（架构与扩展性见 ALGORITHM.md §11）。

重新打包引擎：

```bash
cd ..
python -m PyInstaller copycatch_engine.spec --noconfirm
```

### 输出

结果写入临时目录（界面"打开结果目录"直达）：`results.json`（全部数据，
含每对重复的多边形坐标与 ≤300 对抽样特征点）、`media/`（统一 PNG 展示副本）、
`evidence/`（ELA/噪声残差证据图）。

## 性能参考

- 单图（1266×783）：三类检测 ~10s；5763×5600 大拼图 ~1-2min
- 目录模式：图片对 >60 时自动 dHash 预筛；文档内嵌图多时（如几十张的
  pptx）相似比对对数按 O(n²) 增长，进度条实时显示
- exe 版 CPU；python 版可选 GPU（RTX 4080 实测图片内重复 44s）

## 已知边界

- AI 检测为启发式（置信度分级标注"嫌疑"）；深度模型接口已预留——在
  `models/` 目录放置权重并接入 `run_ai_model()` 即可启用
- 旧版 doc/ppt 二进制扫描只识别原始 JPEG/PNG 流，重编码过的内嵌图可能漏
- 取证标记是"线索"不是"结论"，请结合证据图人工复核
