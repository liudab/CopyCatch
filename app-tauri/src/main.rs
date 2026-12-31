#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! CopyCatch 桌面壳（Tauri 2）——Electron 版 `app/main.js + preload.js` 的对等实现。
//!
//! 设计要点（与 Electron 版逐项对齐，见 ARCHITECTURE §6）：
//! - **UI 零改动**：`ui/tauri-bridge.js` 用 `window.__TAURI__.core.invoke` 造出与
//!   preload 同形的 `window.api`，`app.js` / `backdrop.js` 原样复用。
//! - **引擎常驻服务**：复用 `copycatch_server.py` 的 stdin/stdout JSON-lines
//!   协议（ready / 请求 / 带 id 进度 / result）。POSIX 上以独立进程组派生，
//!   退出时整组收尸（RANSAC 池子进程同组）。
//! - **降级链**：server 不可用 → 单次 spawn 引擎（与 Electron 旧路径等价）。
//! - **原生磨砂**：macOS `NSVisualEffectView`（under-window），渲染层零截屏
//!   零调度（`html.mac-vibrancy` 让雾面转半透明）。
//! - **media 协议**：`media://localhost/<percent-encoded abs path>`，由本进程
//!   直接读盘返回（缩略图/证据图/叠加图）。

use serde_json::{json, Value};
use std::borrow::Cow;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Sender};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::http::Response;
use tauri::{AppHandle, Emitter, Manager, WebviewWindow};

/// Windows 透明磨砂截屏链（Phase 2）：`src/backdrop.rs`，仅 Windows 编译。
#[cfg(windows)]
mod backdrop;

/// 窗口创建时是否透明（磨砂链与 get_appearance 共用这个实际值）。
#[cfg(windows)]
fn window_transparent() -> bool {
    WINDOW_TRANSPARENT.load(Ordering::Relaxed)
}
#[cfg(not(windows))]
fn window_transparent() -> bool {
    false
}

const ZOOM_PRESETS: [f64; 10] = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0];
const ZOOM_MIN: f64 = 0.5;
const ZOOM_MAX: f64 = 4.0;
const SERVER_START_TIMEOUT: Duration = Duration::from_secs(20);
const SERVER_MAX_FAILURES: u32 = 2;
/// 窗口创建时是否透明（Electron 版 get-appearance 返回的就是这个实际值，
/// 不是设置值；Windows 上由 setup 按 settings 动态建窗决定）。
static WINDOW_TRANSPARENT: AtomicBool = AtomicBool::new(true);
/// 上次推给渲染层的最大化状态（resize 事件在拖拽/最大化/还原都会来，去重后再推）。
static LAST_MAXIMIZED: AtomicBool = AtomicBool::new(false);

// ---------------------------------------------------------------- 引擎常驻服务

struct Pending {
    id: String,
    done: Sender<Value>,
    progress_seen: bool,
}

struct Engine {
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    pending: Option<Pending>,
    ready: bool,
    ready_tx: Option<Sender<()>>,
    failures: u32,
    disabled: bool,
}

impl Engine {
    fn new() -> Self {
        Self {
            child: None,
            stdin: None,
            pending: None,
            ready: false,
            ready_tx: None,
            failures: 0,
            disabled: std::env::var("COPYCATCH_NO_SERVER").map(|v| v == "1").unwrap_or(false),
        }
    }
}

/// 全局运行时：引擎句柄 + AppHandle（进度事件与清理用）。
struct Runtime {
    engine: Mutex<Engine>,
    app: Mutex<Option<AppHandle>>,
    req_seq: Mutex<u64>,
}

type Shared = Arc<Runtime>;

impl Runtime {
    fn new() -> Self {
        Self {
            engine: Mutex::new(Engine::new()),
            app: Mutex::new(None),
            req_seq: Mutex::new(0),
        }
    }

    fn next_id(&self) -> String {
        let mut s = self.req_seq.lock().unwrap();
        *s += 1;
        format!("req-{}", *s)
    }

    fn app(&self) -> Option<AppHandle> {
        self.app.lock().unwrap().clone()
    }
}

/// 仓库根（开发态）：编译期已知；打包后以 resource_dir 为准。
fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Python 解释器：COPYCATCH_PY 覆盖；缺省 Windows=python，其余=python3
/// （与 Electron 版 `IS_WIN ? 'python' : 'python3'` 对齐）。
fn python_cmd() -> String {
    std::env::var("COPYCATCH_PY").unwrap_or_else(|_| {
        if cfg!(windows) { "python".to_string() } else { "python3".to_string() }
    })
}

fn exe_name() -> &'static str {
    if cfg!(windows) {
        "copycatch_server.exe"
    } else {
        "copycatch_server"
    }
}

/// 引擎查找根目录：Tauri 资源目录 → exe 所在目录（及其 resources\ 子目录，Inno 安装布局）
/// → 仓库根（开发态）。安装包里引擎与 CopyCatch.exe 同级（dist\ / dist_onedir\）。
fn search_roots(app: &AppHandle) -> Vec<PathBuf> {
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(dir) = app.path().resource_dir() {
        roots.push(dir);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            roots.push(dir.to_path_buf());
            roots.push(dir.join("resources"));
        }
    }
    roots.push(repo_root());
    roots
}

/// 常驻 server 的启动命令：bundle 内 onedir 优先，其次仓库 onedir，最后 python 脚本。
fn server_command(app: &AppHandle) -> Option<(PathBuf, Vec<String>)> {
    let roots = search_roots(app);

    for root in &roots {
        let onedir = root
            .join("dist_onedir")
            .join("copycatch_server")
            .join(exe_name());
        if onedir.exists() {
            return Some((onedir, Vec::new()));
        }
        let onefile = root.join("dist").join(exe_name());
        if onefile.exists() {
            return Some((onefile, Vec::new()));
        }
        let script = root.join("copycatch_server.py");
        if script.exists() {
            return Some((PathBuf::from(python_cmd()), vec![script.to_string_lossy().to_string()]));
        }
    }
    None
}

