#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CopyCatch MCP server（stdio）

把 agent 桥的能力暴露成 MCP 工具，供支持 MCP 的 coding agent 原生调用：

    copycatch_doctor          环境自检
    copycatch_analyze         单批检测（图内重复/图间相似/取证/数据核查）
    copycatch_query_library   特征库以图查重
    copycatch_library         库运维（import/remove 需 confirm=true）
    copycatch_report          只重生成报告

实现方式：**不重写逻辑**——每个工具都把参数翻成 `agent/cc_agent.py` 的 argv，
在重定向 stdout/stderr 的情况下调用 `cc_agent.main()`，再把 `--json` 的摘要
解析出来返回。这样 MCP 与 CLI 桥永远同一套行为（也永远不会往 MCP 的 stdio
协议通道里乱打日志）。

依赖：`mcp` 包（可选）。未安装时本文件仍可 `--list-tools` / `--selftest`，
但不能起服务——此时请用 CLI 桥（`.agents/skills/copycatch-academic-integrity/scripts/cc_agent.py`）。

    python copycatch_mcp.py --list-tools
    python copycatch_mcp.py --selftest [--require-mcp]
    python copycatch_mcp.py            # stdio server
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
# 两种布局都要能用：仓库根（桥在 agent/ 子目录）与 skill 分发（桥与本文件同目录）。
_AGENT = os.path.join(_HERE, "agent")
if not os.path.isfile(os.path.join(_AGENT, "cc_agent.py")) and \
        os.path.isfile(os.path.join(_HERE, "cc_agent.py")):
    _AGENT = _HERE
if _AGENT not in sys.path:
    sys.path.insert(0, _AGENT)

import cc_agent  # noqa: E402

SERVER_NAME = "copycatch"

EXIT_HINT = {
    0: "成功（有无发现都是 0；发现写在报告里）",
    2: "用法错误：检查参数；写操作需要 confirm=true",
    3: "输入不存在或格式不支持",
    4: "找不到 CopyCatch 引擎：装安装包，或设 COPYCATCH_HOME / COPYCATCH_AGENT_ENGINE",
    5: "引擎失败或超时：看 outdir/engine.log 尾部",
    6: "results.json 缺失或无法解析",
    7: "报告生成失败",
    10: "存在 verified 发现（--fail-on-verified）",
}

# ---------------------------------------------------------------- 工具规格
# 单一事实来源：--list-tools 打印它，--selftest 校验它，注册时按它对齐参数名。

TOOL_SPECS = [
    {
        "name": "copycatch_doctor",
        "description": "CopyCatch 环境自检：定位引擎、Python、可选依赖，给出安装指引。"
                       "首次调用或报「找不到引擎」时先调它。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "engine": {"type": "string",
                           "description": "引擎 exe 或 copycatch_engine.py 的绝对路径（可选）"},
            },
            "required": [],
        },
    },
    {
        "name": "copycatch_analyze",
        "description": "对图片/文档/目录做一次完整核查：图内重复、图间相似、AI 生成与编辑取证、"
                       "Excel 数据核查。返回精简摘要与 report.md 路径（人可读报告）。"
                       "只提供证据与痕迹，不判定学术不端。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "input": {"type": "string", "description": "图片、文档或目录的路径"},
                "modes": {"type": "string",
                          "description": "逗号分隔，取自 intra,simil,forensic,excel（默认全开）"},
                "device": {"type": "string", "enum": ["auto", "cpu", "cuda"],
                           "description": "默认 cpu（GPU/CPU 在压线边界簇上结果可能不同）"},
                "config": {"type": "string", "description": "TOML 配置文件路径"},
                "ncc_thr": {"type": "number", "description": "像素验证 NCC 门槛（默认取配置 0.8）"},
                "min_inliers": {"type": "integer", "description": "最少内点数（默认取配置 16）"},
                "outdir": {"type": "string", "description": "输出目录（缺省临时目录）"},
                "timeout": {"type": "integer", "description": "引擎超时秒数（默认 3600）"},
                "engine": {"type": "string", "description": "引擎路径（可选，默认自动发现）"},
                "include_report_text": {"type": "boolean",
                                        "description": "true 时把 report.md 全文一并返回"},
            },
            "required": ["input"],
        },
    },
    {
        "name": "copycatch_query_library",
        "description": "特征库以图查重：整图或局部裁剪都可。返回粗扫候选与终验命中"
                       "（verified/candidate），以及 report.md 路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "db": {"type": "string", "description": "特征库目录"},
                "image": {"type": "string", "description": "查询图路径"},
                "top_k": {"type": "integer", "description": "终验候选上限（默认取配置）"},
                "device": {"type": "string", "enum": ["auto", "cpu", "cuda"]},
                "config": {"type": "string"},
                "ncc_thr": {"type": "number"},
                "min_inliers": {"type": "integer"},
                "outdir": {"type": "string"},
                "timeout": {"type": "integer"},
                "engine": {"type": "string"},
                "include_report_text": {"type": "boolean"},
            },
            "required": ["db", "image"],
        },
    },
    {
        "name": "copycatch_library",
        "description": "特征库运维：import（入库）、sources（列来源）、detail（来源详情）、"
                       "remove（删来源）、verify（一致性校验）。import 与 remove 会写磁盘，"
                       "必须显式 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "db": {"type": "string", "description": "特征库目录"},
                "op": {"type": "string",
                       "enum": ["import", "sources", "detail", "remove", "verify"]},
                "path": {"type": "string", "description": "import 的文件或目录"},
                "source_name": {"type": "string", "description": "import 时新建来源单元的名称"},
                "source_id": {"type": "string",
                              "description": "import 追加目标 / detail / remove 的来源单元 id"},
                "confirm": {"type": "boolean",
                            "description": "写操作（import/remove）必须为 true"},
                "config": {"type": "string"},
                "device": {"type": "string", "enum": ["auto", "cpu", "cuda"]},
                "outdir": {"type": "string"},
                "timeout": {"type": "integer"},
                "engine": {"type": "string"},
            },
            "required": ["db", "op"],
        },
    },
    {
        "name": "copycatch_report",
        "description": "只重生成报告：不重跑引擎，把已有 results.json 转成 report.md 与"
                       "agent_summary.json。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "results": {"type": "string", "description": "results.json 路径"},
                "out": {"type": "string", "description": "report.md 输出路径（默认同目录）"},
                "summary": {"type": "string", "description": "agent_summary.json 输出路径"},
                "include_report_text": {"type": "boolean"},
            },
            "required": ["results"],
        },
    },
]

