# CopyCatch 液态玻璃 UI 复现说明（Electron / Windows）

> 目的：让任何 agent / 开发者能在其他 Electron (Windows) 项目中复现本项目的
> 「液态玻璃 + 透明磨砂 + 大圆角」窗口外观。本文自包含全部关键代码、常量与
> 踩坑根因（2026-10-20 一天内经用户四轮反馈迭代而成，每条红线都是实测修出来的）。
>
> 姊妹文档：LabPan `docs/UI复现说明.md`（Tauri 2 / WebView2 版，本方案的
> 设计来源）；本项目 ARCHITECTURE.md §6.1/§6.2（as-built 记录）。
> 实测环境：Electron 44 / Windows 11 / 4K@200% 缩放 / 混合 GPU。

## 0. 方案一句话概括

**透明无边框窗口 + 主进程截取窗口背后的桌面（自窗排除）+ CSS blur 自绘磨砂；
不用系统 Acrylic/Mica（失焦会被 Windows 降级，外观与焦点相关的方案一律否决）。**
坐标换算全部在渲染层用实测 devicePixelRatio 完成；截屏只在「失焦」等少数
时机发生，换图是稀有事件——**任何周期性/高频截屏都会被用户感知为闪烁**。

## 1. 总体架构（自底向上四层）

1. **Electron 窗口层**（`app/main.js`）：`frame:false + transparent:true`，
   `show:false` + `ready-to-show` 防首帧闪桌面；设置可关（关=实底窗口）。
2. **截屏背景层**（`app/main.js` capture-backdrop IPC + `app/renderer/backdrop.js`）：
   事件驱动地截取窗口背后的桌面，画进外扩 canvas 图层。
3. **CSS 玻璃层**（`app/renderer/style.css`）：截屏图层 `filter: blur()` 得磨砂；
   雾面层（`#app-shell::before`）铺主题底色与渐变团；玻璃容器
   `backdrop-filter` + 半透明底色形成液态玻璃质感。
4. **外观调节层**（设置页滑杆）：透明度 / 磨砂程度 → CSS 变量，localStorage 记忆。

## 2. 窗口透明基础

```js
win = new BrowserWindow({
  frame: false,
  transparent: true,                      // 窗口透出桌面；透明性只能创建时决定
  backgroundColor: '#00000000',           // 实底模式才给不透明色（防闪白）
  show: false,                            // 首帧画完再显示
});
win.once('ready-to-show', () => win.show());
```

页面侧（LabPan §2.4 同款）：`body { background: transparent }`，底色画在
窗口壳 `#app-shell::before` 雾面层；圆角窗口壳 = `border-radius` +
`clip-path: inset(0 round var(--window-radius))`（合成层会逃逸 border-radius
的裁切，必须 clip-path，根因见 LabPan §4.4），最大化时收直角。

## 3. 截屏背景层：desktopCapturer + 自窗排除 + 坐标换算

### 3.1 为什么必须排除自己 + 为什么不能用 setContentProtection

不排除自己 → 截到的"桌面"里含本窗口内容 → 自指涉（背景里映着旧背景和
UI，怎么算都不对）。Electron 的 `win.setContentProtection(true)` 在 Windows
走 `SetWindowDisplayAffinity(WDA_MONITOR)`——截屏里本窗位置留**黑块**，
不可用。必须 `WDA_EXCLUDEFROMCAPTURE(0x11)`，Electron 未暴露，经
**koffi**（FFI，N-API 预编译，`npm i koffi`）直调：

```js
const koffi = require('koffi');
const fn = koffi.load('user32.dll')
  .func('bool __stdcall SetWindowDisplayAffinity(int64_t hwnd, uint32_t affinity)');
const buf = win.getNativeWindowHandle();
const hwnd = buf.length === 4 ? BigInt(buf.readUInt32LE()) : buf.readBigInt64LE();
fn(hwnd, 0x11);            // 截前排除
await sleep(70);           // 等 DWM 应用排除属性（LabPan §3.1）
// …desktopCapturer.getSources…
fn(hwnd, 0x00);            // 截后恢复（放 finally）
```

### 3.2 截屏流水线（main.js）

1. 窗口边界在**排除生效、紧贴采样时刻**读取（读早了，采样 1~2s 内窗口挪过
   就带着旧坐标错位）；
2. `desktopCapturer.getSources({ types:['screen'], thumbnailSize })`，
   **缩略图上限 2560px**（4K 全尺寸在混合 GPU 机器带适配器重试要 1~3s）；
3. 严格按 `display_id === String(display.id)` 匹配显示器，匹配不上只在
   "仅一个候选"时回落——多屏回落 `sources[0]`（主屏）会整图截错屏；
