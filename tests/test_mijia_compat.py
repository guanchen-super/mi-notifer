"""mijiaAPI 升级回归：库存在时校验扫码用的私有方法仍在。

requirements.txt 锁的是 5.0.x。升级前先跑这个文件：方法改名会在这里失败，
而不是等用户扫码时看到一句 AttributeError。库未安装时自动跳过。
"""
from __future__ import annotations

import pytest

from src import mijia_compat


def test_adapter_exposes_entrypoints():
    for name in ("open_api", "qr_start", "qr_finish", "refresh",
                 "list_devices", "list_shared_devices", "list_consumables"):
        assert callable(getattr(mijia_compat, name))


def test_qr_capabilities_present():
    mijia = pytest.importorskip("mijiaAPI", reason="当前环境没有安装 mijiaAPI")
    missing = mijia_compat.missing_capabilities(mijia.mijiaAPI)
    assert not missing, (
        f"mijiaAPI 升级后扫码私有方法改名/删除：{missing}；"
        "请同步 src/mijia_compat.py 并把 requirements.txt 的上界改回已验证版本"
    )


def test_qr_start_reports_version_mismatch():
    class _NoQr:
        pass

    with pytest.raises(RuntimeError, match="_get_qr_login_data"):
        mijia_compat.qr_start(_NoQr())


def test_qr_finish_reports_version_mismatch():
    class _NoQr:
        pass

    with pytest.raises(RuntimeError, match="_complete_qr_login"):
        mijia_compat.qr_finish(_NoQr(), {})


def test_qr_start_rejects_non_dict():
    class _Bad:
        def _get_qr_login_data(self):
            return "not-a-dict"

    with pytest.raises(RuntimeError, match="格式异常"):
        mijia_compat.qr_start(_Bad())