_SPEC_BY_NAME = {s["name"]: s for s in TOOL_SPECS}


# ---------------------------------------------------------------- 调桥

def _run_bridge(argv):
    """在重定向下跑 cc_agent.main()，返回 (rc, stdout, stderr)。

    必须重定向：MCP stdio 用 stdout 传协议，桥的 `[cc_agent] …` 提示不能漏出去。
    """
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cc_agent.main(argv)
        except SystemExit as e:
            rc = int(e.code) if isinstance(e.code, int) else 2
        except Exception as e:  # noqa: BLE001  工具层不能因桥的异常崩掉 server
            rc = 5
            err.write(f"{type(e).__name__}: {e}\n")
    return rc, out.getvalue(), err.getvalue()


def _extract_json(text):
    """桥的 stdout 里混着 `[cc_agent] …` 提示行，取最后一行/整体能解析的 JSON。"""
    for candidate in (text.strip().splitlines()[-1:] or [""]):
        s = candidate.strip()
        if s.startswith("{"):
            try:
                return json.loads(s)
            except Exception:  # noqa: BLE001
                pass
    s = text.strip()
    if s.startswith("{"):
        try:
            return json.loads(s)
        except Exception:  # noqa: BLE001
            return None
    return None


def _payload(rc, out, err, include_report_text=False):
    p = {"ok": rc == 0, "exit_code": rc, "exit_hint": EXIT_HINT.get(rc, "未知退出码")}
    summary = _extract_json(out)
    if summary is not None:
        p["summary"] = summary
    if rc != 0:
        tail = (err or out or "").strip()
        p["error"] = tail[-2000:] if tail else "（无输出）"
        return p
    if include_report_text and isinstance(summary, dict) and summary.get("report_path"):
        try:
            with open(summary["report_path"], encoding="utf-8") as fh:
                text = fh.read()
            p["report_text"] = text[:40000]
            if len(text) > 40000:
                p["report_text_truncated"] = True
        except OSError as e:
            p["report_text_error"] = str(e)
    return p


def _argv_common(kw, *names):
    argv = []
    for n in names:
        v = kw.get(n)
        if v is not None and v != "":
            argv += [f"--{n.replace('_', '-')}", str(v)]
    return argv


def tool_doctor(engine=None):
    argv = ["doctor", "--json"]
    if engine:
        argv += ["--engine", str(engine)]
    rc, out, err = _run_bridge(argv)
    p = _payload(rc, out, err)
    # doctor 的 --json 是整块 pretty JSON；统一放到 doctor 字段（不是 summary）
    doc = p.pop("summary", None)
    if doc is None:
        try:
            doc = json.loads(out.strip())
        except Exception:  # noqa: BLE001
            doc = None
    if doc is not None:
        p["doctor"] = doc
    return p