fn engine_command(app: &AppHandle) -> (PathBuf, Vec<String>) {
    let roots = search_roots(app);
    for root in &roots {
        let exe = root.join("dist").join(if cfg!(windows) {
            "copycatch_engine.exe"
        } else {
            "copycatch_engine"
        });
        if exe.exists() {
            return (exe, Vec::new());
        }
    }
    (PathBuf::from(python_cmd()),
     vec![repo_root().join("copycatch_engine.py").to_string_lossy().to_string()])
}

/// 派生常驻 server 并挂上 stdout 读取线程（协议分发）。
fn spawn_server(rt: &Shared, app: &AppHandle) -> Result<(), String> {
    let (cmd, prefix) = server_command(app).ok_or_else(|| "找不到引擎服务".to_string())?;

    let mut command = Command::new(&cmd);
    command
        .args(&prefix)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0); // 自成进程组长：退出时整组收 SIGTERM
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }

    let mut child = command.spawn().map_err(|e| {
        format!("引擎服务启动失败（{}）: {e}", cmd.display())
    })?;
    let stdout = child.stdout.take().ok_or("server stdout 不可用")?;
    let stderr = child.stderr.take();
    let stdin = child.stdin.take().ok_or("server stdin 不可用")?;

    let (ready_tx, ready_rx) = mpsc::channel::<()>();
    {
        let mut eng = rt.engine.lock().unwrap();
        eng.child = Some(child);
        eng.stdin = Some(stdin);
        eng.ready = false;
        eng.ready_tx = Some(ready_tx);
    }

    // stdout 协议分发：ready / 进度（带 id 且无 type）/ result / error
    let rt2 = Arc::clone(rt);
    std::thread::spawn(move || {
        let reader = BufReader::new(stdout);
        for line in reader.lines() {
            let Ok(line) = line else { break };
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let Ok(msg) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            let kind = msg.get("type").and_then(|v| v.as_str()).unwrap_or("");
            match kind {
                "ready" => {
                    let mut eng = rt2.engine.lock().unwrap();
                    eng.ready = true;
                    if let Some(tx) = eng.ready_tx.take() {
                        let _ = tx.send(());
                    }
                }
                "result" | "error" => {
                    let mut eng = rt2.engine.lock().unwrap();
                    if let Some(p) = eng.pending.take() {
                        let same = msg
                            .get("id")
                            .and_then(|v| v.as_str())
                            .map(|id| id == p.id)
                            .unwrap_or(true);
                        if same {
                            let _ = p.done.send(msg);
                            continue;
                        }
                        eng.pending = Some(p);
                    }
                }
                _ => {
                    if let Some(id) = msg.get("id").and_then(|v| v.as_str()) {
                        if let Some(app) = rt2.app() {
                            {
                                let mut eng = rt2.engine.lock().unwrap();
                                if let Some(p) = eng.pending.as_mut() {
                                    if p.id == id {
                                        p.progress_seen = true;
                                    }
                                }
                            }
                            let mut payload = msg.clone();
                            if let Some(obj) = payload.as_object_mut() {
                                obj.remove("id");
                                obj.remove("type");
                            }
                            let _ = app.emit("progress", payload);
                        }
                    }
                }
            }
        }
        // EOF：服务进程已退出
        let mut eng = rt2.engine.lock().unwrap();
        eng.child = None;
        eng.stdin = None;
        eng.ready = false;
        if let Some(p) = eng.pending.take() {
            let _ = p.done.send(json!({
                "ok": false, "error": "引擎服务意外退出（可继续操作，将自动重启或回退单次运行）"
            }));
        }
    });

    // stderr 尾部留作错误诊断（不阻塞）
    if let Some(err) = stderr {
        std::thread::spawn(move || {
            let reader = BufReader::new(err);
            for _ in reader.lines() { /* 丢弃：协议不走 stderr */ }
        });
    }

    match ready_rx.recv_timeout(SERVER_START_TIMEOUT) {
        Ok(()) => Ok(()),
        Err(_) => {
            let mut eng = rt.engine.lock().unwrap();
            eng.ready_tx = None;
            drop(eng);
            kill_engine(rt);
            Err("引擎服务启动超时".to_string())
        }
    }
}

