"""本轮加固的回归用例。

覆盖：网关抑制改用档案级结论、HA 单实体产出与档案折叠、检测时间基准、
长期缺席档案清零、手动检测节流、/healthz、临时静音、最后在线时间、
同轮离线汇总。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from src.app_context import AppContext, CheckThrottled
from src.detector import Detector
from src.models import CheckResult, Device, DeviceState
from src.profiles import STATE_PROVIDER
from src.storage import Storage


def dev(did: str, name: str | None = None, state: DeviceState = DeviceState.OFFLINE,
        parent: str = "") -> Device:
    return Device(did=did, name=name or did, state=state, parent_did=parent)


def result(*devices: Device, at: datetime | None = None,
           provider: str = "mijia_cloud") -> CheckResult:
    return CheckResult(provider=provider, checked_at=at or datetime.now(),
                       devices=list(devices))


@pytest.fixture()
def storage(tmp_path) -> Storage:
    return Storage(str(tmp_path / "t.db"), retention_days=1)


@pytest.fixture()
def detector(storage) -> Detector:
    cfg = {
        "detection": {
            "offline_threshold": 2,
            "cloud_failure_ratio": 0.95,
            "cloud_failure_min_devices": 99,
            "recovery_cooldown_minutes": 30,
            "suppress_gateway_children": True,
        },
        "heartbeat": {"enabled": False},
    }
    return Detector(cfg, storage)


@pytest.fixture()
def app_ctx(tmp_path) -> AppContext:
    cfg = {
        "provider": {
            "active": "home_assistant",
            "mijia_cloud": {"auth_file": str(tmp_path / "auth.json")},
            "home_assistant": {"url": "http://127.0.0.1:1", "token": "t"},
        },
        "detection": {
            "offline_threshold": 2,
            "cloud_failure_ratio": 0.95,
            "cloud_failure_min_devices": 99,
            "recovery_cooldown_minutes": 30,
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
        "notify": {"bark": {"enabled": False, "server": "https://api.day.app",
                            "key": "", "group": "mi-notifier"}},
        "log_level": "INFO",
    }
    return AppContext(base_cfg=cfg)


class _FakeProvider:
    def __init__(self, count: int):
        self.count = count

    def fetch(self) -> CheckResult:
        return CheckResult(
            provider="home_assistant",
            checked_at=datetime.now(),
            devices=[dev(f"d{i}", f"设备{i}", DeviceState.OFFLINE) for i in range(self.count)],
        )


class _FakeNotifier:
    name = "fake"

    def __init__(self):
        self.sent = []

    def should_send(self, event) -> bool:
        return True

    def send(self, event) -> bool:
        self.sent.append(event)
        return True


# ---------- 网关抑制 ----------

def test_gateway_suppression_uses_group_verdict(storage, detector):
    """父设备多来源只部分离线（all 模式）时，子设备不能被抑制。

    旧实现看单台父设备 state == OFFLINE 就抑制，于是父设备档案级"没离线"、
    子设备又被压掉，整组静默。
    """
    storage.save_profile("网关", "网关", "", False, None, False, "网关")
    storage.save_name_alias("mijia_cloud", "gw-a", "网关 主", "网关")
    storage.save_name_alias("mijia_cloud", "gw-b", "网关 备", "网关")

    gw_off = dev("gw-a", "网关 主", DeviceState.OFFLINE)
    gw_on = dev("gw-b", "网关 备", DeviceState.ONLINE)
    child = dev("sub-1", "温湿度计", DeviceState.OFFLINE, parent="gw-a")

    detector.evaluate(result(gw_off, gw_on, child), dry_run=False)
    row = storage.get_device_state(STATE_PROVIDER, "did:sub-1")
    assert row is not None and row["consecutive_offline"] == 1

    events = detector.evaluate(result(gw_off, gw_on, child), dry_run=False)
    assert any(e.kind == "device_offline" and "温湿度计" in e.title for e in events)


def test_gateway_offline_merges_children(storage, detector):
    parent = dev("gw", "网关", DeviceState.OFFLINE)
    c1 = dev("c1", "子设备1", DeviceState.OFFLINE, parent="gw")
    c2 = dev("c2", "子设备2", DeviceState.OFFLINE, parent="gw")

    detector.evaluate(result(parent, c1, c2), dry_run=False)
    events = detector.evaluate(result(parent, c1, c2), dry_run=False)

    offline = [e for e in events if e.kind == "device_offline"]
    assert len(offline) == 1 and "2 台子设备" in offline[0].message
    # 被抑制的子设备不推进计数
    assert storage.get_device_state(STATE_PROVIDER, "did:c1")["consecutive_offline"] == 0


# ---------- 时间基准 ----------

def test_recovered_at_uses_checked_at(storage, detector):
    at = datetime.now() - timedelta(hours=2)
    offline = dev("x", "灯", DeviceState.OFFLINE)
    detector.evaluate(result(offline, at=at), dry_run=False)
    detector.evaluate(result(offline, at=at), dry_run=False)
    detector.evaluate(result(dev("x", "灯", DeviceState.ONLINE), at=at), dry_run=False)

    row = storage.get_device_state(STATE_PROVIDER, "did:x")
    assert row["recovered_at"] == at.isoformat(timespec="seconds")


# ---------- 长期缺席的档案 ----------

def test_long_absent_profile_is_reset(storage, detector):
    offline = dev("x", "灯", DeviceState.OFFLINE)
    detector.evaluate(result(offline), dry_run=False)
    detector.evaluate(result(offline), dry_run=False)
    assert storage.get_device_state(STATE_PROVIDER, "did:x")["notified_offline"] == 1

    # 把 updated_at 改到 3 天前，模拟设备早已被删除
    old = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
    with sqlite3.connect(str(storage.db_path)) as conn:
        conn.execute("UPDATE device_state SET updated_at=? WHERE provider=? AND did=?",
                     (old, STATE_PROVIDER, "did:x"))

    detector.evaluate(result(dev("y", "插座", DeviceState.ONLINE)), dry_run=False)
    row = storage.get_device_state(STATE_PROVIDER, "did:x")
    assert row["consecutive_offline"] == 0 and row["notified_offline"] == 0


def test_recent_absence_keeps_state(storage, detector):
    """切换数据源瞬间缺席不能被清零，否则切回来会重复推送。"""
    offline = dev("x", "灯", DeviceState.OFFLINE)
    detector.evaluate(result(offline), dry_run=False)
    detector.evaluate(result(offline), dry_run=False)
    detector.evaluate(result(dev("y", "插座", DeviceState.ONLINE)), dry_run=False)
    assert storage.get_device_state(STATE_PROVIDER, "did:x")["notified_offline"] == 1


# ---------- 临时静音 ----------

def test_temporary_mute_suppresses_alarm(storage, detector):
    until = (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds")
    storage.save_profile("灯", "灯", "", False, None, False, "灯", muted_until=until)
    offline = dev("x", "灯", DeviceState.OFFLINE)
    events = []
    for _ in range(2):
        events = detector.evaluate(result(offline), dry_run=False)
    assert not [e for e in events if e.kind == "device_offline"]


def test_expired_temporary_mute_alarms(storage, detector):
    until = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    storage.save_profile("灯", "灯", "", False, None, False, "灯", muted_until=until)
    offline = dev("x", "灯", DeviceState.OFFLINE)
    events = []
    for _ in range(2):
        events = detector.evaluate(result(offline), dry_run=False)
    assert any(e.kind == "device_offline" for e in events)


# ---------- 最后在线时间 ----------

def test_offline_message_includes_last_online(storage, detector):
    # 关掉冷却：本例是"在线一轮后立刻离线"，否则会被恢复冷却期挡掉
    detector.cooldown_minutes = 0
    detector.evaluate(result(dev("x", "灯", DeviceState.ONLINE)), dry_run=False)
    offline = dev("x", "灯", DeviceState.OFFLINE)
    events = []
    for _ in range(2):
        events = detector.evaluate(result(offline), dry_run=False)
    message = [e for e in events if e.kind == "device_offline"][0].message
    assert "最后在线于" in message


# ---------- HA：一实体一设备 + 档案折叠 ----------

def test_ha_entities_fold_into_one_profile(storage, detector):
    from src.providers.home_assistant import HomeAssistantProvider

    provider = HomeAssistantProvider({"url": "http://x", "token": "t"})
    check = CheckResult(provider="home_assistant", checked_at=datetime.now())
    provider._fill(check, [
        {"entity_id": "switch.a", "state": "unavailable",
         "attributes": {"friendly_name": "客厅灯 开关"}},
        {"entity_id": "sensor.a", "state": "on",
         "attributes": {"friendly_name": "客厅灯 功率"}},
    ])
    assert len(check.devices) == 2

    storage.save_profile("客厅灯", "客厅灯", "", False, None, False, "客厅灯")
    storage.save_name_alias("home_assistant", "switch.a", "客厅灯 开关", "客厅灯")
    storage.save_name_alias("home_assistant", "sensor.a", "客厅灯 功率", "客厅灯")

    events = []
    for _ in range(2):
        events = detector.evaluate(check, dry_run=False)
    # all_unavailable：一个来源不可用、另一个在线，不算离线
    assert not [e for e in events if e.kind == "device_offline"]
    assert storage.get_device_state(STATE_PROVIDER, "客厅灯")["consecutive_offline"] == 0


# ---------- 手动检测节流 / 健康检查 / 离线汇总 ----------

def test_manual_check_is_throttled(app_ctx, monkeypatch):
    monkeypatch.setattr(app_ctx, "build_provider", lambda: _FakeProvider(1))
    app_ctx.run_manual_check()
    with pytest.raises(CheckThrottled):
        app_ctx.run_manual_check()


def test_health_view_reports_staleness(app_ctx):
    assert app_ctx.health_view()["ok"] is True  # 启动宽限期内
    app_ctx.expected_period_seconds = 300
    app_ctx._last_result = CheckResult(
        provider="home_assistant",
        checked_at=datetime.now() - timedelta(hours=1),
    )
    info = app_ctx.health_view()
    assert info["ok"] is False and info["age_seconds"] >= 3600


def test_healthz_endpoint(app_ctx):
    from src.web.app import create_app

    client = create_app(app_ctx).test_client()
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.json["ok"] is True


def test_offline_digest_merges_pushes(app_ctx, monkeypatch):
    notifier = _FakeNotifier()
    monkeypatch.setattr("src.app_context.build_notifiers", lambda cfg: [notifier])
    monkeypatch.setattr(app_ctx, "build_provider", lambda: _FakeProvider(4))

    app_ctx.run_check(notify=True)
    events = app_ctx.run_check(notify=True)[1]

    assert len([e for e in events if e.kind == "device_offline"]) == 4
    assert [e.kind for e in notifier.sent] == ["offline_digest"]
    assert "4 台设备" in notifier.sent[0].title
