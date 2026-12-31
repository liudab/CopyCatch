//! Windows 透明磨砂截屏链（LabPan 方案从 Electron 移植到 Rust）。
//!
//! 1:1 对应 `app/main.js` 的 `capture-backdrop` / `backdrop-move` / `backdrop-refresh`
//! 与 `docs/UI复现说明.md` §3/§4 的红线：
//! - **只截窗口背后的桌面**：截前 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`，
//!   等 70ms 生效，截完恢复 `WDA_NONE`（不能用 WDA_MONITOR——截屏里会留黑块）。
//! - **几何全部用物理像素自算**：`EnumDisplaySettingsW` 取显示器真实像素与原点，
//!   `GetClientRect + ClientToScreen` 取窗口内容区真实位置；不碰 DIP
//!   （Electron 的 `display.size` 是 DIP，误当物理值用会整体差一个缩放系数）。
//! - **节流三件套**：进行中互斥 + 1200ms 冷却 + 拖动静默门 800ms；
//!   被拒的尝试不占冷却（否则拖动结束的补截会被顶掉）。
//! - **只转发"真实变化"**：截屏的排除属性切换会引发无位移的合成 move/resize，
//!   不滤掉会自激成"截屏→事件→再截屏"的周期闪烁。
//! - **无 focus 触发器**：重新聚焦重截就是点击闪烁的来源。
//! - 任何一环失败 → 返回 null，渲染层不加 `backdrop-ready`，雾面退回实底（降级链）。
//!
//! 排障：`COPYCATCH_BACKDROP_DEBUG=<dir>` 落 `backdrop_meta.json` / `backdrop.jpg`
//! / `backdrop_log.jsonl`（与 Electron 版同名同结构）。
#![cfg(windows)]

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::Engine as _;
use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager};

