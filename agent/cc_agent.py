#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CopyCatch agent 桥（stdlib-only）

给 coding agent / 脚本用的稳定入口：定位引擎 → 跑一次检测 → 读 results.json →
产出人可读报告与精简摘要。**不 import 引擎的任何模块**（numpy/cv2/cc_* 都不要），
所以在只有 CopyCatch 引擎（exe 或源码）而没有引擎依赖的机器上也能跑。

子命令::

    doctor                      环境自检（引擎、Python、可选依赖、安装指引）
    analyze  --input <路径>     单批检测（图内重复 / 图间相似 / 取证 / 数据核查）
    query    --db <库> --image <图>   特征库以图查重
    library  --db <库> <op>     库运维：import / sources / detail / remove / verify
    report   --results <json>   只重生成报告（不重跑引擎）

退出码（agent 可据此分支）::

    0   成功（有无发现都是 0；发现写在报告里）
    2   用法错误（含引擎 argparse 的参数错误、写操作缺 --confirm）
    3   输入不存在 / 格式不支持
    4   找不到引擎（附安装指引）
    5   引擎失败或超时（附 engine.log 尾部与路径）
    6   results.json 缺失或无法解析
    7   报告生成失败
    10  仅当显式 --fail-on-verified 且存在 verified 发现

硬约束：桥**只读** results.json，不改引擎输出（acceptance 的规范化摘要比对不能破）；
默认 `--device cpu`（GPU/CPU 在压线边界簇上结果可能不同）；outdir 强制绝对路径
（相对路径会让 results 里的 media 路径缺盘符）。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cc_report  # noqa: E402  同目录（skill 分发时两份一起拷）

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_INPUT = 3
EXIT_NO_ENGINE = 4
EXIT_ENGINE = 5
EXIT_RESULTS = 6
EXIT_REPORT = 7
EXIT_VERIFIED = 10

KNOWN_MODES = ("intra", "simil", "forensic", "excel")
WRITE_OPS = ("import", "remove")

# 引擎相对 home 的候选位置（Windows 安装布局：<安装目录>\dist\copycatch_engine.exe）
ENGINE_REL = (
    os.path.join("dist", "copycatch_engine.exe"),
    "copycatch_engine.exe",
    os.path.join("dist", "copycatch_engine"),
    "copycatch_engine",
    "copycatch_engine.py",
)

# 源码模式的可选依赖（doctor 探测用）
REQUIRED_MODS = ("numpy", "cv2", "PIL", "fitz")
OPTIONAL_MODS = ("faiss", "c2pa", "onnxruntime", "torch", "mcp")

_PROBE = (
    "import json,sys\n"
    "mods=sys.argv[1:]\n"
    "out={}\n"
    "for m in mods:\n"
    "    try:\n"
    "        mod=__import__(m)\n"
    "        out[m]={'ok':True,'version':str(getattr(mod,'__version__','') or '')}\n"
    "    except Exception as e:\n"
    "        out[m]={'ok':False,'error':type(e).__name__+': '+str(e)[:120]}\n"
    "print(json.dumps(out,ensure_ascii=False))\n"
)


# ---------------------------------------------------------------- 输出

def _reconfigure_streams():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  老版本/被替换的流，忽略
            pass


def _say(msg):
    print(f"[cc_agent] {msg}", flush=True)


def _err(msg):
    print(f"[cc_agent] 错误：{msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 引擎发现

def _agent_config():
    """~/.copycatch/agent.json（可选）：{"home": "...", "engine": "...", "python": "..."}"""
    p = os.path.join(os.path.expanduser("~"), ".copycatch", "agent.json")
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _known_install_dirs():
    """已知安装位置。macOS 布局未验证 → 不猜路径，doctor 里报 unknown。"""
    dirs = []
    if os.name == "nt":
        for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env)
            if base:
                dirs.append(os.path.join(base, "CopyCatch"))
                dirs.append(os.path.join(base, "Programs", "CopyCatch"))
    return dirs