/// 整组收尸：POSIX 上 server 是进程组长（负 pid），Windows 走 taskkill /T /F。
fn kill_tree(pid: u32) {
    #[cfg(unix)]
    unsafe {
        libc::kill(-(pid as i32), libc::SIGTERM);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .creation_flags(CREATE_NO_WINDOW)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

fn kill_engine(rt: &Shared) {
    let mut eng = rt.engine.lock().unwrap();
    if let Some(mut stdin) = eng.stdin.take() {
        let _ = stdin.flush();
    }
    if let Some(mut child) = eng.child.take() {
        let pid = child.id();
        kill_tree(pid);
        let _ = child.wait(); // 已收到 SIGTERM：等待回收，避免僵尸
    }
    eng.ready = false;
    eng.ready_tx = None;
    if let Some(p) = eng.pending.take() {
        let _ = p.done.send(json!({"ok": false, "error": "已停止"}));
    }
}

fn ensure_started(rt: &Shared, app: &AppHandle) -> Result<(), String> {
    {
        let mut eng = rt.engine.lock().unwrap();
        if eng.disabled {
            return Err("server 已禁用".to_string());
        }
        if eng.ready && eng.child.is_some() {
            return Ok(());
        }
        if eng.child.is_none() {
            eng.failures += 1;
            if eng.failures > SERVER_MAX_FAILURES {
                eng.disabled = true;
                return Err("server 连续启动失败，本会话改用单次运行".to_string());
            }
        }
    }
    spawn_server(rt, app)
}

/// 发一条请求并等待结果（阻塞；由 spawn_blocking 承载）。
fn request(rt: &Shared, args: Vec<String>) -> Result<Value, String> {
    let app = rt.app().ok_or("应用未就绪")?;
    if ensure_started(rt, &app).is_err() {
        // 降级：单次运行（server 不可用/启动失败）
        return run_once(&app, args);
    }
    let outdir = temp_dir_out();
    let id = rt.next_id();
    let (tx, rx) = mpsc::channel::<Value>();
    {
        let mut eng = rt.engine.lock().unwrap();
        if eng.pending.is_some() {
            return Ok(json!({"ok": false, "error": "已有任务在运行"}));
        }
        let mut full = args.clone();
        full.push("--outdir".to_string());
        full.push(outdir.to_string_lossy().to_string());
        eng.pending = Some(Pending {
            id: id.clone(),
            done: tx,
            progress_seen: false,
        });
        let line = json!({ "id": id, "args": full }).to_string();
        // 写管道放在独立作用域：stdin 的可变借用必须先结束，才能改 eng.pending
        let wrote = match eng.stdin.as_mut() {
            Some(stdin) => writeln!(stdin, "{line}").and_then(|_| stdin.flush()).is_ok(),
            None => false,
        };
        if !wrote {
            eng.pending = None;
            drop(eng);
            kill_engine(rt);
            return run_once(&app, args);
        }
    }
    let msg = rx.recv().map_err(|_| "引擎无响应".to_string())?;
    normalize_result(&msg, &outdir)
}

fn normalize_result(msg: &Value, outdir: &Path) -> Result<Value, String> {
    let ok = msg.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
    let out = msg
        .get("outdir")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .unwrap_or_else(|| outdir.to_string_lossy().to_string());
    if !ok {
        return Ok(json!({
            "ok": false, "outdir": out,
            "error": msg.get("error").and_then(|v| v.as_str()).unwrap_or("引擎执行失败")
        }));
    }
    let results = msg
        .get("resultsPath")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .unwrap_or_else(|| PathBuf::from(&out).join("results.json").to_string_lossy().to_string());
    if !Path::new(&results).exists() {
        return Ok(json!({"ok": false, "outdir": out, "error": format!("结果文件缺失: {results}")}));
    }
    Ok(json!({"ok": true, "outdir": out, "resultsPath": results}))
}

fn temp_dir_out() -> PathBuf {
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    std::env::temp_dir().join(format!("copycatch_{ms}"))
}

/// 降级路径：单次派生引擎（与 Electron 版 runEngineSpawn 等价）。
fn run_once(app: &AppHandle, args: Vec<String>) -> Result<Value, String> {
    let outdir = temp_dir_out();
    let (cmd, prefix) = engine_command(app);
    let mut command = Command::new(&cmd);
    command
        .args(&prefix)
        .args(&args)
        .arg("--outdir")
        .arg(&outdir)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000);
    }
    let mut child = command.spawn().map_err(|e| {
        format!("引擎启动失败（{}）: {e}", cmd.display())
    })?;
    if let Some(out) = child.stdout.take() {
        let app2 = app.clone();
        std::thread::spawn(move || {
            for line in BufReader::new(out).lines() {
                let Ok(line) = line else { break };
                if let Ok(msg) = serde_json::from_str::<Value>(line.trim()) {
                    let _ = app2.emit("progress", msg);
                }
            }
        });
    }
    let status = child.wait().map_err(|e| e.to_string())?;
    let results = outdir.join("results.json");
    if status.success() && results.exists() {
        Ok(json!({
            "ok": true, "outdir": outdir.to_string_lossy(),
            "resultsPath": results.to_string_lossy()
        }))
    } else {
        Ok(json!({"ok": false, "outdir": outdir.to_string_lossy(),
                  "error": format!("引擎退出码 {:?}", status.code())}))
    }
}

// ---------------------------------------------------------------- 设置

#[derive(serde::Serialize, serde::Deserialize, Clone)]
struct Settings {
    #[serde(rename = "zoomFactor", default = "one")]
    zoom: f64,
    #[serde(default = "t")]
    transparency: bool,
}

fn one() -> f64 {
    1.0
}
fn t() -> bool {
    true
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            zoom: 1.0,
            transparency: true,
        }
    }
}

fn settings_path(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .app_config_dir()
        .ok()
        .map(|d| d.join("settings.json"))
}

fn load_settings(app: &AppHandle) -> Settings {
    settings_path(app)
        .and_then(|p| std::fs::read_to_string(p).ok())
        .and_then(|s| serde_json::from_str(&s).ok())
        .filter(|s: &Settings| s.zoom >= ZOOM_MIN && s.zoom <= ZOOM_MAX)
        .unwrap_or_default()
}

/// Windows：首次启动从 Electron 壳的 userData 迁移设置。
/// Electron `%APPDATA%\<appName>\settings.json`，Tauri `%APPDATA%\<identifier>\settings.json`；
/// 两边 JSON 同形（zoomFactor / transparency），直接搬即可。只在目标文件不存在时执行。
#[cfg(windows)]
fn migrate_electron_settings(app: &AppHandle) {
    let Some(new_path) = settings_path(app) else { return };
    if new_path.exists() {
        return;
    }
    let Some(appdata) = std::env::var("APPDATA").ok().map(PathBuf::from) else { return };
    for name in ["CopyCatch", "copycatch"] {
        let old = appdata.join(name).join("settings.json");
        if !old.is_file() {
            continue;
        }
        let Ok(txt) = std::fs::read_to_string(&old) else { continue };
        let Ok(v) = serde_json::from_str::<Value>(&txt) else { continue };
        let zoom = v.get("zoomFactor").and_then(|x| x.as_f64()).unwrap_or(1.0);
        let s = Settings {
            zoom: if (ZOOM_MIN..=ZOOM_MAX).contains(&zoom) { zoom } else { 1.0 },
            transparency: v.get("transparency").and_then(|x| x.as_bool()).unwrap_or(true),
        };
        save_settings(app, &s);
        println!("[设置] 已从 Electron 迁移: {}", old.display());
        return;
    }
}

