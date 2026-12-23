"""逐个以子进程执行历史自检脚本。

这些脚本共用模块级状态（临时库、登录限速的全局字典），放在同一进程里
互相影响；子进程隔离后每个脚本都是干净环境，失败时 stderr 里能看到
具体是哪个 check 标签挂了。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent

SCRIPTS = [
    "selftest.py",
    "test_web.py",
    "test_fixes.py",
    "test_features.py",
    "test_reliability.py",
    "test_insight.py",
]


@pytest.mark.parametrize("script", SCRIPTS)
def test_script_passes(script: str) -> None:
    env = dict(os.environ, MI_NOTIFIER_NO_CONFIG_WRITEBACK="1")
    proc = subprocess.run(
        [sys.executable, str(TESTS_DIR / script)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        pytest.fail(
            f"{script} 失败（exit={proc.returncode}）\n"
            f"--- stdout 末尾 ---\n{proc.stdout[-3000:]}\n"
            f"--- stderr 末尾 ---\n{proc.stderr[-3000:]}"
        )
