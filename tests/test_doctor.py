"""--doctor 自检：不依赖米家登录也能跑通，并明确标注 HA 未实测。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_doctor_passes_without_mijia_auth(tmp_path):
    cfg = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text(encoding="utf-8"))
    cfg["provider"]["active"] = "home_assistant"
    cfg["provider"]["home_assistant"] = {"url": "http://ha.local:8123", "token": "demo"}
    cfg["report"]["db_path"] = str(tmp_path / "app.db")
    cfg["report"]["dir"] = str(tmp_path / "reports")
    cfg["notify"]["bark"]["enabled"] = False
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    env = dict(os.environ, WEB_PORT="0")  # 端口 0 = 让系统分配，避免测试环境冲突
    proc = subprocess.run(
        [sys.executable, "-m", "src.main", "--doctor", "--config", str(path)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=90, env=env,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "自检通过" in out
    assert "未在真实 HA 上实测" in out
