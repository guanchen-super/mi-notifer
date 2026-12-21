"""报告里的可选列：固件/信号有值才出现，归属网关显示设备名。"""
from __future__ import annotations

from datetime import datetime

from src.models import CheckResult, Device, DeviceState
from src.reporter import Reporter
from src.storage import Storage


def _report(tmp_path, devices) -> str:
    storage = Storage(str(tmp_path / "r.db"))
    reporter = Reporter({"report": {"dir": str(tmp_path), "generate_markdown": False}}, storage)
    result = CheckResult(provider="mijia_cloud", checked_at=datetime.now(), devices=devices)
    return reporter.generate(result, [], write_files=False)


def test_report_adds_fw_and_signal_only_when_present(tmp_path):
    gateway = Device(did="gw", name="网关", state=DeviceState.ONLINE,
                     raw={"display_name": "米家多模网关"})
    child = Device(did="c1", name="温湿度", state=DeviceState.OFFLINE, parent_did="gw",
                   model="lumi.sensor_ht", raw={
                       "display_name": "温湿度", "group": "客厅",
                       "extra": {"fw_version": "1.0.3"}, "rssi": -61,
                   })

    text = _report(tmp_path, [gateway, child])

    assert "| 固件 |" in text and "1.0.3" in text
    assert "| 信号 |" in text and "-61 dBm" in text
    # 归属列显示网关设备名，而不是 did
    assert "米家多模网关" in text


def test_report_without_extra_fields_keeps_table_narrow(tmp_path):
    device = Device(did="d1", name="台灯", state=DeviceState.OFFLINE,
                    raw={"display_name": "台灯", "group": "书房"})

    text = _report(tmp_path, [device])

    assert "| 固件 |" not in text
    assert "| 信号 |" not in text