def _engine_in_dir(d):
    for rel in ENGINE_REL:
        p = os.path.join(d, rel)
        if os.path.isfile(p):
            return p
    return None


def _repo_dev_engine():
    """开发态：从桥所在目录或 cwd 向上找 copycatch_engine.py。"""
    for start in (_HERE, os.getcwd()):
        cur = os.path.abspath(start)
        for _ in range(8):
            p = os.path.join(cur, "copycatch_engine.py")
            if os.path.isfile(p):
                return p
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return None


def find_engine(explicit=None):
    """返回 {"kind","path","source","home"} 或 None。

    顺序：显式/环境变量 → COPYCATCH_HOME → ~/.copycatch/agent.json →
    已知安装目录 → PATH → 仓库开发态。
    """
    cands = []
    if explicit:
        cands.append(("arg:--engine", explicit))
    env = os.environ.get("COPYCATCH_AGENT_ENGINE")
    if env:
        cands.append(("env:COPYCATCH_AGENT_ENGINE", env))
    cfg = _agent_config()
    if cfg.get("engine"):
        cands.append(("config:~/.copycatch/agent.json", str(cfg["engine"])))
    home = os.environ.get("COPYCATCH_HOME")
    if home:
        cands.append(("env:COPYCATCH_HOME", None, home))
    if cfg.get("home"):
        cands.append(("config:~/.copycatch/agent.json#home", None, str(cfg["home"])))
    for d in _known_install_dirs():
        cands.append(("known-install", None, d))

    for item in cands:
        source = item[0]
        if len(item) == 2:
            p = item[1]
            if p and os.path.isfile(p):
                return _engine_info(p, source, None)
            continue
        d = item[2]
        p = _engine_in_dir(d) if d else None
        if p:
            return _engine_info(p, source, d)

    for name in ("copycatch_engine", "copycatch_engine.exe"):
        p = shutil.which(name)
        if p:
            return _engine_info(p, "path", None)

    p = _repo_dev_engine()
    if p:
        return _engine_info(p, "repo-dev", os.path.dirname(p))
    return None


def _engine_info(path, source, home):
    path = os.path.abspath(path)
    kind = "py" if path.lower().endswith(".py") else "exe"
    return {"kind": kind, "path": path, "source": source,
            "home": os.path.abspath(home) if home else None}


def _python_for_engine(engine=None):
    """源码模式用哪个 Python：COPYCATCH_PYTHON → 桥自己的解释器 → PATH。"""
    env = os.environ.get("COPYCATCH_PYTHON")
    if env:
        return env, "env:COPYCATCH_PYTHON"
    if engine and engine.get("kind") == "py":
        cfg = _agent_config()
        if cfg.get("python"):
            return str(cfg["python"]), "config:~/.copycatch/agent.json"
    if sys.executable:
        return sys.executable, "bridge-python"
    for name in ("python3", "python"):
        p = shutil.which(name)
        if p:
            return p, f"path:{name}"
    return None, None


def _engine_cmd(engine, python, args):
    if engine["kind"] == "py":
        if not python:
            raise RuntimeError("源码模式需要 Python，但未找到可用解释器"
                               "（设 COPYCATCH_PYTHON 或把 python 放进 PATH）")
        return [python, engine["path"], *args]
    return [engine["path"], *args]


