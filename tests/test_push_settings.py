"""推送一键总开关、屏蔽时段与耗材阈值报告的回归测试。"""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from werkzeug.security import generate_password_hash

from src.app_context import AppContext
from src.models import CheckResult, Consumable, Device, DeviceState, Event
from src.profiles import STATE_PROVIDER
from src.push_gate import PushReport, in_quiet_window
from src.web.app import create_app

CSRF = {"X-CSRF-Token": "t"}


def _base_cfg(tmp_path, *, provider="home_assistant"):
    return {
        "provider": {
            "active": provider,
            "mijia_cloud": {"auth_file": str(tmp_path / "auth.json")},
            "home_assistant": {"url": "http://127.0.0.1:1", "token": "t"},
        },
        "detection": {
            "offline_threshold": 1,
            "cloud_failure_ratio": 0.95,
            "cloud_failure_min_devices": 99,
            "recovery_cooldown_minutes": 0,
            "cron": "*/5 * * * *",
            "timezone": "Asia/Shanghai",
        },
        "heartbeat": {"enabled": False, "interval_hours": 24},
        "report": {
            "db_path": str(tmp_path / "app.db"),
            "dir": str(tmp_path / "reports"),
            "retention_days": 0,
            "generate_markdown": False,
        },
        "notify": {
            "bark": {"enabled": False, "server": "https://api.day.app",
                     "key": "", "group": "mi-notifier"},
            "home_assistant": {"enabled": False, "service": ""},
            "deadman": {"url": ""},
            "consumable": {"enabled": True, "threshold": 20},
            "push": {"enabled": True, "quiet_start": "", "quiet_end": "",
                     "threshold_report_time": "09:00"},
        },
        "log_level": "INFO",
    }


class _Capture:
    def __init__(self):
        self.sent: list[Event] = []

    def should_send(self, event):
        return True

    def send(self, event):
        self.sent.append(event)
        return True


@pytest.fixture()
def ctx(tmp_path):
    return AppContext(base_cfg=_base_cfg(tmp_path))


@pytest.fixture()
def client(ctx):
    ctx.storage.save_user("admin", generate_password_hash("test1234"))
    app = create_app(ctx)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "admin"
        sess["_csrf_token"] = "t"
    return c


class _Provider:
    def __init__(self, devices=None, consumables=None):
        self.devices = devices or []
        self.consumables = consumables or []

    def fetch(self):
        return CheckResult(provider="home_assistant", checked_at=datetime.now(),
                           devices=list(self.devices))

    def fetch_consumables(self):
        return list(self.consumables)


def test_quiet_window_cross_midnight():
    assert in_quiet_window(datetime(2026, 1, 1, 23, 30), "22:00", "07:00")
    assert in_quiet_window(datetime(2026, 1, 1, 6, 59), "22:00", "07:00")
    assert not in_quiet_window(datetime(2026, 1, 1, 7, 0), "22:00", "07:00")
    assert not in_quiet_window(datetime(2026, 1, 1, 12, 0), "", "")
    assert not in_quiet_window(datetime(2026, 1, 1, 12, 0), None, None)


def test_master_switch_discards_and_resets_without_backfill(ctx, client, monkeypatch):
    cap = _Capture()
    monkeypatch.setattr("src.app_context.build_notifiers", lambda cfg: [cap])
    ctx.build_provider = lambda: _Provider([
        Device(did="d1", name="客厅灯", state=DeviceState.OFFLINE)
    ])

    # 关闭总开关
    resp = client.post("/push-settings", headers=CSRF, data={"csrf_token": "t"})
    assert resp.status_code == 200
    assert ctx.push_gate.enabled is False

    ctx.run_check(notify=True)
    assert cap.sent == [], "关闭期间所有报告一律丢弃"
    assert ctx.storage.pending_push_reports() == []
    rows = ctx.storage.recent_events(10)
    assert rows and all(r["notified"] == 2 for r in rows), "事件标记为已丢弃，不会补发"

    # 重新开启：状态重置，不补推关闭期间的报告
    resp = client.post("/push-settings", headers=CSRF,
                       data={"csrf_token": "t", "push_enabled": "on"})
    assert resp.status_code == 200
    assert ctx.push_gate.enabled is True
    states = ctx.storage.all_device_states(STATE_PROVIDER)
    assert states
    assert all(s["consecutive_offline"] == 0 and s["notified_offline"] == 0
               for s in states.values())

    ctx.run_check(notify=True)
    assert len(cap.sent) == 1, "重新开启后以初始状态重新记录，只推本次新报告"
    assert "客厅灯" in cap.sent[0].message
    assert all(r["notified"] != 0 for r in ctx.storage.recent_events(10)), \
        "关闭期间的事件没有被补推"