use windows::Win32::Foundation::{HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::{
    BitBlt, ClientToScreen, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject,
    EnumDisplaySettingsW, GetDC, GetDIBits, GetMonitorInfoW, MonitorFromWindow, ReleaseDC,
    SelectObject, BITMAPINFO, BITMAPINFOHEADER, CAPTUREBLT, DIB_RGB_COLORS,
    ENUM_CURRENT_SETTINGS, MONITORINFO, MONITORINFOEXW, MONITOR_DEFAULTTONEAREST, DEVMODEW,
    HGDIOBJ, HMONITOR, SRCCOPY,
};
use windows::Win32::UI::HiDpi::GetDpiForWindow;
use windows::Win32::UI::WindowsAndMessaging::{
    GetClientRect, SetWindowDisplayAffinity, WINDOW_DISPLAY_AFFINITY,
};

const BACKDROP_MARGIN_PX: f64 = 900.0; // 截屏向四周外扩的物理像素（×scaleFactor）
const BACKDROP_SETTLE_MS: u64 = 70; // 等 DWM 应用排除属性
const CAPTURE_MIN_INTERVAL_MS: u64 = 1200; // 两次截屏最小间隔
const DRAG_IDLE_MS: u64 = 800; // 最后一次真实移动后多久才算"停手"
const PAD_IMG: f64 = 360.0; // 渲染层画布四周再外扩的图像素
const THUMB_MAX_W: f64 = 2560.0; // 缩略图上限（Electron desktopCapturer 同值）
const JPEG_QUALITY: u8 = 78;
const WDA_NONE: u32 = 0x00;
const WDA_EXCLUDEFROMCAPTURE: u32 = 0x11;

/// 上一次截屏的几何（全部物理像素，显示器相对坐标），拖动平移与合成事件过滤用。
#[derive(Clone, Copy, Debug)]
struct LastCapture {
    disp_origin_x: i32,
    disp_origin_y: i32,
    wx: i32,
    wy: i32,
    ww: i32,
    wh: i32,
}

pub struct Backdrop {
    in_flight: AtomicBool,
    last_done_at: Mutex<Option<Instant>>,
    last_capture: Mutex<Option<LastCapture>>,
    last_move_bounds: Mutex<Option<(i32, i32)>>,
    last_move_at: Mutex<Option<Instant>>,
    refresh_queued: Mutex<Option<String>>,
    drag_tx: Mutex<Option<Sender<()>>>,
    debug_dir: Option<String>,
}

impl Backdrop {
    pub fn new() -> Self {
        Self {
            in_flight: AtomicBool::new(false),
            last_done_at: Mutex::new(None),
            last_capture: Mutex::new(None),
            last_move_bounds: Mutex::new(None),
            last_move_at: Mutex::new(None),
            refresh_queued: Mutex::new(None),
            drag_tx: Mutex::new(None),
            debug_dir: std::env::var("COPYCATCH_BACKDROP_DEBUG").ok().filter(|s| !s.is_empty()),
        }
    }

    fn log(&self, kind: &str, info: Value) {
        let Some(dir) = &self.debug_dir else { return };
        let _ = std::fs::create_dir_all(dir);
        let line = json!({"at": now_ms(), "kind": kind, "info": info});
        let path = PathBuf::from(dir).join("backdrop_log.jsonl");
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            use std::io::Write as _;
            let _ = writeln!(f, "{line}");
        }
    }

    fn hwnd(app: &AppHandle) -> Option<HWND> {
        let w = app.get_webview_window("main")?;
        w.hwnd().ok()
    }

    /// 拖动静默门：单线程 debounce（收到信号就重置 800ms 计时），到点补发一次 drag-end。
    fn arm_drag_gate(self: &Arc<Self>, app: &AppHandle) {
        let mut tx_slot = self.drag_tx.lock().unwrap();
        if tx_slot.is_none() {
            let (tx, rx) = mpsc::channel::<()>();
            *tx_slot = Some(tx);
            let rt = Arc::clone(self);
            let app = app.clone();
            std::thread::spawn(move || loop {
                // 等第一次移动信号
                if rx.recv().is_err() {
                    return;
                }
                // 之后的移动不断重置计时；静默 DRAG_IDLE_MS 才算停手
                loop {
                    match rx.recv_timeout(Duration::from_millis(DRAG_IDLE_MS)) {
                        Ok(()) => continue,
                        Err(RecvTimeoutError::Timeout) => break,
                        Err(RecvTimeoutError::Disconnected) => return,
                    }
                }
                *rt.last_move_at.lock().unwrap() = None;
                rt.request_refresh(&app, "drag-end", false);
            });
        }
        if let Some(tx) = tx_slot.as_ref() {
            let _ = tx.send(());
        }
    }

    /// 窗口移动：只转发真实位移（合成事件丢弃），并武装拖动静默门。
    pub fn on_moved(self: &Arc<Self>, app: &AppHandle) {
        let Some(geo) = Self::hwnd(app).and_then(|h| read_geo(h).ok()) else { return };
        {
            let mut last = self.last_move_bounds.lock().unwrap();
            if *last == Some((geo.win_x, geo.win_y)) {
                self.log("move-dropped-synthetic", json!(null));
                return;
            }
            *last = Some((geo.win_x, geo.win_y));
        }
        *self.last_move_at.lock().unwrap() = Some(Instant::now());
        self.arm_drag_gate(app);
        self.log("move-forwarded", json!({"x": geo.win_x, "y": geo.win_y}));
        // 推给渲染层的窗口位置必须是"显示器相对物理像素"（与截屏 payload 同坐标系）
        if let Some(lc) = *self.last_capture.lock().unwrap() {
            let _ = app.emit(
                "backdrop-move",
                json!({"winX": geo.abs_x - lc.disp_origin_x, "winY": geo.abs_y - lc.disp_origin_y}),
            );
        }
    }

    /// 重截请求：合成事件（边界与上次截屏完全相同）丢弃；截屏进行中先挂起。
    pub fn request_refresh(&self, app: &AppHandle, reason: &str, force: bool) {
        if !crate::window_transparent() {
            return;
        }
        if !force {
            if let (Some(lc), Some(geo)) = (
                *self.last_capture.lock().unwrap(),
                Self::hwnd(app).and_then(|h| read_geo(h).ok()),
            )
            {
                if geo.abs_x == lc.wx && geo.abs_y == lc.wy && geo.win_w == lc.ww && geo.win_h == lc.wh
                {
                    self.log("refresh-dropped-synthetic", json!({"reason": reason}));
                    return;
                }
            }
        }
        self.log("refresh-accepted", json!({"reason": reason, "force": force}));
        if self.in_flight.load(Ordering::Relaxed) {
            *self.refresh_queued.lock().unwrap() = Some(reason.to_string());
            return;
        }
        let _ = app.emit("backdrop-refresh", reason);
    }

    /// 截屏（阻塞；由 spawn_blocking 承载）。任何失败返回 None → 渲染层保持实底。
    pub fn capture(self: &Arc<Self>, app: &AppHandle, reason: &str) -> Option<Value> {
        self.log(
            "capture-invoked",
            json!({"reason": reason, "inFlight": self.in_flight.load(Ordering::Relaxed)}),
        );
        // 拖动静默门：最后一次真实移动后 800ms 内一律拒绝
        if let Some(t) = *self.last_move_at.lock().unwrap() {
            if t.elapsed() < Duration::from_millis(DRAG_IDLE_MS) {
                self.log("capture-rejected-dragging", json!(null));
                return None;
            }
        }
        if !crate::window_transparent() {
            return None;
        }
        if self.in_flight.load(Ordering::Relaxed) {
            return None;
        }
        if let Some(t) = *self.last_done_at.lock().unwrap() {
            if t.elapsed() < Duration::from_millis(CAPTURE_MIN_INTERVAL_MS) {
                return None;
            }
        }
        self.in_flight.store(true, Ordering::Relaxed);
        let out = self.capture_inner(app, reason);
        self.in_flight.store(false, Ordering::Relaxed);
        *self.last_done_at.lock().unwrap() = Some(Instant::now());
        // 截屏期间发生的真实变化补发一次刷新（渲染层冷却会自动隔开）
        if let Some(q) = self.refresh_queued.lock().unwrap().take() {
            self.log("refresh-queued-flush", json!({"reason": q}));
            if crate::window_transparent() {
                let _ = app.emit("backdrop-refresh", q);
            }
        }
        out
    }

    fn capture_inner(&self, app: &AppHandle, reason: &str) -> Option<Value> {
        let hwnd = Self::hwnd(app)?;
        // 排障对照开关：COPYCATCH_BACKDROP_NO_EXCLUDE=1 时**不**设排除属性，
        // 用来和正常路径做窗口区域差分，验证"截到的图里没有自家窗口"。
        let no_exclude = std::env::var("COPYCATCH_BACKDROP_NO_EXCLUDE")
            .map(|v| v == "1")
            .unwrap_or(false);
        // 排除属性先设、几何后读（紧贴采样时刻，避免拖动刚停时坐标错位）
        if !no_exclude {
            unsafe {
                let _ = SetWindowDisplayAffinity(hwnd, WINDOW_DISPLAY_AFFINITY(WDA_EXCLUDEFROMCAPTURE));
            }
        }
        std::thread::sleep(Duration::from_millis(BACKDROP_SETTLE_MS));
        let out = self.capture_geo(hwnd, reason);
        if !no_exclude {
            unsafe {
                let _ = SetWindowDisplayAffinity(hwnd, WINDOW_DISPLAY_AFFINITY(WDA_NONE));
            }
        }
        self.log("capture-exclude", json!({"excluded": !no_exclude}));
        out
    }

    fn capture_geo(&self, hwnd: HWND, reason: &str) -> Option<Value> {
        let geo = match read_geo(hwnd) {
            Ok(g) => g,
            Err(step) => {
                self.log("capture-geo-failed", json!({"step": step}));
                return None;
            }
        };
        let m = (BACKDROP_MARGIN_PX * geo.sf).round() as i32;
        let cap_x = (geo.win_x - m).max(0);
        let cap_y = (geo.win_y - m).max(0);
        let cap_w = (geo.phys_w).min(geo.win_x + geo.win_w + m) - cap_x;
        let cap_h = (geo.phys_h).min(geo.win_y + geo.win_h + m) - cap_y;
        if cap_w <= 0 || cap_h <= 0 {
            self.log("capture-rect-empty", json!({"capW": cap_w, "capH": cap_h}));
            return None;
        }
        // 缩略图限宽（Electron desktopCapturer 同策略：4K 全尺寸在部分机器要 1~3s）
        let kx = (THUMB_MAX_W / geo.phys_w as f64).min(1.0);
        let img_w = ((cap_w as f64 * kx / 2.0).round() as i32).max(1);
        let img_h = ((cap_h as f64 * kx / 2.0).round() as i32).max(1);

        let Some(bgra) = capture_region(&geo, cap_x, cap_y, cap_w, cap_h) else {
            self.log("capture-bitblt-failed", json!({"cap": [cap_x, cap_y, cap_w, cap_h]}));
            return None;
        };
        let rgb = downscale_bgra_to_rgb(&bgra, cap_w as usize, cap_h as usize, img_w as usize, img_h as usize);
        let Some(jpeg) = encode_jpeg(&rgb, img_w as u16, img_h as u16, JPEG_QUALITY) else {
            self.log("capture-jpeg-failed", json!({"w": img_w, "h": img_h}));
            return None;
        };
        self.log(
            "capture-ok",
            json!({"img": [img_w, img_h], "bytes": jpeg.len(), "cap": [cap_x, cap_y, cap_w, cap_h]}),
        );
        let b64 = base64::engine::general_purpose::STANDARD.encode(&jpeg);

        // 采样后再读一次窗口位置：截的是静态桌面，"窗口此刻在哪"才是要贴的位置
        let geo_now = read_geo(hwnd).ok();
        let geo_end = geo_now.as_ref().unwrap_or(&geo);
        let phys_per_img_px = cap_w as f64 / img_w as f64;

        *self.last_capture.lock().unwrap() = Some(LastCapture {
            disp_origin_x: geo.disp_origin_x,
            disp_origin_y: geo.disp_origin_y,
            wx: geo_end.abs_x,
            wy: geo_end.abs_y,
            ww: geo_end.win_w,
            wh: geo_end.win_h,
        });

        if let Some(dir) = &self.debug_dir {
            let _ = std::fs::create_dir_all(dir);
            let meta = json!({
                "at": now_ms(),
                "reason": reason,
                "display": {
                    "device": geo.device,
                    "originPhys": {"x": geo.disp_origin_x, "y": geo.disp_origin_y},
                    "sizePhys": {"width": geo.phys_w, "height": geo.phys_h},
                    "scaleFactor": geo.sf,
                    "dpi": geo.dpi,
                },
                "windowPhys": {"x": geo.win_x, "y": geo.win_y, "w": geo.win_w, "h": geo.win_h},
                "captureRectPhys": {"x": cap_x, "y": cap_y, "w": cap_w, "h": cap_h},
                "imageSize": {"w": img_w, "h": img_h},
                "physPerImgPx": phys_per_img_px,
                "windowPosPhysAfterSample": {"x": geo_end.win_x, "y": geo_end.win_y},
            });
            let _ = std::fs::write(PathBuf::from(dir).join("backdrop_meta.json"),
                                   serde_json::to_string_pretty(&meta).unwrap_or_default());
            let _ = std::fs::write(PathBuf::from(dir).join("backdrop.jpg"), &jpeg);
        }

        Some(json!({
            "dataUrl": format!("data:image/jpeg;base64,{b64}"),
            "imgW": img_w, "imgH": img_h, "padImg": PAD_IMG,
            "physPerImgPx": phys_per_img_px,
            // 有效捕获区（外扩后，显示器物理像素）——渲染层画布与此一一对应
            "capX": cap_x as f64 - PAD_IMG * phys_per_img_px,
            "capY": cap_y as f64 - PAD_IMG * phys_per_img_px,
            "capW": cap_w as f64 + PAD_IMG * phys_per_img_px * 2.0,
            "capH": cap_h as f64 + PAD_IMG * phys_per_img_px * 2.0,
            // 真实（未外扩）捕获区与显示器边界：渲染层覆盖度判定用
            "realCapX": cap_x, "realCapY": cap_y, "realCapW": cap_w, "realCapH": cap_h,
            "dispX": 0, "dispY": 0, "dispW": geo.phys_w, "dispH": geo.phys_h,
            "winX": geo_end.win_x, "winY": geo_end.win_y,
            "debugDir": self.debug_dir,
        }))
    }
}