def _engine_fingerprint(engine, python):
    fp = {"kind": engine["kind"], "path": engine["path"], "source": engine["source"]}
    try:
        st = os.stat(engine["path"])
        fp["size"] = st.st_size
        fp["mtime"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
    except OSError:
        pass
    if engine["kind"] == "py" and python:
        fp["python"] = python
    return fp


# ---------------------------------------------------------------- 跑引擎

def _tail(path, n=2000):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        return data[-n:]
    except Exception:  # noqa: BLE001
        return ""


def _kill_tree(proc):
    """超时后杀整棵进程树：引擎用 multiprocessing 池，只杀父进程会留下孤儿 worker。"""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=30)
            return
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _run_engine(cmd, outdir, timeout):
    """跑引擎；stdout/stderr 全落 <outdir>/engine.log（stdout 会被 print 污染，不可解析）。"""
    log_path = os.path.join(outdir, "engine.log")
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")   # 只影响 stdio，不动文件系统编码
    started = time.time()

    def _res(rc, **kw):
        d = {"rc": rc, "timeout": False, "log": log_path,
             "seconds": round(time.time() - started, 2)}
        d.update(kw)
        return d

    try:
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen(
                cmd, stdout=log, stderr=subprocess.STDOUT, env=env, cwd=outdir,
                start_new_session=(os.name != "nt"),
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                               if os.name == "nt" else 0))
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                try:
                    proc.wait(timeout=30)
                except Exception:  # noqa: BLE001
                    pass
                return _res(None, timeout=True)
        return _res(rc)
    except FileNotFoundError as e:
        return _res(None, spawn_error=str(e))
    except Exception as e:  # noqa: BLE001
        return _res(None, spawn_error=f"{type(e).__name__}: {e}")


def _render_views(engine, python, outdir, timeout):
    """可选：源码模式下用 selfdup_detect --viz-only 重绘图内叠加总览。

    只新增 PNG（整图交叉重复总览.png），**不动 results.json**；任何失败都只记
    录，不影响本次结果（无头/打包 exe 模式下没有 selfdup_detect.py，直接跳过）。
    """
    info = {"rendered": [], "skipped": None, "errors": []}
    if engine["kind"] != "py":
        info["skipped"] = "打包 exe 模式没有 selfdup_detect.py，无法重绘叠加图"
        return info
    sd_path = os.path.join(os.path.dirname(engine["path"]), "selfdup_detect.py")
    if not os.path.isfile(sd_path):
        info["skipped"] = f"未找到 {sd_path}"
        return info
    if not python:
        info["skipped"] = "没有可用 Python"
        return info
    intra_root = os.path.join(outdir, "intra")
    if not os.path.isdir(intra_root):
        info["skipped"] = "本次没有图内检测产物"
        return info
    for name in sorted(os.listdir(intra_root)):
        d = os.path.join(intra_root, name)
        rep = os.path.join(d, "report.json")
        if not os.path.isfile(rep):
            continue
        try:
            with open(rep, encoding="utf-8") as fh:
                rj = json.load(fh)
            src = rj.get("source")
            if not src or not os.path.isfile(src):
                info["errors"].append(f"{name}: report.json 里的 source 不可用")
                continue
            cmd = [python, sd_path, src, "--viz-only", "--outdir", d]
            with open(os.path.join(d, "viz.log"), "w",
                      encoding="utf-8", errors="replace") as log:
                p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT,
                                   timeout=min(timeout, 600), cwd=d)
            png = os.path.join(d, cc_report.OVERVIEW_NAME)
            if p.returncode == 0 and os.path.isfile(png):
                info["rendered"].append(png)
            else:
                info["errors"].append(f"{name}: viz-only rc={p.returncode}，见 viz.log")
        except Exception as e:  # noqa: BLE001  重绘失败不影响结果
            info["errors"].append(f"{name}: {type(e).__name__}: {e}")
    if not info["rendered"] and not info["errors"]:
        info["skipped"] = "没有可重绘的已验证簇"
    return info


