"""配置加载的边界：bind mount 把文件挂成目录时要给出可操作的错误。"""
from __future__ import annotations

import pytest

from src import config as cfgmod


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
