#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CopyCatch 常驻引擎服务（P0-B）
================================

Electron 主进程只 spawn 一次本服务；之后每次操作向 stdin 写一行 JSON：

    {"id": "req-1", "args": ["--input", "D:/a.png", "--modes", "forensic",
                             "--device", "cpu", "--outdir", "D:/tmp/x"]}

服务在本进程内串行调用 copycatch_engine.main()，把引擎的 emit 进度行合并
请求 id 后仍以逐行 JSON 写 stdout（字段 stage/progress/message 不变），结束
后回一行结果：

    {"id": "req-1", "type": "result", "ok": true,
     "outdir": "D:/tmp/x", "resultsPath": "D:/tmp/x/results.json"}

启动完成后先写一行：

    {"type": "ready", "pid": 1234, "python": "3.12.10",
     "engine": ".../copycatch_engine.py"}

输出通道约定：
  * stdout —— 只写协议 JSON 行（ready / 进度 / result / error），逐行 flush；
  * stderr —— 服务自身诊断（GUI 收集尾部用于报错）；
  * 引擎运行期间，除 emit 外的 stdout/stderr 一律重定向到内存缓冲；失败时
    取缓冲末尾 2000 字附进 error，避免日志污染协议。

错误不崩溃：单次请求的参数错误 / SystemExit / Exception 都转成
{"id":..., "ok": false, "error": ...}，server 继续服务下一条请求。
stdin EOF 正常退出（退出码 0）；Ctrl+C 优雅退出。

Windows 注意：本文件会被引擎的 multiprocessing spawn 子进程当作
__mp_main__ 重新导入，因此所有启动副作用都必须放在
if __name__ == "__main__" 守卫内（模块级只做 import）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import platform
import sys
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 模块级导入：常驻进程启动时付一次引擎导入成本（cv2/numpy/工作区模块）；
# 之后的每次操作不再付解释器/导入税。multiprocessing 子进程也会导入本模块，
# 但这里只有 import 无副作用。
import copycatch_engine as ce  # noqa: E402

PROTOCOL = 1

# 退出码：0 正常（EOF/Ctrl+C/shutdown），1 stdin/stdout 异常
_EXIT_OK = 0
_EXIT_IO = 1


class _StdoutClosed(Exception):
    """GUI 一侧已关闭 stdout（进程被收尸/管道断开），服务应自行退出。"""


# ---------------------------------------------------------------- stdio / 输出

def _reconfigure_stdio() -> None:
    """Windows 中文路径：stdin/stdout 统一 UTF-8，坏字节用 replace 不抛。"""
    for name in ("stdin", "stdout"):
        stream = getattr(sys, name, None)
        if stream is None:                      # 无控制台（pythonw）时防御
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            raw = getattr(stream, "buffer", None)
            if raw is not None:
                setattr(sys, name, io.TextIOWrapper(
                    raw, encoding="utf-8", errors="replace",
                    line_buffering=(name == "stdout")))


_REAL_STDOUT = None          # 真正的协议输出流（引擎运行期间 sys.stdout 被重定向）
_ACTIVE_ID = None            # 当前请求 id；None = 空闲（迟到的 emit 丢弃）
_ORIG_EMIT = ce.emit


def _write(msg: dict) -> None:
    """写一行协议 JSON 并 flush；管道断开时抛 _StdoutClosed。"""
    out = _REAL_STDOUT if _REAL_STDOUT is not None else sys.stdout
    try:
        out.write(json.dumps(msg, ensure_ascii=False) + "\n")
        out.flush()
    except (BrokenPipeError, OSError, ValueError) as exc:
        raise _StdoutClosed(str(exc)) from exc


def _emit_forward(stage: str, progress: float, message: str = "") -> None:
    """替代 copycatch_engine.emit：原消息 dict 合并 id 后直接写 stdout。"""
    msg = {"stage": stage, "progress": round(progress, 4), "message": message}
    rid = _ACTIVE_ID
    if rid is not None:
        msg = {"id": rid, **msg}
    _write(msg)


def _emit_idle(stage: str, progress: float, message: str = "") -> None:
    """空闲期的 emit（正常不会发生；防引擎残留线程污染协议）。"""


# ---------------------------------------------------------------- 请求参数解析

def _outdir_from_args(args: list[str]) -> Path | None:
    for i, a in enumerate(args):
        if a == "--outdir" and i + 1 < len(args):
            return Path(args[i + 1])
        if a.startswith("--outdir="):
            return Path(a.split("=", 1)[1])
    return None


def _outdir_from_done(messages: list[str]) -> Path | None:
    """引擎 done 消息在大多数分支里就是 results.json 的绝对路径。"""
    for m in reversed(messages):
        if not isinstance(m, str):
            continue
        s = m.strip()
        if s.lower().endswith("results.json"):
            try:
                return Path(s).parent
            except (OSError, ValueError):
                return None
    return None


def _format_failure(exc: BaseException, tb_text: str, captured: str) -> str:
    """失败原因：异常 + traceback 末段 + 引擎输出末尾 2000 字。"""
    parts: list[str] = []
    if isinstance(exc, SystemExit):
        code = exc.code
        if isinstance(code, str):
            parts.append(code)
        elif code in (0, None):
            parts.append("引擎请求退出（SystemExit 0）")
        else:
            parts.append(f"引擎退出（SystemExit code={code}）")
    else:
        parts.append(f"{type(exc).__name__}: {exc}")
        if tb_text:
            parts.append(tb_text.strip()[-2000:])
    if captured:
        parts.append("—— 引擎输出尾部 ——\n" + captured[-2000:])
    return "\n".join(parts)[-4000:]