def _finish(cmd_args, args, engine, python, outdir, *, render_views=False):
    """跑引擎 + 读结果 + 出报告。返回 (exit_code, summary_or_None)。"""
    cmd = _engine_cmd(engine, python, cmd_args)
    _say(f"引擎：{engine['path']}（{engine['kind']}，来源 {engine['source']}）")
    _say(f"outdir：{outdir}")
    results_path = os.path.join(outdir, "results.json")
    # outdir 复用时防误读旧结果：记下运行前的 mtime/size，跑完必须被改写
    pre = None
    if os.path.isfile(results_path):
        try:
            pre = (os.path.getmtime(results_path), os.path.getsize(results_path))
        except OSError:
            pre = None
    run = _run_engine(cmd, outdir, args.timeout)

    if run.get("spawn_error"):
        _err(f"无法启动引擎：{run['spawn_error']}")
        return EXIT_ENGINE, None
    if run["timeout"]:
        _err(f"引擎超时（{args.timeout}s）。日志：{run['log']}")
        _err("尾部：\n" + _tail(run["log"]))
        return EXIT_ENGINE, None
    if run["rc"] == 2:
        _err("引擎参数错误（argparse）。日志尾部：\n" + _tail(run["log"]))
        return EXIT_USAGE, None
    if run["rc"] != 0:
        _err(f"引擎退出码 {run['rc']}。日志：{run['log']}")
        _err("尾部：\n" + _tail(run["log"]))
        if "float32" in _tail(run["log"]):
            _err("提示：这是已知缺陷——库检索粗筛候选的 np.float32 无法 JSON 序列化"
                 "（cc_library.py 约 710-715 行）。换一张查询图或改用整图查询可绕开。")
        return EXIT_ENGINE, None
    if not os.path.isfile(results_path):
        _err(f"引擎退出码 0 但没有 results.json：{results_path}。日志：{run['log']}")
        return EXIT_RESULTS, None
    if pre is not None:
        try:
            post = (os.path.getmtime(results_path), os.path.getsize(results_path))
        except OSError:
            post = None
        if post is not None and post[0] <= pre[0] and post[1] == pre[1]:
            _err(f"results.json 未被本次运行改写（可能是 outdir 里的旧结果）：{results_path}。"
                 f"日志：{run['log']}")
            return EXIT_RESULTS, None

    try:
        cc_report.load_results(results_path)
    except cc_report.ReportError as e:
        _err(str(e))
        return EXIT_RESULTS, None

    views = None
    if render_views:
        views = _render_views(engine, python, outdir, args.timeout)
        _say(f"叠加图重绘：{len(views['rendered'])} 张"
             + (f"（跳过：{views['skipped']}）" if views.get("skipped") else ""))

    fp = _engine_fingerprint(engine, python)
    fp["seconds"] = run["seconds"]
    try:
        summary = cc_report.write(results_path, engine=fp)
    except cc_report.ReportError as e:
        _err(f"报告生成失败：{e}")
        return EXIT_REPORT, None

    summary["engine"] = fp
    if views is not None:
        summary["views"] = views
    summary["log_path"] = run["log"]
    # write() 已落盘；把桥侧补充的字段（views / log_path）同步回摘要文件，
    # 保证「打印的 JSON」与「agent_summary.json」完全一致。
    try:
        with open(summary["summary_path"], "w", encoding="utf-8", newline="\n") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
    except OSError as e:
        _err(f"摘要文件回写失败（不影响报告）：{e}")
    return EXIT_OK, summary


# ---------------------------------------------------------------- 输出摘要

def _emit(summary, as_json, outdir):
    if as_json:
        print(json.dumps(summary, ensure_ascii=False))
        return
    st = summary.get("stats") or {}
    _say(f"结果：{summary['results_path']}")
    _say(f"报告：{summary['report_path']}")
    _say(f"摘要：{summary.get('summary_path')}")
    _say(f"耗时：{(summary.get('engine') or {}).get('seconds')}s")
    if summary.get("mode") == "session":
        _say(f"判定：verified {st.get('verified', 0)} / candidate {st.get('candidate', 0)}"
             f" / rejected {st.get('rejected', 0)}；取证标记 {st.get('forensic_flagged', 0)} 张")
    elif summary.get("mode") == "library-search":
        _say(f"候选 {len(summary.get('candidates') or [])} 个；"
             f"终验 verified {st.get('verified', 0)} / candidate {st.get('candidate', 0)}")
    else:
        _say(f"模式：{summary.get('mode')}")
    ids = [f"{f['id']}({f['level']})" for f in (summary.get("findings") or [])][:8]
    if ids:
        _say("需人工复核：" + "，".join(ids))
    ex = summary.get("excel")
    if ex and ex.get("summary"):
        _say("数据核查：" + "，".join(f"{k} {v}" for k, v in ex["summary"].items()))
    _say("口径：报告只提供证据与痕迹，不构成对学术不端的判定。")