4. 裁剪区 = 窗口四周各扩 **900 物理像素 margin**（clamp 到显示器边界，
   拖动时背景有像素可平移）；裁剪后缩到一半分辨率 + JPEG 质量 78 +
   base64（背景反正要模糊，画质损失不可见）；
5. 采样后**再读一次窗口位置**作为贴位基准（截的是静态桌面，"窗口此刻在哪"
   才是要贴的位置）。

### 3.3 坐标换算——四条实测红线（全部错过一遍）

1. **`display.size` 是 DIP 不是物理像素**。4K@200% 实测 `size=1920×1080、
   scaleFactor=2`，物理 = `display.bounds × scaleFactor` 自算（3840×2160）。
   误用 size 当物理值 → 裁剪与缩放系数整体差 2 倍，截图被拉伸，"坐标全错"。
2. **图层定位符号 = `capture_x − window_x`**（LabPan §3.3）。写成相加/写反
   → 整图偏移 2×窗口位置，且窗口左上永远盖不满。渲染层最终公式：
   ```js
   place(winX, winY) {
     const dpr = window.devicePixelRatio || 1;   // 实测值，含缩放档
     root.style.setProperty('--backdrop-x', ((capX - winX) / dpr).toFixed(1) + 'px');
     root.style.setProperty('--backdrop-y', ((capY - winY) / dpr).toFixed(1) + 'px');
   }
   ```
3. **换算只在渲染层做**，主进程只发显示器物理像素原始值。主进程自己推
   `dpr = scaleFactor × getZoomFactor()` 会与真实 devicePixelRatio 漂移。
4. **缩略图与物理像素的比例是动态的**（thumbnailSize 被限宽后 ≠1:1）：
   `kx = ts.width / physW` 补偿裁剪坐标；图像素→物理
   `physPerImgPx = capW / imgW` 动态算，不要写死 2。

### 3.4 磨砂层外扩（九宫格边缘延伸）——"模糊边缘不满屏"的根治

blur 采样越界会淡出；窗口贴屏幕边/拖动后旧图平移时，图层可能盖不满窗口
或边缘淡出。根治：截屏图画进 canvas 时四周各外扩 **360 图像素**
（≈ 720~1080 物理像素，按 physPerImgPx 换算），外扩区用 clamp 边缘延伸
（拉伸最外 1 行/列 + 角点），几何同步外扩（`capX' = capX − pad` 等）：

```js
ctx.drawImage(img, 0, 0, w, h,  p, p, w, h);          // 中间原图
ctx.drawImage(img, 0, 0, w, 1,  p, 0, w, p);          // 上（拉伸顶行）
ctx.drawImage(img, 0, h-1, w, 1, p, p+h, w, p);       // 下
ctx.drawImage(img, 0, 0, 1, h, 0, p, p, h);           // 左
ctx.drawImage(img, w-1, 0, 1, h, p+w, p, p, h);       // 右
// …四角同理（1×1 角点拉伸成 p×p）
canvas.style.width  = ((w + p*2) * physPerImgPx / dpr) + 'px';
```

canvas 直接作为图层子元素（不经 background-image/toDataURL 二次编解码）。

## 4. 截屏调度——防闪烁战争史（最重要的一章）

**核心认知：每次截屏 = 排除属性切换 + DXGI 会话建立 ≈ 一次可感知的视觉
扰动。用户对闪烁零容忍 → 目标不是"截得勤"而是"几乎不截、截在看不见时"。**

四轮实测迭代出的红线（按发现顺序）：

1. **不要 focus 触发器**（聚焦时截屏闪在眼前）；也不要渲染层
   `window.addEventListener('blur', …, capture:true)` 监听——capture 阶段
   会收到**页内所有元素**的元素级 blur（点按钮时上一个焦点控件失焦就被
   误判为窗口失焦）。失焦判定必须用主进程 `win.on('blur')`（OS 级）。
2. **合成事件要按"边界真实变化"过滤**：截屏的排除属性切换会引发无位移的
   合成 move/moved 事件，不滤掉会自激成"截屏→事件→再截屏"的周期循环
   （实测约 3s 一闪；冷却只是限速，滤因才断链）。
3. **慢速拖动中 ≥350ms 的微停顿会骗过静默期判定**，造成拖动中截屏
   （微停顿截屏 ~1.5s + 冷却 1.5s = 每 3s 一闪）。主进程**拖动静默门**：
   最后一次真实移动后 800ms 内一律拒绝截屏，真正结束由计时器判定。
4. **被拒的尝试不得占用冷却**，否则会把后续真正需要的截屏顶掉。
5. **IPC 的 reason 要端到端透传**：中间任何一层把原因写死/覆盖（如硬编码
   `'refresh'`），"必须截"的时机会被覆盖度判定错误跳过。

