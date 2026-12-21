"""通知渠道（Bark / HA）与外部存活信号的行为回归。"""
from __future__ import annotations

from datetime import datetime

import pytest

from src.app_context import AppContext
from src.models import CheckResult, Device, DeviceState, Event
from src.notifiers import build_notifiers
from src.notifiers.home_assistant import HomeAssistantNotifier
from src.web.app import create_app

CSRF = {"X-CSRF-Token": "t"}


class _Resp:
    def __init__(self, status: int = 200, text: str = "ok"):
        self.status_code = status
        self.text = text

    def json(self):
        return {"ok": True}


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
        "notify": {
            "bark": {"enabled": False, "server": "https://api.day.app",
                     "key": "", "group": "mi-notifier"},
            "home_assistant": {"enabled": False, "service": ""},
            "deadman": {"url": ""},
            "consumable": {"enabled": False, "threshold": 20},
        },
        "log_level": "INFO",
    }
    return AppContext(base_cfg=cfg)


class _FakeProvider:
    def fetch(self) -> CheckResult:
        return CheckResult(
            provider="home_assistant",
            checked_at=datetime.now(),
            devices=[Device(did="d1", name="灯", state=DeviceState.ONLINE)],
        )


def test_ha_notifier_posts_to_service(monkeypatch):
    calls = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.update(url=url, headers=headers, json=json)
        return _Resp()

    monkeypatch.setattr("src.notifiers.home_assistant.requests.post", fake_post)
    notifier = HomeAssistantNotifier(
        {"enabled": True, "service": "notify.mobile_app_x"},
        {"url": "http://ha.local:8123/", "token": "tok"},
    )
    event = Event(kind="device_offline", title="设备离线：客厅灯", message="连续 2 次离线")
    assert notifier.send(event) is True
    # notify. 前缀被去掉，末尾斜杠不会拼出 //
    assert calls["url"] == "http://ha.local:8123/api/services/notify/mobile_app_x"
    assert calls["headers"]["Authorization"] == "Bearer tok"
    assert calls["json"] == {"title": event.title, "message": event.message}


def test_ha_notifier_surfaces_http_error(monkeypatch):
    monkeypatch.setattr("src.notifiers.home_assistant.requests.post",
                        lambda *a, **k: _Resp(401, "unauthorized"))
    notifier = HomeAssistantNotifier({"enabled": True, "service": "mobile_app_x"},
                                     {"url": "http://ha", "token": "t"})
    assert notifier.send(Event(kind="heartbeat", title="t", message="m")) is False
    assert "HTTP 401" in notifier.last_error
    assert "unauthorized" in notifier.last_error


def test_ha_notifier_skips_when_incomplete():
    # 缺 service / url / token 时不应发送（避免把心跳打到错误地址）
    n = HomeAssistantNotifier({"enabled": True, "service": ""},
                              {"url": "http://ha", "token": "t"})
    assert n.should_send(Event(kind="heartbeat", title="t", message="m")) is False


def test_build_notifiers_registers_both_channels():
    cfg = {
        "provider": {"home_assistant": {"url": "http://ha", "token": "t"}},
        "notify": {
            "bark": {"enabled": True, "server": "https://api.day.app", "key": "k" * 12},
            "home_assistant": {"enabled": True, "service": "mobile_app_x"},
        },
    }
    assert [n.name for n in build_notifiers(cfg)] == ["bark", "home_assistant"]


def test_notify_test_endpoint_uses_ha_when_enabled(app_ctx, monkeypatch):
    monkeypatch.setattr("src.notifiers.home_assistant.requests.post",
                        lambda *a, **k: _Resp())
    app_ctx.runtime.set("ha_notify_enabled", True)
    app_ctx.runtime.set("ha_notify_service", "mobile_app_x")
    app_ctx.runtime.set("ha_url", "http://ha.local:8123")
    app_ctx.runtime.set("ha_token", "tok")

    app = create_app(app_ctx)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["_csrf_token"] = "t"

    resp = client.post("/api/notify/test", headers=CSRF)
    assert resp.status_code == 200, resp.data
    assert "HA 通知" in resp.json["message"]


def test_notify_test_reports_missing_service(app_ctx):
    app_ctx.runtime.set("ha_notify_enabled", True)
    app_ctx.runtime.set("ha_notify_service", "")
    app = create_app(app_ctx)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["_csrf_token"] = "t"
    resp = client.post("/api/notify/test", headers=CSRF)
    assert resp.status_code == 400
    assert "服务名为空" in resp.json["message"]


def test_deadman_pings_after_successful_check(app_ctx, monkeypatch):
    calls = []
    monkeypatch.setattr("requests.get", lambda url, timeout=None: calls.append(url))
    app_ctx.runtime.set("deadman_url", "https://hc-ping.com/abc")
    app_ctx.build_provider = lambda: _FakeProvider()

    app_ctx.run_check(notify=False)
    assert calls == ["https://hc-ping.com/abc"]


def test_deadman_pings_fail_path_on_error(app_ctx, monkeypatch):
    calls = []
    monkeypatch.setattr("requests.get", lambda url, timeout=None: calls.append(url))
    app_ctx.runtime.set("deadman_url", "https://hc-ping.com/abc")

    def boom():
        raise RuntimeError("数据源挂了")

    app_ctx.build_provider = boom
    app_ctx.run_check(notify=False)
    assert calls == ["https://hc-ping.com/abc/fail"]


def test_deadman_silent_when_unset(app_ctx, monkeypatch):
    calls = []
    monkeypatch.setattr("requests.get", lambda url, timeout=None: calls.append(url))
    app_ctx.build_provider = lambda: _FakeProvider()
    app_ctx.run_check(notify=False)
    assert calls == []


def test_deadman_ping_failure_does_not_break_check(app_ctx, monkeypatch):
    def boom(url, timeout=None):
        raise ConnectionError("no route")

    monkeypatch.setattr("requests.get", boom)
    app_ctx.runtime.set("deadman_url", "https://hc-ping.com/abc")
    app_ctx.build_provider = lambda: _FakeProvider()
    result, events, _ = app_ctx.run_check(notify=False)
    assert result.ok is True


class _FakeScheduler:
    def __init__(self):
        self.calls = []

    def reschedule_job(self, job_id, trigger):
        self.calls.append((job_id, trigger))


def test_reschedule_check_updates_state(app_ctx):
    fake = _FakeScheduler()
    app_ctx.scheduler = fake

    text = app_ctx.reschedule_check({"interval_minutes": 30, "timezone": "UTC"})

    assert text == "每 30 分钟"
    assert fake.calls and fake.calls[0][0] == "check"
    assert app_ctx.expected_period_seconds == 1800
    assert app_ctx.schedule_text == "每 30 分钟"
    assert app_ctx.schedule_raw == "interval_minutes=30"


def test_notify_page_sets_and_clears_interval(app_ctx):
    app = create_app(app_ctx)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["_csrf_token"] = "t"

    resp = client.post("/notify", headers=CSRF, data={"check_interval_minutes": "30"})
    assert resp.status_code == 200
    assert "每 30 分钟" in resp.data.decode("utf-8")
    assert app_ctx.runtime.get("detection.interval_minutes") == 30

    resp2 = client.post("/notify", headers=CSRF, data={"check_interval_minutes": ""})
    assert resp2.status_code == 200
    # 留空 = 清除 Web 覆盖，回到 config.yaml
    assert app_ctx.storage.get_setting("check_interval_minutes") is None