# ---------------------------------------------------------------- 子命令

def _resolve_outdir(arg):
    if arg:
        outdir = os.path.abspath(arg)
    else:
        outdir = os.path.join(tempfile.gettempdir(),
                              time.strftime("copycatch_agent_%Y%m%d_%H%M%S"))
    os.makedirs(outdir, exist_ok=True)
    return outdir


def _engine_or_exit(args):
    engine = find_engine(getattr(args, "engine", None))
    if not engine:
        _err("找不到 CopyCatch 引擎。")
        for line in _install_hint():
            _err(line)
        return None, None, EXIT_NO_ENGINE
    python, _src = _python_for_engine(engine)
    if engine["kind"] == "py" and not python:
        _err("引擎是源码模式但没有可用 Python（设 COPYCATCH_PYTHON 或把 python 放进 PATH）。")
        return None, None, EXIT_NO_ENGINE
    return engine, python, EXIT_OK


def _install_hint():
    return [
        "安装/定位方式（任选其一）：",
        "  1) 装 CopyCatch 安装包（Windows 默认 %LOCALAPPDATA%\\Programs\\CopyCatch），桥会自动找到 dist\\copycatch_engine.exe；",
        "  2) 设 COPYCATCH_HOME=<仓库或安装目录>（内含 dist/copycatch_engine.exe 或 copycatch_engine.py）；",
        "  3) 设 COPYCATCH_AGENT_ENGINE=<引擎 exe 或 copycatch_engine.py 的绝对路径>；",
        "  4) 写 ~/.copycatch/agent.json：{\"home\": \"...\", \"engine\": \"...\", \"python\": \"...\"}；",
        "  5) 源码模式：pip install -r requirements.txt（可选 -r requirements-optional.txt），Python >= 3.11。",
        "macOS 安装布局尚未验证，桥不会猜路径——请用 2)/3)/4) 显式指定。",
    ]


def cmd_doctor(args):
    engine = find_engine(args.engine)
    python, py_src = _python_for_engine(engine)
    info = {
        "bridge_python": sys.version.split()[0],
        "bridge_path": os.path.abspath(__file__),
        "platform": sys.platform,
        "engine": engine,
        "engine_python": python,
        "engine_python_source": py_src,
        "macos_install_layout": "unknown（未验证，桥不猜路径）" if sys.platform == "darwin" else None,
        "engine_runs": None,
        "modules": None,
        "hints": [] if engine else _install_hint(),
    }
    if engine:
        cmd = _engine_cmd(engine, python, ["--help"])
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
            info["engine_runs"] = (p.returncode == 0)
            if p.returncode != 0:
                info["engine_error"] = (p.stderr or p.stdout or "")[-600:]
        except Exception as e:  # noqa: BLE001
            info["engine_runs"] = False
            info["engine_error"] = f"{type(e).__name__}: {e}"
        if engine["kind"] == "py" and python:
            try:
                p = subprocess.run([python, "-c", _PROBE, *REQUIRED_MODS, *OPTIONAL_MODS],
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=180)
                if p.returncode == 0:
                    mods = json.loads(p.stdout.strip().splitlines()[-1])
                    info["modules"] = mods
                    missing = [m for m in REQUIRED_MODS
                               if not mods.get(m, {}).get("ok")]
                    if missing:
                        info["hints"].append(
                            "源码模式缺必需依赖：" + ", ".join(missing)
                            + "（pip install -r requirements.txt）")
                    if not mods.get("mcp", {}).get("ok"):
                        info["hints"].append("未装 mcp 包：MCP server 不可用，"
                                             "CLI 桥不受影响（pip install mcp）")
                else:
                    info["modules_error"] = (p.stderr or "")[-400:]
            except Exception as e:  # noqa: BLE001
                info["modules_error"] = f"{type(e).__name__}: {e}"
        else:
            info["modules"] = ("随包（exe 内含 numpy/cv2/PIL/PyMuPDF/c2pa/faiss；"
                               "onnxruntime 与 torch 默认不进包）")
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=1))
    else:
        _say(f"桥 Python：{info['bridge_python']}（{info['bridge_path']}）")
        if engine:
            _say(f"引擎：{engine['path']}（{engine['kind']}，来源 {engine['source']}）")
            _say(f"引擎 Python：{python}（{py_src}）" if engine["kind"] == "py" else "引擎 Python：不需要（exe）")
            _say(f"引擎可执行（--help）：{info['engine_runs']}")
            if isinstance(info["modules"], dict):
                for m, d in info["modules"].items():
                    tag = "必需" if m in REQUIRED_MODS else "可选"
                    _say(f"  [{tag}] {m}: " + (d.get("version") or "ok" if d.get("ok")
                                              else "缺失 " + str(d.get("error"))))
            else:
                _say(f"依赖：{info['modules']}")
            if info.get("engine_error"):
                _err(str(info["engine_error"]))
        else:
            _err("未找到引擎。")
        for h in info["hints"]:
            _say(h)
        if info.get("macos_install_layout"):
            _say(f"macOS 安装布局：{info['macos_install_layout']}")
    if not engine:
        return EXIT_NO_ENGINE
    return EXIT_OK if info["engine_runs"] else EXIT_ENGINE