def tool_analyze(input, modes=None, device=None, config=None, ncc_thr=None,
                 min_inliers=None, outdir=None, timeout=None, engine=None,
                 include_report_text=False):
    argv = ["analyze", "--input", str(input), "--json"]
    argv += _argv_common({"modes": modes, "device": device, "config": config,
                          "ncc_thr": ncc_thr, "min_inliers": min_inliers,
                          "outdir": outdir, "timeout": timeout, "engine": engine},
                         "modes", "device", "config", "ncc_thr", "min_inliers",
                         "outdir", "timeout", "engine")
    rc, out, err = _run_bridge(argv)
    return _payload(rc, out, err, include_report_text)


def tool_query_library(db, image, top_k=None, device=None, config=None, ncc_thr=None,
                       min_inliers=None, outdir=None, timeout=None, engine=None,
                       include_report_text=False):
    argv = ["query", "--db", str(db), "--image", str(image), "--json"]
    argv += _argv_common({"top_k": top_k, "device": device, "config": config,
                          "ncc_thr": ncc_thr, "min_inliers": min_inliers,
                          "outdir": outdir, "timeout": timeout, "engine": engine},
                         "top_k", "device", "config", "ncc_thr", "min_inliers",
                         "outdir", "timeout", "engine")
    rc, out, err = _run_bridge(argv)
    return _payload(rc, out, err, include_report_text)


def tool_library(db, op, path=None, source_name=None, source_id=None, confirm=False,
                 config=None, device=None, outdir=None, timeout=None, engine=None):
    argv = ["library", str(op), "--db", str(db), "--json"]
    argv += _argv_common({"path": path, "source_name": source_name,
                          "source_id": source_id, "config": config,
                          "device": device, "outdir": outdir,
                          "timeout": timeout, "engine": engine},
                         "path", "source_name", "source_id", "config",
                         "device", "outdir", "timeout", "engine")
    if confirm:
        argv.append("--confirm")
    rc, out, err = _run_bridge(argv)
    return _payload(rc, out, err)


def tool_report(results, out=None, summary=None, include_report_text=False):
    argv = ["report", "--results", str(results), "--json"]
    argv += _argv_common({"out": out, "summary": summary}, "out", "summary")
    rc, o, err = _run_bridge(argv)
    return _payload(rc, o, err, include_report_text)


_TOOL_FUNCS = {
    "copycatch_doctor": tool_doctor,
    "copycatch_analyze": tool_analyze,
    "copycatch_query_library": tool_query_library,
    "copycatch_library": tool_library,
    "copycatch_report": tool_report,
}


# ---------------------------------------------------------------- server

def _mcp_available():
    try:
        import mcp  # noqa: F401
        return True, None
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _coerce_args(name, arguments):
    """按 TOOL_SPECS 校验并强制参数类型。

    不用 SDK 的 schema 推断（FastMCP 会把无注解参数全推成 string，布尔/枚举语义
    会丢），所以这里自己把关：未知参数、缺必填、类型不对都返回明确错误。
    """
    spec = _SPEC_BY_NAME.get(name)
    if spec is None:
        return None, f"未知工具：{name}"
    sch = spec["inputSchema"]
    props = sch.get("properties") or {}
    args = dict(arguments or {})
    missing = [r for r in (sch.get("required") or []) if r not in args]
    if missing:
        return None, f"缺必填参数：{', '.join(missing)}"
    unknown = [k for k in args if k not in props]
    if unknown:
        return None, (f"未知参数：{', '.join(unknown)}；"
                      f"可用：{', '.join(sorted(props)) or '（无）'}")
    for k, v in list(args.items()):
        want = (props.get(k) or {}).get("type")
        if v is None or want in (None, "string"):
            continue
        try:
            if want == "boolean":
                if isinstance(v, str):
                    args[k] = v.strip().lower() in ("1", "true", "yes", "on")
                else:
                    args[k] = bool(v)
            elif want == "integer":
                args[k] = int(v)
            elif want == "number":
                args[k] = float(v)
        except (TypeError, ValueError):
            return None, f"参数 {k} 需要 {want}，收到 {v!r}"
        enum = (props.get(k) or {}).get("enum")
        if enum and args[k] not in enum:
            return None, f"参数 {k} 只能取 {enum}，收到 {args[k]!r}"
    return args, None


def build_server():
    """低层 Server API：工具 schema 直接取 TOOL_SPECS（单一事实来源，无推断漂移）。"""
    from mcp import types
    from mcp.server import Server
    srv = Server(SERVER_NAME)

    @srv.list_tools()
    async def _list_tools():
        return [types.Tool(name=s["name"], description=s["description"],
                           inputSchema=s["inputSchema"]) for s in TOOL_SPECS]

    @srv.call_tool()
    async def _call_tool(name, arguments):
        args, err = _coerce_args(name, arguments)
        if err:
            payload = {"ok": False, "exit_code": 2, "exit_hint": EXIT_HINT[2],
                       "error": err}
        else:
            try:
                payload = _TOOL_FUNCS[name](**args)
            except Exception as e:  # noqa: BLE001  工具层异常不崩 server
                payload = {"ok": False, "exit_code": 5, "exit_hint": EXIT_HINT[5],
                           "error": f"{type(e).__name__}: {e}"}
        return [types.TextContent(type="text",
                                  text=json.dumps(payload, ensure_ascii=False))]

    return srv