// ---------------------------------------------------------------- 几何（全部物理像素）

struct Geo {
    device: String,
    disp_origin_x: i32,
    disp_origin_y: i32,
    phys_w: i32,
    phys_h: i32,
    /// 窗口内容区在屏幕上的绝对物理坐标
    abs_x: i32,
    abs_y: i32,
    /// 窗口内容区相对显示器原点的物理坐标
    win_x: i32,
    win_y: i32,
    win_w: i32,
    win_h: i32,
    dpi: u32,
    sf: f64,
}

fn read_geo(hwnd: HWND) -> Result<Geo, String> {
    unsafe {
        let mut rc = RECT::default();
        GetClientRect(hwnd, &mut rc).map_err(|_| "GetClientRect".to_string())?;
        let mut pt = POINT { x: 0, y: 0 };
        if !ClientToScreen(hwnd, &mut pt).as_bool() {
            return Err("ClientToScreen".into());
        }
        let hmon: HMONITOR = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
        let mut mi = MONITORINFOEXW::default();
        mi.monitorInfo.cbSize = std::mem::size_of::<MONITORINFOEXW>() as u32;
        // Win32 约定：传 MONITORINFOEXW 缓冲区（cbSize 已是 EX 尺寸），形参类型是 MONITORINFO*
        if !GetMonitorInfoW(hmon, &mut mi as *mut MONITORINFOEXW as *mut MONITORINFO).as_bool() {
            return Err("GetMonitorInfoW".into());
        }
        // 真实物理像素与原点：EnumDisplaySettingsW 不受进程 DPI 感知影响
        let mut dm = DEVMODEW::default();
        dm.dmSize = std::mem::size_of::<DEVMODEW>() as u16;
        // 设备名必须以 NUL 结尾：take_while 会把终止符丢掉，必须补回去
        // （否则 EnumDisplaySettingsW 越界读 → 偶发失败，正是"有时成功有时失败"的根因）
        let dev_w: Vec<u16> = mi
            .szDevice
            .iter()
            .copied()
            .take_while(|c| *c != 0)
            .chain(std::iter::once(0))
            .collect();
        let device = String::from_utf16_lossy(&dev_w[..dev_w.len().saturating_sub(1)]);
        let ok = EnumDisplaySettingsW(
            windows::core::PCWSTR(dev_w.as_ptr()),
            ENUM_CURRENT_SETTINGS,
            &mut dm,
        );
        if !ok.as_bool() {
            return Err("EnumDisplaySettingsW".into());
        }
        // dmPosition 在 DEVMODEW 的匿名 union 里（显示分支 = Anonymous2）
        let pos = dm.Anonymous1.Anonymous2.dmPosition;
        let dpi = GetDpiForWindow(hwnd);
        let sf = if dpi > 0 { dpi as f64 / 96.0 } else { 1.0 };
        Ok(Geo {
            device,
            disp_origin_x: pos.x,
            disp_origin_y: pos.y,
            phys_w: dm.dmPelsWidth as i32,
            phys_h: dm.dmPelsHeight as i32,
            abs_x: pt.x,
            abs_y: pt.y,
            win_x: pt.x - pos.x,
            win_y: pt.y - pos.y,
            win_w: rc.right - rc.left,
            win_h: rc.bottom - rc.top,
            dpi,
            sf,
        })
    }
}