def _common_engine_args(args):
    """与 GUI 的 argv 构造对齐：--config 仅在路径存在时透传（不静默回退）。"""
    out = []
    if getattr(args, "config", None):
        if not os.path.isfile(args.config):
            raise _Usage(f"--config 指向的文件不存在：{args.config}")
        out += ["--config", os.path.abspath(args.config)]
    if getattr(args, "ncc_thr", None) is not None:
        out += ["--ncc-thr", str(args.ncc_thr)]
    if getattr(args, "min_inliers", None) is not None:
        out += ["--min-inliers", str(args.min_inliers)]
    return out


class _Usage(Exception):
    pass


def cmd_analyze(args):
    if not os.path.exists(args.input):
        _err(f"输入不存在：{args.input}")
        return EXIT_INPUT
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    bad = [m for m in modes if m not in KNOWN_MODES]
    if bad or not modes:
        _err(f"--modes 只能取 {', '.join(KNOWN_MODES)}；收到：{args.modes}")
        return EXIT_USAGE
    engine, python, rc = _engine_or_exit(args)
    if rc != EXIT_OK:
        return rc
    outdir = _resolve_outdir(args.outdir)
    try:
        extra = _common_engine_args(args)
    except _Usage as e:
        _err(str(e))
        return EXIT_USAGE
    for flag, val in (("--excel-min-relation", args.excel_min_relation),
                      ("--excel-min-stats", args.excel_min_stats),
                      ("--excel-min-drift", args.excel_min_drift),
                      ("--excel-max-findings", args.excel_max_findings)):
        if val is not None:
            extra += [flag, str(val)]
    if args.excel_csv:
        extra += ["--excel-csv"]
    if args.model_dir:
        extra += ["--model-dir", os.path.abspath(args.model_dir)]
    engine_args = ["--input", os.path.abspath(args.input),
                   "--modes", ",".join(modes),
                   "--device", args.device,
                   "--outdir", outdir, *extra]
    rc, summary = _finish(engine_args, args, engine, python, outdir,
                          render_views=(args.render_views == "auto"))
    if rc != EXIT_OK or summary is None:
        return rc
    _emit(summary, args.json, outdir)
    if args.fail_on_verified and any(f["level"] == "verified"
                                     for f in summary.get("findings") or []):
        _say("存在 verified 发现（--fail-on-verified）")
        return EXIT_VERIFIED
    return EXIT_OK


