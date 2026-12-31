'use strict';
/* 透明磨砂背景层（LabPan《UI复现说明》§3 的 Electron 移植）。
   主进程截取窗口背后的桌面（半分辨率 JPEG）→ 本模块把它画进外扩画布铺满
   .window-backdrop 图层；磨砂/压暗全部由 CSS 完成，与窗口焦点无关。

   几何换算全部在本层完成（"自己换算"）：主进程只给「显示器物理像素」原始值
   （捕获区已按画布外扩量同步扩边），本层用自己实测的 devicePixelRatio 折算
   CSS 偏移——主进程不猜 dpr，zoom 档怎么变都不会漂。

   画布外扩（九宫格边缘延伸，四周 720 物理像素）：窗口贴屏幕边、或拖动后旧图
   平移时，磨砂层始终覆盖全窗口、边缘不淡出（blur 采样越界才淡出，外扩把淡出
   区推到窗口外）。

   调度纪律（§3.4 / §8 回归红线 —— 禁止任何轮询，也禁止事件自激循环）：
   - 拖动中：move 高频事件 rAF 合并，只改 transform（GPU 合成，不重截）；
   - 重截时机（按需，2026-10-20 用户方案）：**失焦时**（注意力离开本窗口的
     瞬间，换图不会被看见；任何点其他窗口/桌面都触发）＋**覆盖不足时**
     （大幅拖动/窗口变大超出已截余量，纯平移不再正确）＋**缩放档变化**＋
     启动一次。点击/聚焦/普通拖动零截屏；
   - 截屏有进行中互斥 + 冷却（getSources 部分机器一次 1~3s）；主进程另有
     拖动静默门（最后一次真实移动 800ms 内拒绝截屏）；
   - 换图先解码再上画布；贴位优先用"采样后重读"的窗口位置，若解码期间又有
     move 事件（更新的位置），用最新值——杜绝旧坐标覆盖新坐标。

   降级链（§7）：无桥 / 主进程不支持 / 截屏失败 → 不加 backdrop-ready 类，
   CSS 雾面退回实底，界面与实底窗口完全一致。 */