### 4.1 最终策略（用户方案）：失焦为主力的按需截屏

| 时机 | 截屏 | 理由 |
|---|---|---|
| 启动后 900ms | 1 次 | 初始快照 |
| **窗口失焦**（OS 级 blur） | 1 次 | **主力刷新**：注意力离开本窗口的瞬间换图不会被看见；任何点其他窗口/桌面都触发，天然覆盖"背后桌面变了" |
| 覆盖不足 | 1 次 | 兜底：大幅拖动/窗口变大超出已截余量，纯平移不再正确（边缘露出拉伸条纹）；此刻背景本来就该变，不算无谓闪烁 |
| 缩放档变化 | 1 次 | dpr 变了，全部几何换算必须重算 |
| 拖动中 / 点击窗内控件 / 聚焦 / 覆盖充足的小拖动 | **0 次** | 纯平移（transform）在已截区域内**逐像素正确**，根本不需要新图 |

节流三件套：进行中互斥 + 1200ms 冷却 + 拖动静默门；换图先 `Image` 解码
再上画布（canvas 重设尺寸会清空内容，解码后同步重绘是原子的，不闪白）；
贴位优先用"解码期间最新 move 位置"，防旧坐标覆盖新坐标。

### 4.2 覆盖度判定（渲染层）

窗口物理矩形仍在真实（未外扩）捕获区内、四周余量 ≥320 物理像素 → 平移
即可。**贴屏幕边一侧除外**：外侧本就没有桌面可截，合成延伸即正确内容，
不算覆盖不足（否则窗口贴边时每次拖动结束都会误判需要重截）。

## 5. CSS 玻璃设计系统（LabPan §5 移植）

全部令牌见 `app/renderer/style.css`，要点：

```
圆角：--radius-xs 10 / --radius-sm 12 / --radius-m 14（按钮输入框）
      --radius-l 24（卡片）/ --radius-xl 28（弹窗）/ --window-radius 26
三层玻璃：--glass-soft（顶栏/侧栏/页签条）→ --glass（卡片）
          → --glass-strong（弹窗/下拉）；桌面透出时换 *-live 更透一档
边缘：--glass-border 亮色描边（浅色 rgba(255,255,255,.62)）
      + --glass-inner 顶部 1px 内高光（inset 0 1px 0 …）
阴影：浅色主题蓝调软阴影 0 12px 32px rgba(31,45,80,.10)（不用纯黑）
滤镜：--glass-filter（chrome 24px/饱和1.85~1.9x）与 --card-filter
      （卡片 16px/1.5x——卡片数量多，模糊半径收敛）
过渡：--transition 220ms cubic-bezier(0.22, 1, 0.36, 1)
```

性能纪律：`backdrop-filter` 只在顶层容器，绝不嵌套、不给列表逐项加；
侧栏内嵌套卡片用平实底色（--panel-2）；不透明窗口/降级态下玻璃底色用
加浓一档（backdrop-ready 类切换 *-live 与普通档）。

## 6. 外观调节（滑杆 + 记忆）

- **磨砂程度** 0~100 → `--frost-blur` = pct/100 × 42px（纯 CSS，实时）；
- **透明度** 0~100 → 雾面 alpha 在主题 `--fog-a-min/max` 间插值；
  令牌 RGB 与 alpha **分离**（`--fog-rgb` + `--fog-a`），滑杆与主题正交：
  ```css
  --window-fog: rgba(var(--fog-rgb), var(--fog-a, .58));
  ```
- localStorage 记忆（cc_alpha / cc_frost），重启恢复；
- **窗口透明开关**（重启生效）：transparent 只能创建时决定，主进程
  settings.json 持久化。

## 7. 降级链（任何一环失败都停在实底观感，无黑块无闪屏）

浏览器预览无桥 / koffi 缺失 / 截屏失败（含 DXGI 不可用的空缩略图守卫）/
设置关闭 → 不加 `backdrop-ready` 类 → 雾面用实底 `--bg`、窗口无圆角、
玻璃用加浓档底色；`@supports not (backdrop-filter…)` 再兜一层。
渲染层必须有浏览器预览桩（`if (!window.api) { window.api = {…} }`，
**不得用 const/let 声明 api**——contextBridge 注入的属性不可配置，
同名声明会整脚本 SyntaxError，所有按钮一起失效）。

## 8. 回归红线速查

1. 禁止任何截屏轮询 / 透明守护定时器（周期系统调用打断 DWM 合成 = 闪烁）；
2. 禁止聚焦时截屏；失焦判定只能用主进程 OS 级 blur；
3. 禁止无条件"拖动结束重截"——覆盖充足时平移已精确；
4. 所有窗口事件先过"边界真实变化"过滤再当触发器；
5. 坐标链上不许出现 `display.size`（DIP）当物理值、不许出现写死的
   physPerImgPx、不许主进程猜 dpr；