def cmd_query(args):
    if not os.path.isfile(args.image):
        _err(f"查询图不存在：{args.image}")
        return EXIT_INPUT
    if not os.path.isdir(args.db):
        _err(f"特征库目录不存在：{args.db}")
        return EXIT_INPUT
    engine, python, rc = _engine_or_exit(args)
    if rc != EXIT_OK:
        return rc
    outdir = _resolve_outdir(args.outdir)
    try:
        extra = _common_engine_args(args)
    except _Usage as e:
        _err(str(e))
        return EXIT_USAGE
    engine_args = ["--db", os.path.abspath(args.db),
                   "--db-query", os.path.abspath(args.image),
                   "--device", args.device,
                   "--outdir", outdir]
    if args.top_k is not None:
        engine_args += ["--top-k", str(args.top_k)]
    engine_args += extra
    rc, summary = _finish(engine_args, args, engine, python, outdir)
    if rc != EXIT_OK or summary is None:
        return rc
    _emit(summary, args.json, outdir)
    if args.fail_on_verified and any(f["level"] == "verified"
                                     for f in summary.get("findings") or []):
        _say("存在 verified 发现（--fail-on-verified）")
        return EXIT_VERIFIED
    return EXIT_OK


def cmd_library(args):
    op = args.op
    if op in WRITE_OPS and not args.confirm:
        _err(f"库写操作 `{op}` 会修改磁盘上的特征库，必须显式加 --confirm。")
        return EXIT_USAGE
    if op == "import":
        if not args.path or not os.path.exists(args.path):
            _err("import 需要 --path（存在的文件或目录）")
            return EXIT_INPUT
    if op in ("detail", "remove") and not args.source_id:
        _err(f"{op} 需要 --source-id")
        return EXIT_USAGE
    if op != "import" and not os.path.isdir(args.db):
        _err(f"特征库目录不存在：{args.db}")
        return EXIT_INPUT
    engine, python, rc = _engine_or_exit(args)
    if rc != EXIT_OK:
        return rc
    outdir = _resolve_outdir(args.outdir)
    try:
        extra = _common_engine_args(args)
    except _Usage as e:
        _err(str(e))
        return EXIT_USAGE
    if op == "import":
        os.makedirs(os.path.abspath(args.db), exist_ok=True)
        engine_args = ["--db", os.path.abspath(args.db),
                       "--db-import", os.path.abspath(args.path)]
        if args.source_name:
            engine_args += ["--source-name", args.source_name]
        if args.source_id:
            engine_args += ["--source-id", args.source_id]
    elif op == "sources":
        engine_args = ["--db", os.path.abspath(args.db), "--db-sources"]
    elif op == "detail":
        engine_args = ["--db", os.path.abspath(args.db),
                       "--db-source-detail", args.source_id]
    elif op == "remove":
        engine_args = ["--db", os.path.abspath(args.db), "--db-remove", args.source_id]
    else:  # verify
        engine_args = ["--db", os.path.abspath(args.db), "--db-verify"]
    engine_args += ["--device", args.device, "--outdir", outdir, *extra]
    rc, summary = _finish(engine_args, args, engine, python, outdir)
    if rc != EXIT_OK or summary is None:
        return rc
    _emit(summary, args.json, outdir)
    return EXIT_OK


def cmd_report(args):
    try:
        cc_report.load_results(args.results)      # 先判 6：results 缺失/不可解析
    except cc_report.ReportError as e:
        _err(str(e))
        return EXIT_RESULTS
    try:
        summary = cc_report.write(args.results, args.out, args.summary)
    except cc_report.ReportError as e:
        _err(f"报告生成失败：{e}")
        return EXIT_REPORT
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        _say(f"报告：{summary['report_path']}")
        _say(f"摘要：{summary['summary_path']}")
    return EXIT_OK


# ---------------------------------------------------------------- CLI

def _add_common(p, *, engine=True, outdir=True, timeout=True):
    if engine:
        p.add_argument("--engine", help="引擎 exe 或 copycatch_engine.py 的绝对路径")
    if outdir:
        p.add_argument("--outdir", help="输出目录（缺省 <temp>/copycatch_agent_<时间戳>；相对路径会转绝对）")
    if timeout:
        p.add_argument("--timeout", type=int, default=3600, help="引擎超时秒数（默认 3600）")
    p.add_argument("--json", action="store_true", help="把 agent 摘要 JSON 打到 stdout")


