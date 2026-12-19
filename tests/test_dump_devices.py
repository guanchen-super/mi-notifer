"""--dump-devices：原始字段导出必须脱敏，不能把设备 token 打到终端。"""
from __future__ import annotations

from src.main import _mask_device


def test_mask_device_hides_sensitive_fields():
    raw = {
        "did": "123",
        "name": "客厅灯",
        "token": "secret-token",
        "uid": 987654,
        "mac": "aa:bb:cc:dd:ee:ff",
        "localip": "192.168.1.20",
        "internet_ip": "203.0.113.9",
        "room_name": "客厅",
        "extra": {"fw_version": "1.0.5", "token": "nested"},
    }

    masked = _mask_device(raw)

    assert masked["did"] == "123"
    assert masked["room_name"] == "客厅"
    assert masked["extra"]["fw_version"] == "1.0.5"
    for key in ("token", "uid", "mac", "localip", "internet_ip"):
        assert masked[key] == "***"
    assert masked["extra"]["token"] == "***"
    # 不能修改原对象：检测流程还要用原始 raw
    assert raw["token"] == "secret-token"


def test_mask_device_tolerates_non_dict():
    assert _mask_device("oops") == {}