(function () {
  if (!window.api || typeof window.api.captureBackdrop !== 'function') return;
  const root = document.documentElement;

  const QUIESCE_MS = 350;     // move 事件流静默多久算"停手"
  const COOLDOWN_MS = 1500;   // 两次截屏最小间隔（配合主进程节流）

  const layer = document.querySelector('.window-backdrop');
  let canvas = layer ? layer.querySelector('canvas') : null;
  if (layer && !canvas) {
    canvas = document.createElement('canvas');
    canvas.style.display = 'block';
    layer.appendChild(canvas);
  }

  let geo = null;             // { capX, capY }（外扩后，物理像素）
  let realRect = null;        // 真实（未外扩）捕获区——覆盖度判定
  let dispRect = null;        // 显示器物理边界——贴边一侧外侧无桌面，不算覆盖不足
  let latestWin = null;       // 最近一次 move 的窗口物理坐标
  let lastPos = null;         // 最近一次贴位坐标（无 move 时的回退）
  let moveSeq = 0;            // move 事件序号（截屏期间是否有更新的位置）
  let seqAtCaptureStart = 0;

  let inFlight = false;
  let lastDoneAt = 0;
  let lastMoveAt = 0;
  let timer = 0;
  let raf = 0;
  let pendingReason = 'init';   // 排障：本次重截由谁触发（move-settle/refresh/focus/init）

  function loadImage(url) {
    return new Promise((resolve) => {
      const im = new Image();
      im.onload = () => resolve(im);
      im.onerror = () => resolve(null);
      im.src = url;
    });
  }

  function place(winX, winY) {
    if (!geo) return;
    lastPos = { winX, winY };
    const dpr = window.devicePixelRatio || 1;
    const s = root.style;
    // 图层定位 = 捕获区原点 - 窗口原点（LabPan §3.3：capture_x - window_x）：
    // 让「桌面物理 winX」精确落在窗口 CSS 0 处。符号写反 = 整图偏移 2×窗口位置，
    // 且窗口左上永远盖不满（2026-10-20 用户实测"坐标不对+边缘不满"的根因）。
    s.setProperty('--backdrop-x', ((geo.capX - winX) / dpr).toFixed(1) + 'px');
    s.setProperty('--backdrop-y', ((geo.capY - winY) / dpr).toFixed(1) + 'px');
  }

  // 覆盖度：窗口（物理矩形）是否仍在真实捕获区内且四周留有余量。成立则
  // 纯平移即逐像素正确，无需重截——一切"没必要"的截屏（=闪烁）都从这里省掉。
  // 贴屏幕边一侧除外：外侧本就没有桌面可截，合成延伸就是正确内容。
  const COVERAGE_GAP_PX = 320;
  function coverageOk(winX, winY) {
    if (!realRect || !dispRect) return false;
    const dpr = window.devicePixelRatio || 1;
    const w = Math.round(window.innerWidth * dpr);
    const h = Math.round(window.innerHeight * dpr);
    const left = winX - realRect.x >= COVERAGE_GAP_PX || realRect.x <= dispRect.x;
    const top = winY - realRect.y >= COVERAGE_GAP_PX || realRect.y <= dispRect.y;
    const right = realRect.x + realRect.w - (winX + w) >= COVERAGE_GAP_PX
      || realRect.x + realRect.w >= dispRect.x + dispRect.w;
    const bottom = realRect.y + realRect.h - (winY + h) >= COVERAGE_GAP_PX
      || realRect.y + realRect.h >= dispRect.y + dispRect.h;
    return left && top && right && bottom;
  }

  async function applyMeta(m) {
    const img = await loadImage(m.dataUrl);
    if (!img) return;
    const p = m.padImg;
    const w = m.imgW, h = m.imgH;
    canvas.width = w + p * 2;
    canvas.height = h + p * 2;
    const ctx = canvas.getContext('2d');
    // 九宫格边缘延伸（clamp）：中間原图，四边拉伸最外 1 行/列，四角拉伸角点
    ctx.drawImage(img, 0, 0, w, h, p, p, w, h);
    ctx.drawImage(img, 0, 0, w, 1, p, 0, w, p);                     // 上
    ctx.drawImage(img, 0, h - 1, w, 1, p, p + h, w, p);             // 下
    ctx.drawImage(img, 0, 0, 1, h, 0, p, p, h);                     // 左
    ctx.drawImage(img, w - 1, 0, 1, h, p + w, p, p, h);             // 右
    ctx.drawImage(img, 0, 0, 1, 1, 0, 0, p, p);                     // 左上
    ctx.drawImage(img, w - 1, 0, 1, 1, p + w, 0, p, p);             // 右上
    ctx.drawImage(img, 0, h - 1, 1, 1, 0, p + h, p, p);             // 左下
    ctx.drawImage(img, w - 1, h - 1, 1, 1, p + w, p + h, p, p);     // 右下

    const dpr = window.devicePixelRatio || 1;
    // 画布 1 图像素 = physPerImgPx 物理像素；CSS 尺寸 = 物理 ÷ dpr
    canvas.style.width = ((w + p * 2) * m.physPerImgPx / dpr).toFixed(1) + 'px';
    canvas.style.height = ((h + p * 2) * m.physPerImgPx / dpr).toFixed(1) + 'px';

    geo = { capX: m.capX, capY: m.capY };
    realRect = { x: m.realCapX, y: m.realCapY, w: m.realCapW, h: m.realCapH };
    dispRect = { x: m.dispX, y: m.dispY, w: m.dispW, h: m.dispH };
    // 贴位：优先 move 事件里更新的位置（截屏/解码期间窗口又动过），
    // 否则用主进程采样后重读的位置
    const pos = (moveSeq !== seqAtCaptureStart && latestWin) ? latestWin : m;
    place(pos.winX, pos.winY);
    root.classList.add('backdrop-ready');   // 截图就绪后淡入，避免闪白

    if (m.debugDir && typeof window.api.writeTextFile === 'function') {
      const cssX = (m.capX - pos.winX) / dpr, cssY = (m.capY - pos.winY) / dpr;
      window.api.writeTextFile(m.debugDir + '/applied.json', JSON.stringify({
        at: new Date().toISOString(),
        dpr, windowPosPhys: { x: pos.winX, y: pos.winY },
        capturePhys: { x: m.capX, y: m.capY, w: m.capW, h: m.capH },
        appliedCss: { x: cssX, y: cssY,
          w: (m.imgW + m.padImg * 2) * m.physPerImgPx / dpr,
          h: (m.imgH + m.padImg * 2) * m.physPerImgPx / dpr },
        usedLatestMove: moveSeq !== seqAtCaptureStart,
        viewportCss: { w: window.innerWidth, h: window.innerHeight },
      }, null, 2)).catch(() => {});
    }
  }

  async function attemptRefresh() {
    if (inFlight) { schedule(QUIESCE_MS); return; }
    if (Date.now() - lastMoveAt < QUIESCE_MS) { schedule(QUIESCE_MS); return; }  // 拖动未停手不截
    const wait = COOLDOWN_MS - (Date.now() - lastDoneAt);
    if (wait > 0) { schedule(wait); return; }
    // 按需截屏：失焦（新鲜度，不受覆盖度约束）与缩放档变化必须重截；
    // 其余仅当覆盖不足（窗口移出已截区域余量）才重截。覆盖充足 = 纯平移
    // 已逐像素正确，不截屏不闪烁。
    const reason = pendingReason;
    const pos = latestWin || lastPos;
    if (reason !== 'zoom' && reason !== 'blur'
        && pos && coverageOk(pos.winX, pos.winY)) {
      pendingReason = 'refresh';
      return;
    }
    inFlight = true;
    seqAtCaptureStart = moveSeq;
    try {
      const m = await window.api.captureBackdrop(pendingReason);
      if (m && m.dataUrl) {
        await applyMeta(m);
        lastDoneAt = Date.now();   // 只有真正换图才占用冷却；被拖动门拒绝的
                                    // null 不占用，否则拖动结束的补截会被顶掉
      }
    } catch { /* 静默失败：保持当前背景（降级链） */ }
    inFlight = false;
    pendingReason = 'refresh';
  }

  function schedule(delay, reason) {
    if (reason) pendingReason = reason;
    clearTimeout(timer);
    timer = setTimeout(attemptRefresh, delay);
  }

  // 拖动：rAF 合并平移（transform，GPU 合成不重排）；停手静默后重截一次
  window.api.onBackdropMove(function (v) {
    lastMoveAt = Date.now();
    latestWin = v;
    moveSeq += 1;
    if (raf) return;
    raf = requestAnimationFrame(function () {
      raf = 0;
      if (latestWin) place(latestWin.winX, latestWin.winY);
    });
    schedule(QUIESCE_MS, 'move-settle');
  });
  window.api.onBackdropRefresh(function (reason) {
    // 透传主进程的原因（blur/zoom/drag-end/resize）——写死 'refresh' 会把
    // 失焦/缩放的"必须截"降级成覆盖度判定（覆盖充足即跳过），2026-10-20 实测
    schedule(QUIESCE_MS, reason || 'refresh');
  });

  // 失焦截屏的触发在主进程 win.on('blur')（OS 级窗口失焦）。不要在渲染层
  // window 上捕获 blur：capture 阶段会收到页内所有元素的元素级 blur（点按钮
  // 时上一个焦点控件失焦就会被误判为窗口失焦，2026-10-20 用户实测）。

  // 最大化时收起 CSS 圆角（透明窗口的圆角是 CSS 画的，最大化要贴满屏幕）
  window.api.onWindowState(function (s) {
    root.classList.toggle('maximized', !!s.maximized);
  });

  setTimeout(schedule.bind(null, QUIESCE_MS), 900);   // 启动首帧后一次（LabPan §3.4）
})();