6. 图层定位符号永远是 `capture − window`；
7. IPC reason 端到端透传，任何一层不得覆盖。

## 9. 关键文件清单

| 文件 | 内容 |
|---|---|
| `app/main.js` | 透明窗口、capture-backdrop IPC（排除/节流/拖动门）、事件过滤与刷新调度、外观设置 IPC |
| `app/preload.js` | 桥：截屏、move/refresh 事件（带 reason）、外观、缩放、三键 |
| `app/renderer/backdrop.js` | 画布外扩、渲染层坐标换算、覆盖度判定、调度（静默/冷却/失焦） |
| `app/renderer/style.css` | 玻璃令牌体系、窗口壳/背景层/雾面层、降级链 |
| `app/renderer/index.html` | `#app-shell` 窗口壳 + `.window-backdrop`、设置页开关与滑杆 |
| `app/renderer/app.js` | 滑杆接线（CSS 变量 + localStorage）、预览桩 |
| `app/package.json` | 依赖 `koffi`（自窗排除专用，缺失仅降级不崩溃） |

## 10. 验证方法

- **坐标对齐**：`COPYCATCH_BACKDROP_DEBUG=<dir>` 启动 → 每次截屏落盘
  `backdrop.jpg`（截到的图）、`backdrop_meta.json`（几何元数据）、
  `applied.json`（渲染层实际贴位 + dpr）、`backdrop_log.jsonl`（每次
  截屏原因/每次事件转发与拦截）。人工核对：`appliedCss.x = (capX − winX)/dpr`
  且图层 CSS 宽 = `(imgW + 2·pad)·physPerImgPx / dpr`；
- **无闪烁**：静置 + 点按钮 + 小拖动，`backdrop_log.jsonl` 中 `capture-invoked`
  计数应只有 init（和真实失焦/大拖动）；切其他窗口再回来应恰好各一次 blur 截屏；
- **视觉**：渲染层目录 `python -m http.server` 浏览器打开（预览桩生效），
  注入 `backdrop-ready` 类 + 假 `--window-backdrop` 图可验收磨砂分层；
- **DPI**：必须 4K@200% 真机验证（本文 §3.3 红线 1/2 都是 200% 缩放才暴露）。

## 11. Tauri（Rust）移植对照（2026-12-29）

Windows 壳迁到 Tauri 2 后，本文的链路由 `app-tauri/src/backdrop.rs`（`#[cfg(windows)]`）
1:1 实现，**渲染层 `backdrop.js` 未改一行**（协议与调度完全复用）：

| 本文位置 | Electron 实现 | Tauri 实现 |
|---|---|---|
| §3.1 自窗排除 | koffi → `SetWindowDisplayAffinity` | `windows` crate 直调（同常量 `WDA_EXCLUDEFROMCAPTURE=0x11`，截前设/70ms/截后 `WDA_NONE`） |
| §3.2 截屏流水线 | `desktopCapturer.getSources`（DXGI 缩略图） | GDI `BitBlt(SRCCOPY\|CAPTUREBLT)` + `GetDIBits`；实测 GDI 路径同样吃 WDA 排除（差分验证无黑块），不需要 DXGI/WGC |
| §3.3 坐标换算 | `display.bounds × scaleFactor`（DIP→物理） | 全程物理：`EnumDisplaySettingsW`（显示器真实像素与原点）+ `GetClientRect`/`ClientToScreen`（窗口内容区），**彻底不碰 DIP** |
| §3.4 画布外扩 | `PAD_IMG=360` + `physPerImgPx=capW/imgW` | 同值同式 |
| §4 调度 | 主进程节流 + 拖动静默门 + 合成事件过滤 + 无 focus 触发器 | 同样三件套（互斥/1200ms 冷却/800ms 拖动静默门，单线程 debounce 无轮询）+ `WindowEvent::{Moved, Focused(false), Resized}` 接线 |
| §7 降级链 | 无桥/koffi 缺失/截屏失败 → 实底 | 几何/截屏/JPEG 任一失败或窗口非透明 → 返回 `null` → 不加 `backdrop-ready` → 实底 |
| §10 验证 | `COPYCATCH_BACKDROP_DEBUG` 落盘 | 同名同结构 + `COPYCATCH_BACKDROP_NO_EXCLUDE=1` 对照开关；脚本 `_bench/tauri_e2e_verify.py` / `_bench/tauri_frosted_shot.py` |

排障与回归红线（§8）全部照旧适用；实测数据见 `app-tauri/README.md`。