# ---------------------------------------------------------------- 单次请求

def _run_request(rid, args: list[str]) -> None:
    """同步跑一次引擎并把 result 行写回 stdout；本函数不抛业务异常。"""
    global _ACTIVE_ID

    outdir_hint = _outdir_from_args(args)
    done_msgs: list[str] = []
    captured = io.StringIO()
    saved_argv = sys.argv
    _ACTIVE_ID = rid

    def _capture_emit(stage: str, progress: float, message: str = "") -> None:
        msg = {"stage": stage, "progress": round(progress, 4), "message": message}
        if rid is not None:
            msg = {"id": rid, **msg}
        _write(msg)
        if stage == "done" and isinstance(message, str):
            done_msgs.append(message)

    failure: BaseException | None = None
    tb_text = ""
    ce.emit = _capture_emit
    try:
        sys.argv = ["copycatch_engine.py"] + [str(a) for a in args]
        # 引擎除 emit 外的 stdout/stderr（含 argparse 用法、sd/cc_library 日志）
        # 全部进缓冲，失败时取尾部进 error；正常时丢弃。
        with contextlib.redirect_stdout(captured), \
                contextlib.redirect_stderr(captured):
            ce.main()
    except SystemExit as exc:                    # argparse 用法错误 / 配置错误
        if exc.code not in (0, None):
            failure = exc
    except Exception as exc:                     # noqa: BLE001  单请求失败不崩服务
        failure = exc
        tb_text = traceback.format_exc()
    finally:
        sys.argv = saved_argv
        ce.emit = _emit_idle
        _ACTIVE_ID = None

    captured_text = captured.getvalue()

    # outdir：优先 done 消息里的 results.json 路径，其次 --outdir 参数
    outdir = _outdir_from_done(done_msgs) or outdir_hint
    if outdir is not None:
        try:
            if not outdir.is_absolute():
                outdir = Path.cwd() / outdir
            outdir = outdir.resolve()
        except (OSError, ValueError):
            outdir = None
    results_path = (outdir / "results.json") if outdir is not None else None

    if failure is not None:
        ok = False
        error = _format_failure(failure, tb_text, captured_text)
    elif outdir is None:
        ok = False
        error = "引擎正常结束，但无法确定 outdir（请求既未带 --outdir，done 消息也非路径）"
    elif not results_path.is_file():
        ok = False
        error = ("引擎正常结束但未生成 results.json：" + str(results_path)
                 + ("\n—— 引擎输出尾部 ——\n" + captured_text[-2000:]
                    if captured_text else ""))
    else:
        ok = True
        error = ""

    result: dict = {"id": rid, "type": "result", "ok": bool(ok)}
    if outdir is not None:
        result["outdir"] = str(outdir)
    if results_path is not None:
        result["resultsPath"] = str(results_path)
    if not ok:
        result["error"] = error
    _write(result)


# ---------------------------------------------------------------- 主循环

def serve_forever() -> int:
    """ready → 逐行读 stdin → 逐请求处理；EOF/Ctrl+C 返回 0。"""
    global _REAL_STDOUT
    try:
        import multiprocessing
        multiprocessing.freeze_support()          # PyInstaller 打包后子进程必需
    except Exception:                             # noqa: BLE001
        pass

    _reconfigure_stdio()
    _REAL_STDOUT = sys.stdout
    ce.emit = _emit_idle
    _write({"type": "ready", "pid": os.getpid(),
            "python": platform.python_version(),
            "engine": str(Path(ce.__file__).resolve())})

    while True:
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            return _EXIT_OK
        except (OSError, UnicodeDecodeError):
            return _EXIT_IO
        if not line:                              # EOF：GUI 退出/管道关闭
            return _EXIT_OK
        line = line.strip()
        if not line:                              # 空行跳过
            continue

        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write({"id": None, "type": "error", "ok": False,
                    "error": f"请求不是合法 JSON: {exc}"})
            continue
        if not isinstance(req, dict):
            _write({"id": None, "type": "error", "ok": False,
                    "error": "请求必须是 JSON 对象"})
            continue
        if req.get("type") == "shutdown":         # 可选优雅退出（测试/维护用）
            return _EXIT_OK

        rid = req.get("id")
        if rid is not None and not isinstance(rid, (str, int)):
            rid = str(rid)
        args = req.get("args")
        if not isinstance(args, list) or not all(
                isinstance(a, (str, int, float)) for a in args):
            _write({"id": rid, "type": "error", "ok": False,
                    "error": "请求缺少 args 数组（引擎 argv，不含程序名）"})
            continue

        try:
            _run_request(rid, [str(a) for a in args])
        except _StdoutClosed:
            return _EXIT_OK
        except KeyboardInterrupt:
            return _EXIT_OK
        except Exception as exc:                  # noqa: BLE001  服务级兜底
            try:
                _write({"id": rid, "type": "result", "ok": False,
                        "error": ("服务内部错误: "
                                  + f"{type(exc).__name__}: {exc}\n"
                                  + traceback.format_exc()[-1500:])})
            except _StdoutClosed:
                return _EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(serve_forever())
    except KeyboardInterrupt:
        sys.exit(_EXIT_OK)
    except _StdoutClosed:
        sys.exit(_EXIT_OK)