def build_parser():
    ap = argparse.ArgumentParser(
        prog="cc_agent",
        description="CopyCatch agent 桥：定位引擎 → 检测 → 人可读报告 + 精简摘要")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="环境自检")
    p.add_argument("--engine", help="引擎 exe 或 copycatch_engine.py 的绝对路径")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("analyze", help="单批检测（图内重复/图间相似/取证/数据核查）")
    p.add_argument("--input", required=True, help="图片、文档或目录")
    p.add_argument("--modes", default="intra,simil,forensic,excel",
                   help=f"逗号分隔，取自 {', '.join(KNOWN_MODES)}（默认全开）")
    p.add_argument("--device", default="cpu", choices=("auto", "cpu", "cuda"),
                   help="默认 cpu：GPU/CPU 在压线边界簇上结果可能不同")
    p.add_argument("--config", help="TOML 配置文件（阈值外置）")
    p.add_argument("--ncc-thr", type=float, help="像素验证 NCC 门槛（默认取配置 0.8）")
    p.add_argument("--min-inliers", type=int, help="最少内点数（默认取配置 16）")
    p.add_argument("--excel-min-relation", type=int)
    p.add_argument("--excel-min-stats", type=int)
    p.add_argument("--excel-min-drift", type=int)
    p.add_argument("--excel-max-findings", type=int)
    p.add_argument("--excel-csv", action="store_true", help="把 .csv 也纳入数据核查")
    p.add_argument("--model-dir", help="像素鉴定模型目录（models/<名>/manifest.json + onnx）")
    p.add_argument("--render-views", default="auto", choices=("auto", "off"),
                   help="auto=源码模式下重绘图内叠加总览 PNG（只新增文件，不动 results.json）")
    p.add_argument("--fail-on-verified", action="store_true",
                   help="存在 verified 发现时退出码 10（便于 CI 分支）")
    _add_common(p)
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("query", help="特征库以图查重")
    p.add_argument("--db", required=True, help="特征库目录")
    p.add_argument("--image", required=True, help="查询图（整图或局部裁剪）")
    p.add_argument("--top-k", type=int, help="终验候选上限（默认取配置）")
    p.add_argument("--device", default="cpu", choices=("auto", "cpu", "cuda"))
    p.add_argument("--config")
    p.add_argument("--ncc-thr", type=float)
    p.add_argument("--min-inliers", type=int)
    p.add_argument("--fail-on-verified", action="store_true")
    _add_common(p)
    p.set_defaults(func=cmd_query)

    p = sub.add_parser("library", help="特征库运维（import/sources/detail/remove/verify）")
    p.add_argument("op", choices=("import", "sources", "detail", "remove", "verify"))
    p.add_argument("--db", required=True, help="特征库目录")
    p.add_argument("--path", help="import 的文件或目录")
    p.add_argument("--source-name", help="import 时新建来源单元的名称")
    p.add_argument("--source-id", help="import 追加目标 / detail / remove 的来源单元 id")
    p.add_argument("--confirm", action="store_true",
                   help="写操作（import/remove）必须显式确认")
    p.add_argument("--device", default="cpu", choices=("auto", "cpu", "cuda"))
    p.add_argument("--config")
    _add_common(p)
    p.set_defaults(func=cmd_library)

    p = sub.add_parser("report", help="只重生成报告（不重跑引擎）")
    p.add_argument("--results", required=True, help="results.json 路径")
    p.add_argument("--out", help="report.md 输出路径（默认同目录）")
    p.add_argument("--summary", help="agent_summary.json 输出路径（默认同目录）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_report)
    return ap


def main(argv=None):
    _reconfigure_streams()
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else EXIT_USAGE
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _err("已中断")
        return EXIT_ENGINE


if __name__ == "__main__":
    sys.exit(main())
