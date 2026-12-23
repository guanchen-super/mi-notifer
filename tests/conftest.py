"""pytest 入口：让 src 可导入，并把脚本式自检排除在收集之外。

tests/ 下多数文件是历史上"导入即执行"的脚本（print OK + assert）。pytest
直接收集会在 import 阶段就跑完整套，失败只报第一个断言，而且模块级状态
（临时库、登录限速的全局字典）会互相污染。这里统一排除，改由
test_selfchecks.py 用子进程逐个执行，输出完整、环境干净。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 回归测试不应把 Web 保存的设置写回仓库里的 config.yaml
import os
os.environ.setdefault("MI_NOTIFIER_NO_CONFIG_WRITEBACK", "1")

collect_ignore = [
    "selftest.py",
    "test_web.py",
    "test_fixes.py",
    "test_features.py",
    "test_reliability.py",
    "test_insight.py",
]