#[cfg(not(windows))]
fn migrate_electron_settings(_app: &AppHandle) {}

fn save_settings(app: &AppHandle, s: &Settings) {
    if let Some(p) = settings_path(app) {
        if let Some(dir) = p.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let tmp = p.with_extension("json.tmp");
        if std::fs::write(&tmp, serde_json::to_string_pretty(s).unwrap_or_default()).is_ok() {
            let _ = std::fs::rename(&tmp, &p);
        }
    }
}

// ---------------------------------------------------------------- 命令

fn window<R: tauri::Runtime>(app: &AppHandle<R>) -> Result<WebviewWindow<R>, String> {
    app.get_webview_window("main").ok_or("主窗口不存在".to_string())
}

#[tauri::command]
async fn select_source(app: AppHandle, kind: String) -> Result<Value, String> {
    use tauri_plugin_dialog::DialogExt;
    let win = window(&app).ok();
    let files;
    if kind == "dir" {
        let mut b = app.dialog().file();
        if let Some(w) = &win {
            b = b.set_parent(w);
        }
        files = b.blocking_pick_folder();
        Ok(json!(files.map(|p| p.to_string())))
    } else {
        let mut b = app.dialog().file().add_filter(
            "图片与文档",
            &[
                "jpg", "jpeg", "png", "webp", "gif", "bmp", "tif", "tiff", "jfif", "pdf",
                "docx", "pptx", "xlsx", "xlsm", "doc", "ppt", "xls",
            ],
        );
        if let Some(w) = &win {
            b = b.set_parent(w);
        }
        let picked = b.blocking_pick_files().unwrap_or_default();
        Ok(json!(picked
            .iter()
            .map(|p| p.to_string())
            .collect::<Vec<_>>()))
    }
}