// ---------------------------------------------------------------- 截屏（GDI）

/// 截显示器上 (x,y,w,h)（显示器相对物理坐标）的 BGRA 像素（自上而下）。
fn capture_region(geo: &Geo, x: i32, y: i32, w: i32, h: i32) -> Option<Vec<u8>> {
    unsafe {
        let hdc_screen = GetDC(None);
        if hdc_screen.0.is_null() {
            return None;
        }
        let hdc_mem = CreateCompatibleDC(Some(hdc_screen));
        if hdc_mem.0.is_null() {
            let _ = ReleaseDC(None, hdc_screen);
            return None;
        }
        let hbmp = CreateCompatibleBitmap(hdc_screen, w, h);
        if hbmp.0.is_null() {
            let _ = DeleteDC(hdc_mem);
            let _ = ReleaseDC(None, hdc_screen);
            return None;
        }
        let old = SelectObject(hdc_mem, HGDIOBJ(hbmp.0));
        // CAPTUREBLT：把分层窗口也画进来（否则透明/分层内容缺失）
        let rop = windows::Win32::Graphics::Gdi::ROP_CODE(SRCCOPY.0 | CAPTUREBLT.0);
        let ok = BitBlt(
            hdc_mem, 0, 0, w, h, Some(hdc_screen),
            geo.disp_origin_x + x, geo.disp_origin_y + y, rop,
        );
        let mut out = None;
        if ok.is_ok() {
            // GetDIBits 要求位图此刻**未被选入任何 DC**：先取消选择再取像素
            SelectObject(hdc_mem, old);
            let mut bmi = BITMAPINFO::default();
            bmi.bmiHeader = BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // 负值 = 自上而下
                biPlanes: 1,
                biBitCount: 32,
                biCompression: 0, // BI_RGB
                ..Default::default()
            };
            let mut buf = vec![0u8; (w as usize) * (h as usize) * 4];
            let lines = GetDIBits(
                hdc_mem, hbmp, 0, h as u32,
                Some(buf.as_mut_ptr() as *mut core::ffi::c_void),
                &mut bmi, DIB_RGB_COLORS,
            );
            if lines == h {
                out = Some(buf);
            }
        }
        let _ = DeleteObject(HGDIOBJ(hbmp.0));
        let _ = DeleteDC(hdc_mem);
        let _ = ReleaseDC(None, hdc_screen);
        out
    }
}

