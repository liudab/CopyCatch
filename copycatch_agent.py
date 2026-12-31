#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CopyCatch agent 桥的便捷入口。

等价于 ``python agent/cc_agent.py ...``，只是让人不必记子目录路径::

    python copycatch_agent.py doctor
    python copycatch_agent.py analyze --input <路径> --json

实现全部在 ``agent/cc_agent.py``（stdlib-only）与 ``agent/cc_report.py``；
skill 分发时拷走的是 ``agent/`` 下那两个文件，不依赖本 shim。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent"))

import cc_agent  # noqa: E402

if __name__ == "__main__":
    sys.exit(cc_agent.main())
