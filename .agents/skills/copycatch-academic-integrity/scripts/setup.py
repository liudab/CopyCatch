#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键 setup：让本 skill 在这台机器上真正可用（无感适配）。

装完 skill 只等于"有说明书"；这个脚本把剩下的都补齐：

  1. 探测引擎（复用 ``cc_agent`` 的发现顺序）——**已有就跳过下载/安装**
  2. 缺引擎时自动获取：``--from <路径或 URL>`` → ``COPYCATCH_DOWNLOAD_URL`` →
     ``~/.copycatch/agent.json`` 的 ``download_url`` → 本机已知产物（安装包 / 引擎 exe / runtime zip）
     下载后校验 sha256（``--sha256`` / 同名 ``.sha256.txt`` / URL 同级 ``.sha256.txt``）
  3. 安装到 ``~/.copycatch/runtime/``（zip / 单 exe 免管理员；Inno 安装包走按用户静默安装）
  4. 写 ``~/.copycatch/agent.json``，让桥以后都能找到引擎
  5. 确保 MCP server 的 ``mcp`` 包可用（缺则 ``pip install mcp``，``--no-pip`` 关闭）
  6. 把 MCP server 注册进目标 agent（zcode / claude / opencode / codex）：
     **改前备份、幂等、只写已核实的字段**，Codex 格式未核实 → 必须显式点名才写
  7. 自检：桥 ``doctor`` + ``copycatch_mcp.py --selftest`` + 一次真实 MCP 握手（tools/list）

只用标准库。所有写配置动作都可 ``--dry-run`` 预览。

    python scripts/setup.py --dry-run
    python scripts/setup.py --from https://example.com/copycatch-engine-win64.zip
    python scripts/setup.py --agents zcode,claude --scope user
    python scripts/setup.py --remove-mcp          # 只摘掉我们注册的 MCP 条目
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cc_agent  # noqa: E402  同目录（桥）

SERVER_NAME = "copycatch"
MCP_SCRIPT = os.path.join(_HERE, "copycatch_mcp.py")
HOME = os.path.expanduser("~")
AGENT_JSON = os.path.join(HOME, ".copycatch", "agent.json")
RUNTIME_ROOT = os.path.join(HOME, ".copycatch", "runtime")

# 已核实的配置格式（2026-12-29 核对官方文档/本机配置）
#   ZCode   : ~/.zcode/cli/config.json → mcp.servers.<名>；stdio 需 command(str)+args[]；
#             schema 严格（未知键会被丢），配置文件里的 ${...} 不展开 → 必须绝对路径
#   Claude  : 项目 .mcp.json → mcpServers.<名>（用户级推荐用 `claude mcp add`）
#   OpenCode: ~/.config/opencode/opencode.json 或项目 opencode.json → mcp.servers.<名>；
#             type="local"、command 为数组、disabled 取代 enabled
#   Codex   : ~/.codex/config.toml → [mcp_servers.<名>]（**格式未核实**，仅显式点名时写）
AGENTS = ("zcode", "claude", "opencode", "codex")
UNVERIFIED = {"codex"}


class SetupError(Exception):
    pass


def _say(msg):
    print(f"[setup] {msg}", flush=True)