/// BGRA 全分辨率 → RGB 目标尺寸（面积平均；背景反正要模糊，画质损失不可见）。
fn downscale_bgra_to_rgb(src: &[u8], sw: usize, sh: usize, dw: usize, dh: usize) -> Vec<u8> {
    let mut out = vec![0u8; dw * dh * 3];
    for dy in 0..dh {
        let y0 = dy * sh / dh;
        let y1 = (((dy + 1) * sh) / dh).max(y0 + 1).min(sh);
        for dx in 0..dw {
            let x0 = dx * sw / dw;
            let x1 = (((dx + 1) * sw) / dw).max(x0 + 1).min(sw);
            let (mut r, mut g, mut b, mut n) = (0u32, 0u32, 0u32, 0u32);
            for y in y0..y1 {
                let row = y * sw * 4;
                for x in x0..x1 {
                    let i = row + x * 4;
                    b += src[i] as u32;
                    g += src[i + 1] as u32;
                    r += src[i + 2] as u32;
                    n += 1;
                }
            }
            let o = (dy * dw + dx) * 3;
            if n > 0 {
                out[o] = (r / n) as u8;
                out[o + 1] = (g / n) as u8;
                out[o + 2] = (b / n) as u8;
            }
        }
    }
    out
}

fn encode_jpeg(rgb: &[u8], w: u16, h: u16, quality: u8) -> Option<Vec<u8>> {
    let mut buf = Vec::new();
    let enc = jpeg_encoder::Encoder::new(&mut buf, quality);
    enc.encode(rgb, w, h, jpeg_encoder::ColorType::Rgb).ok()?;
    Some(buf)
}

fn now_ms() -> u128 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}