def test_quiet_window_only_configurable_when_enabled(ctx, client):
    # 总开关关闭时提交的屏蔽时段被忽略
    client.post("/push-settings", headers=CSRF,
                data={"csrf_token": "t", "quiet_start": "23:00", "quiet_end": "06:00"})
    assert ctx.push_gate.settings()["quiet_start"] == ""

    # 开启后可配置
    client.post("/push-settings", headers=CSRF,
                data={"csrf_token": "t", "push_enabled": "on",
                      "quiet_start": "22:00", "quiet_end": "07:00",
                      "threshold_report_time": "18:30"})
    st = ctx.push_gate.settings()
    assert (st["quiet_start"], st["quiet_end"]) == ("22:00", "07:00")
    assert st["threshold_report_time"] == "18:30"

    # 非法时段、非法时间、非法阈值均不落库
    resp = client.post("/push-settings", headers=CSRF,
                       data={"csrf_token": "t", "push_enabled": "on",
                             "quiet_start": "bad", "quiet_end": "07:00",
                             "threshold_report_time": "18:30",
                             "consumable_rows": "1", "c_0_name": "滤芯",
                             "c_0_threshold": "150", "c_0_enabled": "on"})
    assert "格式" in resp.data.decode("utf-8")
    assert ctx.push_gate.settings()["quiet_start"] == "22:00"
    assert ctx.storage.all_consumable_configs() == {}


def test_quiet_window_dedupes_latest_report_per_device(ctx, monkeypatch):
    cap = _Capture()
    monkeypatch.setattr("src.notifiers.build_notifiers", lambda cfg: [cap])
    ctx.runtime.set("push_quiet_start", "22:00")
    ctx.runtime.set("push_quiet_end", "07:00")
    quiet = datetime(2026, 1, 1, 23, 0)
    after = datetime(2026, 1, 1, 7, 30)

    reports = [
        PushReport("dev-1", "device_offline", "设备离线：灯", "第 1 份"),
        PushReport("dev-2", "device_offline", "设备离线：插座", "另一台"),
        PushReport("dev-1", "device_recovered", "设备恢复在线：灯", "第 2 份（最新）"),
    ]
    ctx.push_gate.submit(reports, now=quiet)
    assert cap.sent == [], "屏蔽时段内不立即推送"
    assert ctx.push_gate.tick(now=quiet) == []

    pushed = ctx.push_gate.tick(now=after)
    assert len(pushed) == 2, "同一设备的多份报告合并为最新一条，另一台照常推送"
    assert {e.message for e in pushed} == {"第 2 份（最新）", "另一台"}
    assert ctx.storage.pending_push_reports() == []


