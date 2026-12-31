#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本 skill 装到其他 coding agent 的 skills 目录（stdlib-only，可离线运行）。

用法（在任意目录执行都行，路径按本文件位置解析）::

    python scripts/install_skill.py --list          # 看有哪些候选目录、哪些已存在
    python scripts/install_skill.py                 # 装进所有「已存在」的候选目录，并自动 setup
    python scripts/install_skill.py --target <dir>  # 装进指定目录（<dir>/<skill 名>/）
    python scripts/install_skill.py --check         # 校验已安装副本与源逐字节一致
    python scripts/install_skill.py --no-setup      # 只拷文件，不自动接入引擎/MCP
    python scripts/install_skill.py --setup-dry-run # 自动 setup 但只预览不写

装完默认会跑一次 ``scripts/setup.py``（引擎获取/安装 + mcp 包 + MCP 注册 + 自检），
所以「装完就能用」；撤销 MCP 注册用 ``setup.py --remove-mcp``。

候选目录（按各 agent 的发现规则；只往已存在的目录装，不主动创建）：

* 项目级：``.agents/skills``、``.claude/skills``、``.opencode/skills``、``.zcode/skills``
* 用户级：``~/.agents/skills``、``~/.claude/skills``、``~/.config/opencode/skills``、
  ``~/.zcode/skills``

注意：``.agents/skills`` 是跨工具通用位置；同名的 skill 同时存在时，
``.zcode/skills`` / ``.claude/skills`` 优先级更高（用于覆盖）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_NAME = os.path.basename(SRC_DIR)

PROJECT_DIRS = (".agents/skills", ".claude/skills", ".opencode/skills", ".zcode/skills")
USER_DIRS = ("~/.agents/skills", "~/.claude/skills", "~/.config/opencode/skills",
             "~/.zcode/skills")
SKIP_DIRS = {"__pycache__", ".git", ".mypy_cache", ".pytest_cache"}
SKIP_SUFFIX = (".pyc", ".pyo")


def _candidates(cwd):
    out = []
    for d in PROJECT_DIRS:
        out.append((os.path.join(cwd, d), "项目级"))
    for d in USER_DIRS:
        out.append((os.path.expanduser(d), "用户级"))
    return out


def _iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if fn.endswith(SKIP_SUFFIX) or fn == ".DS_Store":
                continue
            full = os.path.join(dirpath, fn)
            yield full, os.path.relpath(full, root)


def _install(target_root):
    dest = os.path.join(target_root, SKILL_NAME)
    if os.path.isdir(dest) and os.path.samefile(dest, SRC_DIR):
        raise SystemExit(f"目标就是源目录本身，无需安装：{dest}")
    os.makedirs(dest, exist_ok=True)
    n = 0
    for src, rel in _iter_files(SRC_DIR):
        dst = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(src, "rb") as a, open(dst, "wb") as b:
            b.write(a.read())
        n += 1
    return dest, n


def _check(target_root):
    dest = os.path.join(target_root, SKILL_NAME)
    problems = []
    if not os.path.isdir(dest):
        return [f"未安装：{dest}"]
    src_files = {rel for _s, rel in _iter_files(SRC_DIR)}
    dst_files = {rel for _s, rel in _iter_files(dest)}
    for rel in sorted(src_files - dst_files):
        problems.append(f"缺文件：{rel}")
    for rel in sorted(dst_files - src_files):
        problems.append(f"多出文件：{rel}")
    for rel in sorted(src_files & dst_files):
        with open(os.path.join(SRC_DIR, rel), "rb") as a, \
                open(os.path.join(dest, rel), "rb") as b:
            if a.read() != b.read():
                problems.append(f"内容不一致：{rel}")
    return problems


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)   # 与子进程 setup 的输出保序
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description=f"安装 skill「{SKILL_NAME}」")
    ap.add_argument("--list", action="store_true", help="列出候选目录与安装状态")
    ap.add_argument("--target", help="装进指定目录（作为 skills 根目录）")
    ap.add_argument("--check", action="store_true", help="校验已安装副本")
    ap.add_argument("--no-setup", action="store_true",
                    help="只拷文件，不自动跑 setup（引擎获取/安装 + MCP 注册 + 自检）")
    ap.add_argument("--setup-dry-run", action="store_true",
                    help="setup 只预览不写（配合默认的自动 setup）")
    ap.add_argument("--cwd", default=os.getcwd(), help="项目级目录的基准（默认当前目录）")
    args = ap.parse_args(argv)

    if args.target:
        roots = [(os.path.abspath(args.target), "指定")]
    else:
        roots = _candidates(os.path.abspath(args.cwd))

    if args.list:
        for path, kind in roots:
            dest = os.path.join(path, SKILL_NAME)
            state = "已安装" if os.path.isdir(dest) else ("目录存在" if os.path.isdir(path) else "目录不存在")
            print(f"[{kind}] {path}  →  {state}")
        return 0

    if args.check:
        bad = 0
        for path, kind in roots:
            if not os.path.isdir(path):
                continue
            problems = _check(path)
            if problems:
                bad += 1
                print(f"[{kind}] {path}：")
                for p in problems:
                    print(f"    - {p}")
            else:
                print(f"[{kind}] {path}：一致 ✓")
        return 1 if bad else 0

    installed = 0
    dests = []
    for path, kind in roots:
        if not args.target and not os.path.isdir(path):
            continue
        dest, n = _install(path)
        print(f"[{kind}] 已安装 {n} 个文件 → {dest}")
        installed += 1
        dests.append(dest)
    if not installed:
        print("没有找到任何已存在的候选 skills 目录。", file=sys.stderr)
        print("用 --target <目录> 显式指定，或先在目标 agent 里创建对应目录"
              "（如 .claude/skills、.agents/skills、~/.config/opencode/skills）。",
              file=sys.stderr)
        return 1

    # 装完自动跑 setup（引擎获取/安装 + mcp 包 + MCP 注册 + 自检），做到"装完就能用"。
    # 只对第一处安装跑（多处安装时其余副本共用同一份引擎与 MCP 注册）。
    if args.no_setup:
        print("已指定 --no-setup：跳过引擎/MCP 接入。稍后可手动跑："
              f"python {os.path.join(dests[0], 'scripts', 'setup.py')}")
    else:
        setup = os.path.join(dests[0], "scripts", "setup.py")
        cmd = [sys.executable, setup] + (["--dry-run"] if args.setup_dry_run else [])
        print(f"\n=== 自动 setup（{setup}）===")
        rc = subprocess.call(cmd)
        if rc != 0:
            print(f"setup 未完全成功（rc={rc}）。可重跑：python {setup} --dry-run 先看要改什么。",
                  file=sys.stderr)
            return rc

    print("\n提示：装完在目标 agent 里新开一轮对话，描述里带上「论文图片查重 / "
          "AI 生成鉴定 / 数据核查」即可触发；也可以直接 /skill 调用。")
    print("撤销 MCP 注册：python <skill>/scripts/setup.py --remove-mcp")
    return 0


if __name__ == "__main__":
    sys.exit(main())