def serve():
    """起 stdio server。"""
    import anyio
    from mcp.server.stdio import stdio_server
    srv = build_server()

    async def _main():
        async with stdio_server() as (read, write):
            await srv.run(read, write, srv.create_initialization_options())

    anyio.run(_main)


# ---------------------------------------------------------------- CLI

def _validate_specs():
    problems = []
    for s in TOOL_SPECS:
        if not s.get("name") or not s.get("description"):
            problems.append(f"规格缺 name/description：{s}")
        sch = s.get("inputSchema") or {}
        if sch.get("type") != "object" or not isinstance(sch.get("properties"), dict):
            problems.append(f"{s.get('name')}: inputSchema 不是 object/properties")
        if not isinstance(sch.get("required"), list):
            problems.append(f"{s.get('name')}: inputSchema.required 缺失")
        fn = _TOOL_FUNCS.get(s.get("name"))
        if fn is None:
            problems.append(f"{s.get('name')}: 没有对应实现函数")
            continue
        import inspect
        params = set(inspect.signature(fn).parameters)
        props = set((sch.get("properties") or {}).keys())
        if params != props:
            problems.append(f"{s['name']}: 实现参数 {sorted(params)} 与规格 {sorted(props)} 不一致")
        for r in sch.get("required") or []:
            if r not in params:
                problems.append(f"{s['name']}: required 里的 {r} 不在实现参数中")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description="CopyCatch MCP server（stdio）")
    ap.add_argument("--list-tools", action="store_true", help="打印工具规格 JSON 后退出")
    ap.add_argument("--selftest", action="store_true", help="自检：规格 + 桥可用性 + SDK")
    ap.add_argument("--require-mcp", action="store_true",
                    help="配合 --selftest：未装 mcp 包时视为失败")
    args = ap.parse_args(argv)

    if args.list_tools:
        print(json.dumps({"server": SERVER_NAME, "tools": TOOL_SPECS},
                         ensure_ascii=False, indent=1))
        return 0

    if args.selftest:
        problems = _validate_specs()
        engine = cc_agent.find_engine()
        ok_mcp, mcp_err = _mcp_available()
        report = {
            "specs_ok": not problems,
            "spec_problems": problems,
            "tool_count": len(TOOL_SPECS),
            "bridge_import_ok": True,
            "engine": engine,
            "mcp_installed": ok_mcp,
            "mcp_error": mcp_err,
        }
        if ok_mcp:
            try:
                build_server()
                report["registration"] = "mcp.server.Server（schema 直接取 TOOL_SPECS）"
                # 参数强制自检：字符串形式的数字/布尔应被纠正，未知参数应报错
                args, err = _coerce_args("copycatch_analyze",
                                         {"input": "x", "timeout": "60",
                                          "include_report_text": "true"})
                ok_coerce = (err is None and args.get("timeout") == 60
                             and args.get("include_report_text") is True)
                _a2, err2 = _coerce_args("copycatch_analyze", {"input": "x", "bogus": 1})
                ok_reject = err2 is not None
                report["arg_coercion_ok"] = ok_coerce
                report["arg_reject_ok"] = ok_reject
                if not (ok_coerce and ok_reject):
                    problems.append(f"参数校验自检失败：coerce={ok_coerce} reject={ok_reject}")
                    report["specs_ok"] = False
                    report["spec_problems"] = problems
            except Exception as e:  # noqa: BLE001
                report["sdk_error"] = f"{type(e).__name__}: {e}"
                report["specs_ok"] = False
        print(json.dumps(report, ensure_ascii=False, indent=1))
        if not ok_mcp:
            print("提示：未安装 mcp 包 → MCP server 不可用；CLI 桥不受影响"
                  "（pip install mcp）。", file=sys.stderr)
            if args.require_mcp:
                return 1
        if not report["specs_ok"]:
            return 1
        if engine is None:
            print("提示：未找到 CopyCatch 引擎（工具调用会返回 exit_code=4）。", file=sys.stderr)
        return 0

    ok_mcp, mcp_err = _mcp_available()
    if not ok_mcp:
        print(f"未安装 mcp 包，无法启动 MCP server（{mcp_err}）。\n"
              "安装：pip install mcp\n"
              "或改用 CLI 桥：python agent/cc_agent.py …", file=sys.stderr)
        return 1
    build_server()  # 早失败：SDK 版本不兼容时在这里就报错，而不是起服务后
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
