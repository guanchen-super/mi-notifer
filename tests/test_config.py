"""配置加载的边界：目录、空文件、YAML 语法错误，以及致命/建议项的区分。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from src import config as cfgmod

ROOT = Path(__file__).resolve().parent.parent


def test_directory_path_is_rejected(tmp_path):
    target = tmp_path / "config.yaml"
    target.mkdir()
    with pytest.raises(RuntimeError, match="目录"):
        cfgmod.load_config(target)


def test_missing_path_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        cfgmod.load_config(tmp_path / "missing" / "config.yaml")


def test_example_config_loads():
    cfg = cfgmod.load_config()
    assert cfg["provider"]["active"] in ("mijia_cloud", "home_assistant")
    assert "detection" in cfg and "report" in cfg


def test_interval_minutes_range_is_validated():
    cfg = cfgmod.load_config()
    cfg["detection"]["interval_minutes"] = 2000
    assert any("interval_minutes" in e for e in cfgmod.validate(cfg))

    cfg["detection"]["interval_minutes"] = "10"
    assert any("interval_minutes" in e for e in cfgmod.validate(cfg))

    cfg["detection"]["interval_minutes"] = 10
    assert not any("interval_minutes" in e for e in cfgmod.validate(cfg))


def test_yaml_syntax_error_reports_position(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text('provider:\n  active: "mijia_cloud\n', encoding="utf-8")
    with pytest.raises(RuntimeError) as excinfo:
        cfgmod.load_config(target)
    message = str(excinfo.value)
    assert "YAML 语法错误" in message
    assert "行" in message


def test_empty_file_is_rejected(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="空的"):
        cfgmod.load_config(target)


def test_non_mapping_root_is_rejected(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="顶层"):
        cfgmod.load_config(target)


def test_example_config_has_no_fatal_errors():
    cfg = cfgmod.load_config()
    # 示例配置故意留着空的 Bark key：这属于"能启动但功能不完整"，不能阻止启动
    assert cfgmod.validate_fatal(cfg) == []
    assert any("Bark" in p for p in cfgmod.validate_advisory(cfg))


def test_validate_reports_advisory_without_failing(tmp_path):
    cfg = cfgmod.load_config()
    cfg["report"]["db_path"] = str(tmp_path / "app.db")
    cfg["report"]["dir"] = str(tmp_path / "reports")
    cfg["notify"]["bark"]["enabled"] = True
    cfg["notify"]["bark"]["key"] = ""
    target = tmp_path / "config.yaml"
    target.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "src.main", "--config", str(target), "--validate"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=90,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output
    assert "提示" in output
    assert "Bark" in output


def test_bad_config_refuses_to_start(tmp_path):
    cfg = cfgmod.load_config()
    cfg["report"]["db_path"] = str(tmp_path / "app.db")
    cfg["report"]["dir"] = str(tmp_path / "reports")
    cfg["notify"]["bark"]["enabled"] = False
    cfg["detection"]["interval_minutes"] = 2000
    target = tmp_path / "config.yaml"
    target.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "src.main", "--config", str(target), "--no-web"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=90,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 2, output
    assert "interval_minutes" in output
    assert "已拒绝启动" in output
