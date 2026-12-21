"""打包与模板的静态约定：防止回退到"挂文件"或漏带 entrypoint。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_compose_mounts_config_directory():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # 开源版用相对路径 ./config，NAS 版用 /share/Container/mi-notifier/config；
    # 两者都是挂整个目录，只要求目标端是 /app/config 即可
    assert any(f"{src}:/app/config" in text for src in ("./config", "/share/Container/mi-notifier/config"))
    # 旧写法：挂单个文件，宿主机缺文件时会被 Docker 建成目录
    assert "config/config.yaml:/app/config/config.yaml" not in text


def test_dockerfile_ships_default_config_and_entrypoint():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "config.default.yaml" in text
    assert "docker-entrypoint.sh" in text
    assert "ENTRYPOINT" in text


def test_entrypoint_never_overwrites_existing_config():
    script = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert '[ -f "$CONFIG" ]' in script
    assert '[ -d "$CONFIG" ]' in script  # 目录要显式拦截，cp 到目录会"成功"


def test_datasource_form_is_scoped_by_id():
    """导航栏的退出按钮也是 form，按标签名取会拿错表单（曾导致"未知数据源"）。"""
    tpl = (ROOT / "src/web/templates/datasource.html").read_text(encoding="utf-8")
    assert 'id="ds-form"' in tpl
    assert "getElementById('ds-form')" in tpl
    assert "querySelector('form')" not in tpl