#[tauri::command]
async fn run_detection(rt: tauri::State<'_, Shared>, opts: Value) -> Result<Value, String> {
    let rt = Arc::clone(&rt);
    tauri::async_runtime::spawn_blocking(move || {
        let input = opts.get("input").and_then(|v| v.as_str()).unwrap_or("");
        let modes: Vec<String> = opts
            .get("modes")
            .and_then(|v| v.as_array())
            .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
            .unwrap_or_default();
        let device = opts.get("device").and_then(|v| v.as_str()).unwrap_or("auto");
        let ncc = opts.get("nccThr").and_then(|v| v.as_f64()).unwrap_or(0.8);
        let inl = opts.get("minInliers").and_then(|v| v.as_i64()).unwrap_or(16);
        let mut args = vec![
            "--input".into(),
            input.to_string(),
            "--modes".into(),
            modes.join(","),
            "--device".into(),
            device.to_string(),
            "--ncc-thr".into(),
            format!("{ncc}"),
            "--min-inliers".into(),
            inl.to_string(),
        ];
        // 设置页选定的 TOML：只在路径存在时透传（引擎对不存在的配置文件直接报错退出）
        if let Some(cfg) = opts.get("config").and_then(|v| v.as_str()) {
            if !cfg.is_empty() && std::path::Path::new(cfg).is_file() {
                args.push("--config".into());
                args.push(cfg.to_string());
            }
        }
        // 数据核查运行时覆盖（设置页 → 这里 → 引擎 CLI）
        for (key, flag) in [
            ("excelMinRelation", "--excel-min-relation"),
            ("excelMinStats", "--excel-min-stats"),
            ("excelMinDrift", "--excel-min-drift"),
            ("excelMaxFindings", "--excel-max-findings"),
        ] {
            if let Some(v) = opts.get(key).and_then(|v| v.as_f64()) {
                if v.is_finite() && v > 0.0 {
                    args.push(flag.into());
                    args.push(format!("{}", v.round() as i64));
                }
            }
        }
        if opts.get("excelCsv").and_then(|v| v.as_bool()) == Some(true) {
            args.push("--excel-csv".into());
        }
        request(&rt, args)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn run_db_op(rt: tauri::State<'_, Shared>, opts: Value) -> Result<Value, String> {
    let rt = Arc::clone(&rt);
    tauri::async_runtime::spawn_blocking(move || {
        let db = opts.get("dbDir").and_then(|v| v.as_str()).unwrap_or("");
        let op = opts.get("op").and_then(|v| v.as_str()).unwrap_or("");
        let mut args: Vec<String> = vec!["--db".into(), db.to_string()];
        if let Some(cfg) = opts.get("config").and_then(|v| v.as_str()) {
            if !cfg.is_empty() && std::path::Path::new(cfg).is_file() {
                args.push("--config".into());
                args.push(cfg.to_string());
            }
        }
        match op {
            "import" => {
                args.push("--db-import".into());
                args.push(opts.get("input").and_then(|v| v.as_str()).unwrap_or("").to_string());
                if let Some(n) = opts.get("sourceName").and_then(|v| v.as_str()) {
                    args.push("--source-name".into());
                    args.push(n.to_string());
                }
                if let Some(s) = opts.get("sourceId").and_then(|v| v.as_str()) {
                    args.push("--source-id".into());
                    args.push(s.to_string());
                }
            }
            "sources" => args.push("--db-sources".into()),
            "detail" => {
                args.push("--db-source-detail".into());
                args.push(opts.get("sourceId").and_then(|v| v.as_str()).unwrap_or("").to_string());
            }
            "remove" => {
                args.push("--db-remove".into());
                args.push(opts.get("sourceId").and_then(|v| v.as_str()).unwrap_or("").to_string());
            }
            "verify" => args.push("--db-verify".into()),
            "query" => {
                args.push("--db-query".into());
                args.push(opts.get("input").and_then(|v| v.as_str()).unwrap_or("").to_string());
                args.push("--top-k".into());
                args.push(
                    opts.get("topK").and_then(|v| v.as_i64()).unwrap_or(8).to_string(),
                );
                args.push("--ncc-thr".into());
                args.push(
                    opts.get("nccThr")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(0.8)
                        .to_string(),
                );
                args.push("--min-inliers".into());
                args.push(
                    opts.get("minInliers")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(16)
                        .to_string(),
                );
            }
            "write-config" => {
                args.push("--write-config".into());
                args.push(opts.get("path").and_then(|v| v.as_str()).unwrap_or("").to_string());
            }
            other => return Ok(json!({"ok": false, "error": format!("未知库操作 {other}")})),
        }
        request(&rt, args)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn stop_detection(rt: tauri::State<'_, Shared>) -> Result<bool, String> {
    let rt = Arc::clone(&rt);
    tauri::async_runtime::spawn_blocking(move || {
        kill_engine(&rt);
        true
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn read_results(path: String) -> Result<Value, String> {
    let text = std::fs::read_to_string(&path).map_err(|e| e.to_string())?;
    serde_json::from_str(&text).map_err(|e| e.to_string())
}

#[tauri::command]
async fn read_text_file(path: String) -> Result<Value, String> {
    match std::fs::read_to_string(&path) {
        Ok(text) => Ok(json!({"ok": true, "text": text})),
        Err(e) => Ok(json!({"ok": false, "error": e.to_string()})),
    }
}

#[tauri::command]
async fn write_text_file(path: String, text: String) -> Result<Value, String> {
    match std::fs::write(&path, text) {
        Ok(()) => Ok(json!({"ok": true})),
        Err(e) => Ok(json!({"ok": false, "error": e.to_string()})),
    }
}

#[tauri::command]
async fn save_config_path(app: AppHandle, path: Option<String>) -> Result<Value, String> {
    use tauri_plugin_dialog::DialogExt;
    let mut b = app
        .dialog()
        .file()
        .set_title("选择或新建配置文件")
        .add_filter("TOML 配置", &["toml"])
        .set_file_name(path.unwrap_or_else(|| "copycatch.toml".into()));
    if let Ok(w) = window(&app) {
        b = b.set_parent(&w);
    }
    Ok(json!(b.blocking_save_file().map(|p| p.to_string())))
}

#[tauri::command]
async fn open_path(path: String) -> Result<Value, String> {
    #[cfg(target_os = "macos")]
    let status = Command::new("open").arg(&path).status();
    #[cfg(windows)]
    let status = {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        if std::path::Path::new(&path).is_dir() {
            Command::new("explorer").arg(&path).status()
        } else {
            // cmd /c start "" "<path>"：第一个空引号是窗口标题占位，路径整体加引号防空格
            Command::new("cmd")
                .raw_arg(format!("/C start \"\" \"{}\"", path.replace('"', "")))
                .creation_flags(CREATE_NO_WINDOW)
                .status()
        }
    };
    #[cfg(all(unix, not(target_os = "macos")))]
    let status = Command::new("xdg-open").arg(&path).status();
    match status {
        Ok(_) => Ok(json!("")),
        Err(e) => Ok(json!(e.to_string())),
    }
}

const WINDOW_ACTIONS: [&str; 3] = ["minimize", "toggle-maximize", "close"];

#[tauri::command]
async fn window_action(app: AppHandle, action: String) -> Result<bool, String> {
    if !WINDOW_ACTIONS.contains(&action.as_str()) {
        return Err(format!("未知的窗口动作：{action}"));
    }
    let w = window(&app)?;
    match action.as_str() {
        "minimize" => w.minimize().map_err(|e| e.to_string())?,
        "toggle-maximize" => {
            if w.is_maximized().unwrap_or(false) {
                w.unmaximize().map_err(|e| e.to_string())?
            } else {
                w.maximize().map_err(|e| e.to_string())?
            }
        }
        _ => w.close().map_err(|e| e.to_string())?,
    }
    Ok(true)
}

#[tauri::command]
async fn window_state(app: AppHandle) -> Result<Value, String> {
    let maximized = window(&app)
        .ok()
        .and_then(|w| w.is_maximized().ok())
        .unwrap_or(false);
    Ok(json!({"maximized": maximized}))
}

#[tauri::command]
async fn zoom(app: AppHandle, value: Option<f64>) -> Result<f64, String> {
    let w = window(&app)?;
    match value {
        // 读侧用设置值：Tauri 无 zoom 读取 API，且本应用缩放只由下拉驱动
        None => Ok(load_settings(&app).zoom),
        Some(z) => {
            if !(ZOOM_MIN..=ZOOM_MAX).contains(&z) {
                return Err(format!("zoom 必须是 {ZOOM_MIN}..{ZOOM_MAX} 之间的数：{z}"));
            }
            w.set_zoom(z).map_err(|e| e.to_string())?;
            #[cfg(windows)]
            backdrop_request(&app, "zoom", true);
            let mut s = load_settings(&app);
            s.zoom = z;
            save_settings(&app, &s);
            Ok(z)
        }
    }
}

#[tauri::command]
fn get_zoom_presets() -> Vec<f64> {
    ZOOM_PRESETS.to_vec()
}

/// 截取窗口背后的桌面（半分辨率 JPEG + 几何）。失败返回 null → 渲染层保持实底。
#[tauri::command]
async fn capture_backdrop(app: AppHandle, reason: Option<String>) -> Result<Value, String> {
    #[cfg(windows)]
    {
        let bd = app.state::<Arc<backdrop::Backdrop>>();
        let bd = Arc::clone(&bd);
        let reason = reason.unwrap_or_else(|| "refresh".to_string());
        tauri::async_runtime::spawn_blocking(move || {
            Ok(bd.capture(&app, &reason).unwrap_or(Value::Null))
        })
        .await
        .map_err(|e| e.to_string())?
    }
    #[cfg(not(windows))]
    {
        let _ = (app, reason);
        Ok(Value::Null)
    }
}

#[cfg(windows)]
fn backdrop_request(app: &AppHandle, reason: &str, force: bool) {
    if let Some(bd) = app.try_state::<Arc<backdrop::Backdrop>>() {
        bd.request_refresh(app, reason, force);
    }
}
#[cfg(windows)]
fn backdrop_moved(app: &AppHandle) {
    if let Some(bd) = app.try_state::<Arc<backdrop::Backdrop>>() {
        let bd = Arc::clone(&bd);
        bd.on_moved(app);
    }
}

#[tauri::command]
async fn get_appearance() -> Result<Value, String> {
    // 窗口创建时的实际值（不是设置值）：设置页据此显示"当前是否透明"
    Ok(json!({"transparency": WINDOW_TRANSPARENT.load(Ordering::Relaxed)}))
}

#[tauri::command]
async fn set_transparency(app: AppHandle, on: bool) -> Result<bool, String> {
    let mut s = load_settings(&app);
    s.transparency = on;
    save_settings(&app, &s);
    Ok(true)
}

// ---------------------------------------------------------------- media 协议

fn mime_for(path: &str) -> &'static str {
    let ext = path
        .rsplit('.')
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    match ext.as_str() {
        "png" => "image/png",
        "jpg" | "jpeg" | "jfif" => "image/jpeg",
        "webp" => "image/webp",
        "gif" => "image/gif",
        "bmp" => "image/bmp",
        "tif" | "tiff" => "image/tiff",
        "svg" => "image/svg+xml",
        "json" => "application/json",
        _ => "application/octet-stream",
    }
}

fn media_response(uri: &str) -> Response<Cow<'static, [u8]>> {
    // media://localhost/<percent-encoded absolute path>（macOS 形）。
    // 兼容 Windows 的 media.localhost 形态：取 '/' 之后的全部内容。
    // 兼容两种形态：macOS/WKWebView 的 media://localhost/<encoded>，
    // Windows/WebView2 的 http://media.localhost/<encoded>。
    let path_part = uri.splitn(2, "localhost").nth(1).unwrap_or(uri);
    let raw = path_part.trim_start_matches('/');
    // 先在编码态截断 query/fragment，再解码——否则路径里合法的 #/?（已被
    // encodeURIComponent 编成 %23/%3F）会在解码后被误裁。
    let raw = raw.split(['?', '#']).next().unwrap_or("");
    let clean = percent_encoding::percent_decode_str(raw)
        .decode_utf8_lossy()
        .to_string();
    match std::fs::read(&clean) {
        Ok(bytes) => Response::builder()
            .header("Content-Type", mime_for(&clean))
            .header("Access-Control-Allow-Origin", "*")
            .header("Cache-Control", "no-cache")
            .body(Cow::from(bytes))
            .unwrap(),
        Err(e) => Response::builder()
            .status(404)
            .header("Content-Type", "text/plain; charset=utf-8")
            .header("Access-Control-Allow-Origin", "*")
            .body(Cow::from(format!("media 读取失败: {e}").into_bytes()))
            .unwrap(),
    }
}

// ---------------------------------------------------------------- 入口

fn main() {
    let started = Instant::now();
    let shared: Shared = Arc::new(Runtime::new());
    let shared_setup = Arc::clone(&shared);

    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(Arc::clone(&shared));
    #[cfg(windows)]
    let builder = builder.manage(Arc::new(backdrop::Backdrop::new()));
    builder
        .register_uri_scheme_protocol("media", |_ctx, req| {
            media_response(&req.uri().to_string())
        })
        .on_page_load(move |_webview, _payload| {
            println!("[启动] 页面加载完成 {:.0}ms", started.elapsed().as_millis());
        })
        .setup(move |app| {
            let handle = app.handle().clone();
            *shared_setup.app.lock().unwrap() = Some(handle.clone());
            migrate_electron_settings(&handle);

            // Windows：窗口在 setup 里按 settings 动态创建——transparent 只能创建时决定，
            // conf 的 windows 数组在 tauri.windows.conf.json 里置空（macOS 仍走 conf）。
            #[cfg(windows)]
            let win_transparent = {
                let s = load_settings(&handle);
                if app.get_webview_window("main").is_some() {
                    true // conf 兜底建了窗（平台配置未生效）：按 conf 的 transparent:true
                } else {
                    match tauri::WebviewWindowBuilder::new(
                        app,
                        "main",
                        tauri::WebviewUrl::App("index.html".into()),
                    )
                    .title("CopyCatch 学术图源核查")
                    .inner_size(1480.0, 940.0)
                    .min_inner_size(1080.0, 720.0)
                    .center()
                    .decorations(false)
                    .transparent(s.transparency)
                    .visible(false)
                    .build()
                    {
                        Ok(_) => {
                            println!("[窗口] 已创建（transparent={}）", s.transparency);
                            s.transparency
                        }
                        Err(e) => {
                            println!("[窗口] 创建失败: {e}");
                            false
                        }
                    }
                }
            };
            #[cfg(windows)]
            WINDOW_TRANSPARENT.store(win_transparent, Ordering::Relaxed);
            #[cfg(not(windows))]
            WINDOW_TRANSPARENT.store(true, Ordering::Relaxed); // macOS conf 窗口恒 transparent

            // macOS 原生磨砂（under-window）：与 Electron 版 setVibrancy 等价
            #[cfg(target_os = "macos")]
            {
                use window_vibrancy::{apply_vibrancy, NSVisualEffectMaterial, NSVisualEffectState};
                if let Some(w) = app.get_webview_window("main") {
                    let settings = load_settings(&handle);
                    if settings.transparency {
                        match apply_vibrancy(
                            &w,
                            NSVisualEffectMaterial::UnderWindowBackground,
                            Some(NSVisualEffectState::Active),
                            None,
                        ) {
                            Ok(_) => println!("[磨砂] 原生 vibrancy 已应用"),
                            Err(e) => println!("[磨砂] vibrancy 失败（降级实底）: {e}"),
                        }
                    }
                }
            }

            // 标准菜单：无边框窗口下 Cmd+C/V/X/A、Cmd+Q 需要菜单项承载
            #[cfg(target_os = "macos")]
            {
                if let Ok(menu) = tauri::menu::Menu::default(app.handle()) {
                    let _ = app.set_menu(menu);
                }
            }

            // 恢复缩放档（页面加载前生效不跳档）
            let settings = load_settings(&handle);
            if let Some(w) = app.get_webview_window("main") {
                let _ = w.set_zoom(settings.zoom);
                let _ = w.show();
            }

            // 窗口尺寸服从工作区（DIP）：与 Electron 版一致
            if let Some(w) = app.get_webview_window("main") {
                if let Ok(Some(monitor)) = w.current_monitor() {
                    let scale = monitor.scale_factor();
                    let size = monitor.size().to_logical::<f64>(scale);
                    let target_w = (1480.0_f64).min((size.width - 16.0).max(640.0));
                    let target_h = (940.0_f64).min((size.height - 16.0).max(480.0));
                    let _ = w.set_size(tauri::LogicalSize::new(target_w, target_h));
                    let _ = w.center();
                }
            }

            println!("[启动] 桌面壳就绪 {:.0}ms", started.elapsed().as_millis());

            // ---- 端到端测试钩子（仅 COPYCATCH_E2E=1 时生效；生产路径零影响）
            // macOS 上 Tauri 无 CDP，验收改为：注入一次真实检测，把返回的
            // {ok, resultsPath} 写盘供 shell 断言；同时记录页面就绪时刻。
            if std::env::var("COPYCATCH_E2E").is_ok() {
                if let Some(w) = app.get_webview_window("main") {
                    let input = std::env::var("COPYCATCH_E2E_INPUT").unwrap_or_default();
                    let out = std::env::var("COPYCATCH_E2E_OUT")
                        .unwrap_or_else(|_| "/tmp/cc_e2e.json".to_string());
                    // 模式/设备可用环境变量覆盖，便于与 acceptance 基线逐位比对
                    // （基线：modes=intra,forensic device=auto + CC_MEM_PROFILE=high）
                    let modes = std::env::var("COPYCATCH_E2E_MODES").unwrap_or_else(|_| "intra".into());
                    let modes_js = serde_json::to_string(
                        &modes.split(',').filter(|m| !m.is_empty()).collect::<Vec<_>>(),
                    )
                    .unwrap_or_else(|_| "[]".into());
                    let device = std::env::var("COPYCATCH_E2E_DEVICE").unwrap_or_else(|_| "cpu".into());
                    std::thread::spawn(move || {
                        std::thread::sleep(Duration::from_millis(2500));
                        // 注入脚本：① 记录页面就绪 ② 跑一次真实检测 ③（可选）命令冒烟
                        let smoke = std::env::var("COPYCATCH_E2E_SMOKE").is_ok();
                        let js = format!(
                            r#"(async () => {{
  const boot = {{t: Date.now(), perf: performance.now(), dpr: devicePixelRatio,
    drag: !!document.querySelector('[data-tauri-drag-region]'),
    cls: document.documentElement.className, platform: window.api.platform}};
  // 进度事件必须在检测开始前挂上（server / 单次 spawn 两条路径都应推 progress）
  window.__prog = [];
  window.api.onProgress((m) => window.__prog.push(m));
  await window.api.writeTextFile({boot}, JSON.stringify(boot));
  let det;
  try {{ det = await window.api.runDetection({{input: {inp}, modes: {modes}, device: {dev}, nccThr: 0.8, minInliers: 16}}); }}
  catch (e) {{ det = {{error: String(e)}}; }}
  await window.api.writeTextFile({out}, JSON.stringify(det));
  if ({smoke}) {{
    const r = {{}};
    const t = async (k, fn) => {{ try {{ r[k] = await fn(); }} catch (e) {{ r[k] = 'ERR: ' + String(e); }} }};
    await t('getWindowState', () => window.api.getWindowState());
    await t('getZoom', () => window.api.getZoom());
    await t('getZoomPresets', () => window.api.getZoomPresets());
    await t('getAppearance', () => window.api.getAppearance());
    await t('mediaUrl', () => window.api.mediaUrl('D:/probe.png'));
    await t('writeTextFile', () => window.api.writeTextFile({smoke_tmp}, 'ok'));
    await t('readTextFile', () => window.api.readTextFile({smoke_tmp}));
    await t('setZoom', () => window.api.setZoom(1.25));
    await t('getZoomAfterSet', () => window.api.getZoom());
    await t('setZoomBack', () => window.api.setZoom(1));
    let results = null;
    await t('readResultsKeys', async () => {{
      if (!det || !det.resultsPath) return 'no resultsPath';
      results = await window.api.readResults(det.resultsPath);
      return Object.keys(results);
    }});
    // media 协议真往返：取第一张资产的媒体副本当 <img> 加载（WebView2 下验形态与读盘）
    await t('mediaImage', async () => {{
      const a = results && (results.assets || [])[0];
      if (!a) return 'no assets';
      const url = window.api.mediaUrl(a.path);
      return await new Promise((resolve) => {{
        const img = new Image();
        img.onload = () => resolve({{url: url.slice(0, 72), w: img.naturalWidth, h: img.naturalHeight}});
        img.onerror = () => resolve('ERR: 图片加载失败 ' + url.slice(0, 72));
        img.src = url;
        setTimeout(() => resolve('ERR: 加载超时 ' + url.slice(0, 72)), 10000);
      }});
    }});
    // window-state 事件：最大化/还原各推一次（去重后仍要有两次变化）
    await t('windowStateEvent', async () => {{
      const seen = [];
      window.api.onWindowState((p) => seen.push(p));
      await window.api.windowAction('toggle-maximize');
      await new Promise((r) => setTimeout(r, 900));
      await window.api.windowAction('toggle-maximize');
      await new Promise((r) => setTimeout(r, 900));
      return {{events: seen, state: await window.api.getWindowState()}};
    }});
    // 磨砂链：直接调一次截屏看 payload，再看渲染层是否进入 backdrop-ready
    await t('captureBackdrop', async () => {{
      const m = await window.api.captureBackdrop('refresh');
      if (!m) return null;
      return {{imgW: m.imgW, imgH: m.imgH, padImg: m.padImg,
               physPerImgPx: m.physPerImgPx,
               cap: [Math.round(m.capX), Math.round(m.capY), Math.round(m.capW), Math.round(m.capH)],
               realCap: [m.realCapX, m.realCapY, m.realCapW, m.realCapH],
               disp: [m.dispW, m.dispH], win: [m.winX, m.winY],
               dataUrlLen: m.dataUrl.length, debugDir: m.debugDir}};
    }});
    await t('backdropReady', async () => {{
      await new Promise((r) => setTimeout(r, 1500));
      const el = document.querySelector('.window-backdrop canvas');
      return {{ready: document.documentElement.classList.contains('backdrop-ready'),
               canvas: el ? [el.width, el.height] : null,
               cssX: getComputedStyle(document.documentElement).getPropertyValue('--backdrop-x'),
               cssY: getComputedStyle(document.documentElement).getPropertyValue('--backdrop-y'),
               dpr: window.devicePixelRatio}};
    }});
    await t('progressEvents', async () => ({{
      count: (window.__prog || []).length,
      stages: [...new Set((window.__prog || []).map((m) => m && m.stage))],
      first: (window.__prog || [])[0] || null,
      last: (window.__prog || [])[(window.__prog || []).length - 1] || null,
    }}));
    await t('stopDetection', () => window.api.stopDetection());
    await window.api.writeTextFile({smoke_out}, JSON.stringify(r));
  }}
}})()"#,
                            boot = serde_json::to_string(&format!("{out}.boot")).unwrap(),
                            inp = serde_json::to_string(&input).unwrap(),
                            modes = modes_js,
                            dev = serde_json::to_string(&device).unwrap(),
                            out = serde_json::to_string(&out).unwrap(),
                            smoke = smoke,
                            smoke_tmp = serde_json::to_string(&format!("{out}.tmp")).unwrap(),
                            smoke_out = serde_json::to_string(&format!("{out}.smoke")).unwrap(),
                        );
                        println!("[E2E] 注入检测: {input}");
                        let _ = w.eval(&js);
                    });
                }
            }

            Ok(())
        })
        .on_window_event(|window, event| match event {
            tauri::WindowEvent::Resized(_) => {
                // resize 在拖拽/最大化/还原都会来：只有状态真变了才推（渲染层启动时
                // 自己调 window_state 取初值，去重不会丢状态）
                let maximized = window.is_maximized().unwrap_or(false);
                if LAST_MAXIMIZED.swap(maximized, Ordering::Relaxed) != maximized {
                    let _ = window.app_handle().emit("window-state", json!({"maximized": maximized}));
                }
                // 磨砂链：按"真实变化"过滤 + 截屏中挂起（不再无条件 emit）
                #[cfg(windows)]
                backdrop_request(window.app_handle(), "resize", false);
            }
            tauri::WindowEvent::Moved(_) => {
                // 拖动：只转发真实位移给渲染层平移，不重截（拖动静默门在 Rust 侧）
                #[cfg(windows)]
                backdrop_moved(window.app_handle());
            }
            tauri::WindowEvent::Focused(false) => {
                // 失焦是主力刷新时机（注意力离开本窗口的瞬间换图不会被看见）；
                // 刻意没有 focus 触发器——重新聚焦重截就是点击闪烁的来源
                #[cfg(windows)]
                backdrop_request(window.app_handle(), "blur", true);
            }
            tauri::WindowEvent::CloseRequested { .. } => {
                window.app_handle().exit(0);
            }
            _ => {}
        })
        .invoke_handler(tauri::generate_handler![
            select_source,
            run_detection,
            run_db_op,
            stop_detection,
            read_results,
            read_text_file,
            write_text_file,
            save_config_path,
            open_path,
            window_action,
            window_state,
            zoom,
            get_zoom_presets,
            get_appearance,
            set_transparency,
            capture_backdrop,
        ])
        .build(tauri::generate_context!())
        .expect("构建桌面壳失败")
        .run(|app, event| {
            if let tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit = event {
                if let Some(rt) = app.try_state::<Shared>() {
                    kill_engine(&rt);
                }
            }
        });
}
