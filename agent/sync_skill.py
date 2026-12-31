#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 agent/ 下的桥脚本同步进 skill 的 scripts/（逐字节副本）。

skill 要能单独分发（拷走 `.agents/skills/copycatch-academic-integrity/` 就能用），
所以它自带 `cc_agent.py` / `cc_report.py`。为避免两份实现漂移，这里用「单一源 +
逐字节副本 + 校验」管住（与本项目 GUI 两份渲染器用 cmp 对齐是同一套纪律）。

    python agent/sync_skill.py            # 同步（覆盖 skill 里的副本）
    python agent/sync_skill.py --check    # 只校验：副本必须与源逐字节一致
    python agent/sync_skill.py --check --skill-dir <别的 skill 目录>

`--check` 还会校验 SKILL.md 的 frontmatter（`---` 开头、name 与目录名一致、
有 description）。退出码：0 一致 / 1 有问题。
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "agent")
DEFAULT_SKILL = os.path.join(ROOT, ".agents", "skills", "copycatch-academic-integrity")
# (源路径相对仓库根, 落到 skill scripts/ 的文件名)
FILES = (("agent/cc_agent.py", "cc_agent.py"),
         ("agent/cc_report.py", "cc_report.py"),
         ("copycatch_mcp.py", "copycatch_mcp.py"))


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _check_frontmatter(skill_md, skill_dir):
    problems = []
    if not os.path.isfile(skill_md):
        return [f"缺 SKILL.md：{skill_md}"]
    try:
        with open(skill_md, encoding="utf-8") as fh:
            text = fh.read()
    except Exception as e:  # noqa: BLE001
        return [f"SKILL.md 读不了：{type(e).__name__}: {e}"]
    if not text.startswith("---"):
        problems.append("SKILL.md 必须以 `---` 开头（frontmatter）")
        return problems
    end = text.find("\n---", 3)
    if end < 0:
        problems.append("SKILL.md frontmatter 没有闭合的 `---`")
        return problems
    fm = text[3:end]
    name = None
    has_desc = False
    for line in fm.splitlines():
        s = line.strip()
        if s.startswith("name:"):
            name = s[len("name:"):].strip().strip("'\"")
        elif s.startswith("description:"):
            has_desc = bool(s[len("description:"):].strip())
    dir_name = os.path.basename(os.path.normpath(skill_dir))
    if not name:
        problems.append("SKILL.md frontmatter 缺 name")
    elif name != dir_name:
        problems.append(f"SKILL.md 的 name={name!r} 与目录名 {dir_name!r} 不一致")
    if not has_desc:
        problems.append("SKILL.md frontmatter 缺 description（agent 靠它触发）")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description="同步/校验 skill 里的桥脚本副本")
    ap.add_argument("--check", action="store_true", help="只校验，不写")
    ap.add_argument("--skill-dir", default=DEFAULT_SKILL, help="skill 目录（默认仓库内）")
    args = ap.parse_args(argv)

    skill_dir = os.path.abspath(args.skill_dir)
    scripts = os.path.join(skill_dir, "scripts")
    problems = []

    for rel, name in FILES:
        src = os.path.join(ROOT, rel)
        dst = os.path.join(scripts, name)
        if not os.path.isfile(src):
            problems.append(f"源缺失：{src}")
            continue
        if args.check:
            if not os.path.isfile(dst):
                problems.append(f"副本缺失：{dst}")
            elif _read(dst) != _read(src):
                problems.append(f"副本与源不一致：{dst}（源 {src}）")
        else:
            os.makedirs(scripts, exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(_read(src))
            print(f"[sync] {src} -> {dst}")

    problems += _check_frontmatter(os.path.join(skill_dir, "SKILL.md"), skill_dir)

    if problems:
        for p in problems:
            print(f"[sync] 问题：{p}", file=sys.stderr)
        return 1
    print(f"[sync] {'校验通过' if args.check else '同步完成'}：{skill_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