def test_consumable_per_item_settings_and_report(ctx, client, monkeypatch):
    cap = _Capture()
    monkeypatch.setattr("src.app_context.build_notifiers", lambda cfg: [cap])
    monkeypatch.setattr("src.notifiers.build_notifiers", lambda cfg: [cap])
    ctx.runtime.set("provider", "mijia_cloud")
    ctx.runtime.set("threshold_report_time", "23:59")
    items = [
        Consumable(did="d1", device="净水器", name="滤芯", percent=15, state=1),
        Consumable(did="d2", device="门锁", name="电池", percent=10, state=3,
                   is_battery=True),
        Consumable(did="d3", device="加湿器", name="滤网", percent=50, state=1),
    ]
    ctx.build_provider = lambda: _Provider(consumables=items)

    # 净水器阈值调高到 30 且加入报告；门锁关闭；加湿器阈值 60 但不加入报告
    client.post("/push-settings", headers=CSRF, data={
        "csrf_token": "t", "push_enabled": "on", "threshold_report_time": "23:59",
        "consumable_rows": "3",
        "c_0_key": "d1|滤芯", "c_0_did": "d1", "c_0_device": "净水器", "c_0_name": "滤芯",
        "c_0_enabled": "on", "c_0_threshold": "30", "c_0_in_report": "on",
        "c_1_key": "d2|电池", "c_1_did": "d2", "c_1_device": "门锁", "c_1_name": "电池",
        "c_1_threshold": "20", "c_1_in_report": "on",
        "c_2_key": "d3|滤网", "c_2_did": "d3", "c_2_device": "加湿器", "c_2_name": "滤网",
        "c_2_enabled": "on", "c_2_threshold": "60",
    })

    low = ctx.check_consumables(scheduled=True)
    assert {c.name for c in low} == {"滤芯", "滤网"}
    assert cap.sent == [], "仅有单独阈值报告，未到设定时间不推送"

    pending = ctx.storage.pending_threshold_reports()
    assert len(pending) == 1 and "提醒阈值 30%" in pending[0]["message"]
    assert "电池" not in pending[0]["message"], "关闭的耗材不参与"
    assert "滤网" not in pending[0]["message"], "未勾选加入报告的耗材不写入报告"

    report = ctx.reporter.generate(
        CheckResult(provider="mijia_cloud", checked_at=datetime.now(), devices=[]), []
    )
    assert "## 耗材阈值提醒" in report and "提醒阈值 30%" in report

    # 到达用户设定时间，独立阈值报告推送一次
    ctx.push_gate.tick(now=datetime(2026, 1, 1, 23, 59))
    assert len(cap.sent) == 1 and "提醒阈值 30%" in cap.sent[0].message
    ctx.push_gate.tick(now=datetime(2026, 1, 2, 0, 1))
    assert len(cap.sent) == 1, "同一批阈值报告只推送一次"


def test_threshold_info_carried_with_other_reports(ctx, monkeypatch):
    cap = _Capture()
    monkeypatch.setattr("src.notifiers.build_notifiers", lambda cfg: [cap])
    ctx.runtime.set("threshold_report_time", "23:59")

    ctx.push_gate.submit([
        PushReport("consumable:d1|滤芯", "consumable_threshold", "滤芯",
                   "净水器 · 滤芯：剩余 8%（提醒阈值 20%）",
                   {"key": "d1|滤芯"}, report_type="threshold")
    ], standalone_due=False)
    assert cap.sent == [], "没有其他报告时，独立阈值报告等待设定时间"

    ctx.push_gate.submit([
        PushReport("dev-1", "device_offline", "设备离线：灯", "客厅灯连续离线 2 次")
    ], standalone_due=False)
    assert len(cap.sent) == 1
    assert "客厅灯连续离线 2 次" in cap.sent[0].message
    assert "提醒阈值 20%" in cap.sent[0].message, "阈值信息携带在报告中一并推送"

    # 已经随其他报告推送，设定时间不再单独推一遍
    ctx.push_gate.tick(now=datetime(2026, 1, 1, 23, 59))
    assert len(cap.sent) == 1


def test_push_settings_page_and_defaults(client, ctx):
    resp = client.get("/push-settings")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "推送与耗材提醒" in html
    assert "一键总开关" in html and "屏蔽时间段" in html
    assert "加入报告" in html and 'value="09:00"' in html
    assert 'name="push_enabled" id="push-enabled" checked' in html, "总开关默认开启"

    # 默认开启、20%、加入报告
    client.post("/push-settings", headers=CSRF, data={
        "csrf_token": "t", "push_enabled": "on",
        "consumable_rows": "1", "c_0_did": "d9", "c_0_device": "空气净化器",
        "c_0_name": "HEPA 滤芯", "c_0_enabled": "on", "c_0_threshold": "20",
        "c_0_in_report": "on",
    })
    conf = ctx.storage.all_consumable_configs()["d9|HEPA 滤芯"]
    assert conf["enabled"] == 1 and conf["threshold"] == 20 and conf["in_report"] == 1

    html2 = client.get("/push-settings").data.decode("utf-8")
    assert "空气净化器" in html2 and "HEPA 滤芯" in html2 and 'value="20"' in html2