def _warn(msg):
    print(f"[setup] 警告：{msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 配置读写

def _agent_cfg():
    try:
        with open(AGENT_JSON, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_agent_json(**kw):
    data = _agent_cfg()
    for k, v in kw.items():
        if v:
            data[k] = os.path.normpath(v) if k in ("engine", "home", "python") else v
    os.makedirs(os.path.dirname(AGENT_JSON), exist_ok=True)
    with open(AGENT_JSON, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return data


def _backup(path):
    if not os.path.isfile(path):
        return None
    bak = f"{path}.bak-{time.strftime('%Y%m%d%H%M%S')}"
    shutil.copy2(path, bak)
    return bak


def _load_json_config(path):
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception as e:  # noqa: BLE001
        raise SetupError(f"现有配置无法解析，拒绝覆盖：{path}（{type(e).__name__}: {e}）")
    if not isinstance(d, dict):
        raise SetupError(f"现有配置顶层不是对象，拒绝覆盖：{path}")
    return d


def _write_json_config(path, mutate, dry_run, remove=False):
    data = _load_json_config(path)
    before = json.dumps(data, ensure_ascii=False, sort_keys=True)
    mutate(data)
    after = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if before == after:
        _say(f"配置已是最新，无需改动：{path}")
        return False
    if dry_run:
        _say(f"[dry-run] 将写入 {path}：")
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return True
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    bak = _backup(path)
    if bak:
        _say(f"已备份原配置 → {bak}")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    with open(path, encoding="utf-8") as fh:      # 写完立刻回读校验
        json.load(fh)
    _say(f"已{'移除' if remove else '写入'} MCP 条目：{path}")
    return True


# ---------------------------------------------------------------- 各 agent 的条目

def entry_zcode(python, script):
    return {"type": "stdio", "command": python, "args": [script],
            "enabled": True, "timeoutMs": 60000}


def entry_claude(python, script):
    return {"command": python, "args": [script]}


def entry_opencode(python, script):
    return {"type": "local", "command": [python, script], "disabled": False}


def _mutate_nested():
    """ZCode / OpenCode：mcp.servers.<名>"""
    def fn(data, entry=None, remove=False):
        node = data.setdefault("mcp", {})
        if not isinstance(node, dict):
            raise SetupError("配置里的 mcp 不是对象，拒绝改动")
        servers = node.setdefault("servers", {})
        if not isinstance(servers, dict):
            raise SetupError("配置里的 mcp.servers 不是对象，拒绝改动")
        if remove:
            servers.pop(SERVER_NAME, None)
        else:
            servers[SERVER_NAME] = entry
    return fn


def _mutate_flat(data, entry=None, remove=False):
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise SetupError("配置里的 mcpServers 不是对象，拒绝改动")
    if remove:
        servers.pop(SERVER_NAME, None)
    else:
        servers[SERVER_NAME] = entry


def _write_codex_toml(path, python, script, dry_run, remove=False):
    text = ""
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    head = f"[mcp_servers.{SERVER_NAME}]"
    block = f"{head}\ncommand = {json.dumps(python)}\nargs = [{json.dumps(script)}]\n"
    start = text.find(head)
    if start >= 0:
        nxt = text.find("\n[", start + len(head))
        end = len(text) if nxt < 0 else nxt + 1
        new_text = text[:start] + ("" if remove else block) + text[end:]
    else:
        if remove:
            _say(f"配置里没有我们的条目，无需改动：{path}")
            return False
        new_text = text.rstrip("\n") + "\n\n" + block
    if new_text == text:
        _say(f"配置已是最新，无需改动：{path}")
        return False
    if dry_run:
        _say(f"[dry-run] 将写入 {path}（Codex 格式未核实，请人工确认）：")
        print(new_text)
        return True
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    bak = _backup(path)
    if bak:
        _say(f"已备份原配置 → {bak}")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(new_text)
    try:
        import tomllib
        with open(path, "rb") as fh:
            tomllib.load(fh)
    except Exception as e:  # noqa: BLE001
        _warn(f"Codex 配置回读校验失败（{type(e).__name__}: {e}）——请检查 {path}")
    _say(f"已{'移除' if remove else '写入'} MCP 条目：{path}")
    return True


def config_path(agent, scope, cwd, overrides):
    if agent in overrides:
        return overrides[agent]
    if agent == "zcode":
        return (os.path.join(HOME, ".zcode", "cli", "config.json") if scope == "user"
                else os.path.join(cwd, ".zcode", "config.json"))
    if agent == "claude":
        return os.path.join(cwd, ".mcp.json")
    if agent == "opencode":
        return (os.path.join(HOME, ".config", "opencode", "opencode.json") if scope == "user"
                else os.path.join(cwd, "opencode.json"))
    if agent == "codex":
        return os.path.join(HOME, ".codex", "config.toml")
    raise SetupError(f"未知 agent：{agent}")


def register(agent, path, python, dry_run, remove=False):
    if agent == "zcode":
        fn = _mutate_nested()
        _write_json_config(path, lambda d: fn(d, entry_zcode(python, MCP_SCRIPT), remove),
                           dry_run, remove)
    elif agent == "claude":
        _write_json_config(path, lambda d: _mutate_flat(d, entry_claude(python, MCP_SCRIPT), remove),
                           dry_run, remove)
    elif agent == "opencode":
        fn = _mutate_nested()
        _write_json_config(path, lambda d: fn(d, entry_opencode(python, MCP_SCRIPT), remove),
                           dry_run, remove)
    elif agent == "codex":
        _write_codex_toml(path, python, MCP_SCRIPT, dry_run, remove)


# ---------------------------------------------------------------- 引擎获取/安装

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_sha_sidecar(path):
    side = path + ".sha256.txt"
    if not os.path.isfile(side):
        return None
    try:
        with open(side, encoding="utf-8", errors="replace") as fh:
            tok = fh.read().split()
        return tok[0].strip().lower() if tok else None
    except Exception:  # noqa: BLE001
        return None


def download(url, dest_dir):
    import urllib.request
    name = os.path.basename(url.split("?")[0]) or "copycatch-runtime.bin"
    dest = os.path.join(dest_dir, name)
    _say(f"下载 {url}")
    with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as fh:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, time.time()
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if time.time() - last > 2:
                last = time.time()
                pct = f"{done * 100 / total:.1f}%" if total else f"{done / 1e6:.1f}MB"
                _say(f"  … {pct}")
    return dest


def fetch_sha_sidecar(url, dest_dir):
    import urllib.request
    try:
        with urllib.request.urlopen(url + ".sha256.txt", timeout=60) as r:
            tok = r.read().decode("utf-8", "replace").split()
        return tok[0].strip().lower() if tok else None
    except Exception:  # noqa: BLE001
        return None


def guess_kind(path):
    low = os.path.basename(path).lower()
    if os.path.isdir(path):
        return "dir"
    if low.endswith(".zip"):
        return "zip"
    if low.endswith(".exe") and ("setup" in low or "install" in low):
        return "installer"
    if low.endswith((".exe", ".py")):
        return "engine"
    return None


def _find_engine_under(root):
    for rel in cc_agent.ENGINE_REL:
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            return p
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn.lower() in ("copycatch_engine.exe", "copycatch_engine.py"):
                return os.path.join(dirpath, fn)
    return None


def install_artifact(path, kind, dry_run):
    """返回 (engine_path, home)。dir 类型不复制，直接当 home。"""
    if kind == "dir":
        eng = _find_engine_under(path)
        if not eng:
            raise SetupError(f"目录里找不到引擎：{path}")
        return eng, os.path.abspath(path)
    if kind == "installer":
        if dry_run:
            _say(f"[dry-run] 将静默安装（按用户、免管理员）：{path}")
            return None, None
        log = os.path.join(tempfile.gettempdir(), "copycatch_setup_install.log")
        cmd = [path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
               "/CURRENTUSER", f"/LOG={log}"]
        _say(f"静默安装：{path}")
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise SetupError(f"安装包退出码 {p.returncode}，日志 {log}")
        eng = cc_agent.find_engine()
        if not eng:
            raise SetupError(f"安装完成但仍找不到引擎，日志 {log}")
        return eng["path"], eng.get("home")
    # zip / 单文件引擎：装到 ~/.copycatch/runtime/（zip 顶层只有一个目录时不套两层）
    stem = os.path.splitext(os.path.basename(path))[0]
    target = os.path.join(RUNTIME_ROOT, stem)
    if dry_run:
        _say(f"[dry-run] 将安装到 {target}")
        return None, None
    os.makedirs(RUNTIME_ROOT, exist_ok=True)
    if kind == "zip":
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            for n in names:
                if n.startswith("/") or ".." in n.replace("\\", "/").split("/"):
                    raise SetupError(f"压缩包含越界路径，拒绝解压：{n}")
            tops = {n.replace("\\", "/").split("/")[0] for n in names if "/" in n}
            dest = RUNTIME_ROOT if len(tops) == 1 else target
            os.makedirs(dest, exist_ok=True)
            z.extractall(dest)
        eng = _find_engine_under(dest)
        if not eng:
            raise SetupError(f"压缩包里找不到引擎：{path}")
        return eng, os.path.dirname(eng)
    os.makedirs(target, exist_ok=True)
    dst = os.path.join(target, os.path.basename(path))
    shutil.copy2(path, dst)
    return dst, target


def _local_candidates():
    out = []
    dl = os.path.join(HOME, "Downloads")
    for base in (dl, os.path.join(HOME, ".copycatch", "downloads")):
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            low = fn.lower()
            if low.startswith("copycatch") and low.endswith((".zip", ".exe")):
                out.append(os.path.join(base, fn))
    # 开发态：skill 装在仓库里时，直接用仓库已有产物
    cur = _HERE
    for _ in range(8):
        for rel in (os.path.join("dist", "copycatch_engine.exe"),
                    os.path.join("dist_installer", "CopyCatch-Setup-1.0.0-x64.exe")):
            p = os.path.join(cur, rel)
            if os.path.isfile(p):
                out.append(p)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return out


def resolve_source(args):
    cands = []
    if args.from_:
        cands.append(("arg:--from", args.from_))
    env = os.environ.get("COPYCATCH_DOWNLOAD_URL")
    if env:
        cands.append(("env:COPYCATCH_DOWNLOAD_URL", env))
    cfg = _agent_cfg()
    if cfg.get("download_url"):
        cands.append(("config:agent.json", str(cfg["download_url"])))
    if not args.no_local:
        for p in _local_candidates():
            cands.append(("local", p))
    for src, val in cands:
        if src == "local" and not os.path.exists(val):
            continue
        return src, val
    return None, None


# ---------------------------------------------------------------- 自检

def selftest(python):
    res = {}
    p = subprocess.run([python, os.path.join(_HERE, "cc_agent.py"), "doctor", "--json"],
                       capture_output=True, text=True, timeout=600)
    res["doctor_ok"] = p.returncode == 0
    if p.returncode != 0:
        res["doctor_tail"] = (p.stdout or p.stderr or "")[-800:]
    p2 = subprocess.run([python, MCP_SCRIPT, "--selftest"],
                        capture_output=True, text=True, timeout=600)
    res["mcp_selftest_ok"] = p2.returncode == 0
    if p2.returncode != 0:
        res["mcp_selftest_tail"] = (p2.stdout or p2.stderr or "")[-800:]
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "copycatch-setup", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    inp = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in msgs)
    try:
        p3 = subprocess.run([python, MCP_SCRIPT], input=inp, capture_output=True,
                            text=True, timeout=300)
        tools = []
        for line in (p3.stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if d.get("id") == 2:
                tools = [t.get("name") for t in (d.get("result") or {}).get("tools") or []]
        res["handshake_tools"] = tools
        res["handshake_ok"] = len(tools) >= 5
    except Exception as e:  # noqa: BLE001
        res["handshake_ok"] = False
        res["handshake_error"] = f"{type(e).__name__}: {e}"
    return res


# ---------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(description="CopyCatch skill 一键 setup（引擎 + MCP + 自检）")
    ap.add_argument("--from", dest="from_", help="引擎产物：本地路径或 http(s) URL")
    ap.add_argument("--sha256", help="期望的 sha256（缺省读同名 .sha256.txt 或 URL 同级）")
    ap.add_argument("--kind", choices=("auto", "zip", "engine", "installer", "dir"),
                    default="auto", help="产物类型（默认按文件名猜）")
    ap.add_argument("--agents", default="auto",
                    help="注册 MCP 的目标：auto / none / 逗号分隔（zcode,claude,opencode,codex）")
    ap.add_argument("--scope", default="user", choices=("user", "workspace"),
                    help="MCP 配置作用域（默认 user；claude 只写项目 .mcp.json）")
    ap.add_argument("--config-path", action="append", default=[], metavar="AGENT=PATH",
                    help="覆盖某 agent 的配置文件路径（测试/自定义用，可重复）")
    ap.add_argument("--python", default=sys.executable, help="运行 MCP server 的 Python（绝对路径）")
    ap.add_argument("--no-download", action="store_true", help="只用已有引擎，不获取")
    ap.add_argument("--no-local", action="store_true", help="不扫描本机已知产物")
    ap.add_argument("--no-pip", action="store_true", help="缺 mcp 包时不自动 pip install")
    ap.add_argument("--no-register", action="store_true", help="不写任何 agent 配置")
    ap.add_argument("--no-selftest", action="store_true", help="跳过自检")
    ap.add_argument("--remove-mcp", action="store_true", help="只从目标 agent 摘掉我们的 MCP 条目")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不写任何东西")
    return ap


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    overrides = {}
    for item in args.config_path:
        if "=" not in item:
            _warn(f"忽略 --config-path {item!r}（应为 AGENT=PATH）")
            continue
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()

    python = os.path.abspath(args.python)
    cwd = os.getcwd()

    # ---- 只摘条目
    if args.remove_mcp:
        agents = _pick_agents(args, overrides, cwd)
        if not agents:
            _say("没有选中任何 agent。")
            return 0
        for a in agents:
            try:
                register(a, config_path(a, args.scope, cwd, overrides), python,
                          args.dry_run, remove=True)
            except SetupError as e:
                _warn(f"{a}: {e}")
        return 0

    # ---- 1) 引擎
    engine = cc_agent.find_engine()
    if engine:
        _say(f"引擎已就绪：{engine['path']}（{engine['kind']}，来源 {engine['source']}）")
    elif args.no_download:
        _err_no_engine()
        return 1
    else:
        src, val = resolve_source(args)
        if not val:
            _err_no_engine()
            return 1
        _say(f"引擎来源：{src} → {val}")
        try:
            engine = _obtain_and_install(args, src, val)
        except SetupError as e:
            _warn(str(e))
            _err_no_engine()
            return 1
        if engine:
            _say(f"引擎已安装：{engine['path']}")

    # ---- 2) mcp 包
    probe = subprocess.run([python, "-c", "import mcp"], capture_output=True, text=True)
    if probe.returncode == 0:
        _say("mcp 包：已可用")
    elif args.no_pip:
        _warn("缺 mcp 包且已指定 --no-pip → MCP server 不可用（CLI 桥不受影响）")
    elif args.dry_run:
        _say(f"[dry-run] 将执行：{python} -m pip install mcp")
    else:
        _say("安装 mcp 包 …")
        p = subprocess.run([python, "-m", "pip", "install", "mcp"],
                           capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            _warn("pip install mcp 失败：" + (p.stderr or p.stdout or "")[-400:])
        else:
            _say("mcp 包：已安装")

    # ---- 3) 注册 MCP
    if args.no_register:
        _say("已指定 --no-register，跳过 MCP 注册")
    else:
        agents = _pick_agents(args, overrides, cwd)
        if not agents:
            _say("没有可注册的 agent（用 --agents 指定，或先装好对应 agent）")
        for a in agents:
            path = config_path(a, args.scope, cwd, overrides)
            if a in UNVERIFIED:
                _warn(f"{a} 的 MCP 配置格式未核实，写入后请人工确认：{path}")
            try:
                register(a, path, python, args.dry_run)
            except SetupError as e:
                _warn(f"{a}: {e}")

    # ---- 4) 自检
    if args.no_selftest or args.dry_run:
        _say("跳过自检" + ("（dry-run）" if args.dry_run else ""))
        return 0
    res = selftest(python)
    for k in ("doctor_ok", "mcp_selftest_ok", "handshake_ok"):
        _say(f"自检 {k}: {res.get(k)}")
    if res.get("handshake_tools"):
        _say("MCP 工具：" + ", ".join(res["handshake_tools"]))
    for k in ("doctor_tail", "mcp_selftest_tail", "handshake_error"):
        if res.get(k):
            _warn(f"{k}: {res[k]}")
    ok = res.get("doctor_ok") and res.get("handshake_ok")
    _say("全部就绪：重启 agent 会话后即可用 MCP 工具；CLI 桥随时可用。"
         if ok else "未完全就绪：见上面警告（CLI 桥可能仍可用，跑 doctor 确认）。")
    return 0 if ok else 1


def _pick_agents(args, overrides, cwd):
    spec = (args.agents or "auto").strip().lower()
    if spec in ("none", "off", ""):
        return []
    if spec != "auto":
        picked = [a.strip().lower() for a in spec.split(",") if a.strip()]
        bad = [a for a in picked if a not in AGENTS]
        for a in bad:
            _warn(f"未知 agent：{a}")
        return [a for a in picked if a in AGENTS]
    # auto：只挑"本机确实装了"的，且不碰格式未核实的
    found = []
    if os.path.isdir(os.path.join(HOME, ".zcode")) or "zcode" in overrides:
        found.append("zcode")
    if os.path.isdir(os.path.join(HOME, ".claude")) or os.path.isfile(os.path.join(cwd, ".mcp.json")) \
            or "claude" in overrides:
        found.append("claude")
    if os.path.isdir(os.path.join(HOME, ".config", "opencode")) \
            or os.path.isfile(os.path.join(cwd, "opencode.json")) or "opencode" in overrides:
        found.append("opencode")
    return found


def _obtain_and_install(args, src, val):
    is_url = val.lower().startswith(("http://", "https://"))
    tmp = None
    path = val
    if is_url:
        if args.dry_run:
            _say(f"[dry-run] 将下载 {val}")
            return None
        tmp = tempfile.mkdtemp(prefix="copycatch_dl_")
        path = download(val, tmp)
        expected = (args.sha256 or fetch_sha_sidecar(val, tmp) or "").lower() or None
    else:
        if not os.path.exists(path):
            raise SetupError(f"来源不存在：{path}")
        expected = (args.sha256 or _read_sha_sidecar(path) or "").lower() or None
    if expected:
        got = sha256_file(path)
        if got != expected:
            raise SetupError(f"sha256 不匹配：期望 {expected}，实际 {got}（{path}）")
        _say("sha256 校验通过")
    else:
        _warn("未提供 sha256（--sha256 或同名 .sha256.txt），跳过完整性校验")
    kind = args.kind if args.kind != "auto" else guess_kind(path)
    if not kind:
        raise SetupError(f"认不出产物类型：{path}（用 --kind 指定）")
    eng_path, home = install_artifact(path, kind, args.dry_run)
    if args.dry_run or not eng_path:
        return None
    _write_agent_json(engine=eng_path, home=home)
    _say(f"已写 {AGENT_JSON}")
    eng = cc_agent.find_engine()
    if not eng:
        raise SetupError("安装后仍找不到引擎")
    return eng


def _err_no_engine():
    _warn("找不到 CopyCatch 引擎，且没有可用的下载来源。")
    for line in [
        "给它一个来源（任选）：",
        "  python scripts/setup.py --from <引擎 zip / 引擎 exe / 安装包 的本地路径或 URL>",
        "  或设环境变量 COPYCATCH_DOWNLOAD_URL=<URL>",
        "  或在 ~/.copycatch/agent.json 里写 {\"download_url\": \"...\"}",
        "  或把产物放进 ~/Downloads（文件名以 copycatch 开头，.zip/.exe）",
        "发布产物可用仓库里的 agent/package_runtime.py 打包（引擎 exe + sha256）。",
    ]:
        _warn(line)


if __name__ == "__main__":
    sys.exit(main())
