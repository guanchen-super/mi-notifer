"""设备配置页：弹窗、页签、批量配置的行为回归。

批量接口的核心约束：只改提交的字段、设备与档案去重、未关联的如实跳过。
"""
from __future__ import annotations

import os

import pytest

from src.app_context import AppContext
from src.web.app import create_app

CSRF = {"X-CSRF-Token": "t"}


@pytest.fixture()
def web(tmp_path):
    cfg = {
        "provider": {
            "active": "mijia_cloud",
            "mijia_cloud": {"auth_file": str(tmp_path / "auth.json")},
            "home_assistant": {"url": "", "token": ""},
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
            "consumable": {"enabled": False, "threshold": 20},
        },
        "log_level": "INFO",
    }
    ctx = AppContext(base_cfg=cfg)
    app = create_app(ctx)
    app.config["TESTING"] = True
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["_csrf_token"] = "t"
    return client, ctx


def save(ctx, key: str, **kw) -> None:
    ctx.storage.save_profile(
        key,
        kw.get("display_name", key),
        kw.get("group", ""),
        kw.get("ignored", False),
        kw.get("offline_threshold"),
        kw.get("muted", False),
        kw.get("raw_name", key),
        kw.get("muted_until"),
    )


def profiles(ctx) -> dict:
    return {p.canonical_key: p for p in ctx.storage.all_profiles()}


def test_batch_only_touches_submitted_fields(web):
    client, ctx = web
    save(ctx, "客厅灯", group="客厅", offline_threshold=3, muted=True)
    save(ctx, "卧室灯")

    resp = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅灯", "卧室灯"],
        "group": "一层",
        "offline_threshold": "5",
        "ignored": "keep",
        "muted": "keep",
        "mute_minutes": "",
    })
    assert resp.status_code == 200, resp.data
    assert resp.json["updated"] == 2

    got = profiles(ctx)
    assert got["客厅灯"].group == "一层"
    assert got["客厅灯"].offline_threshold == 5
    assert got["客厅灯"].muted is True          # 没提交 muted → 保持原值
    assert got["卧室灯"].group == "一层"
    assert got["卧室灯"].ignored is False


def test_batch_can_clear_group_and_threshold(web):
    client, ctx = web
    save(ctx, "客厅灯", group="客厅", offline_threshold=3)

    resp = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅灯"],
        "group_clear": "on",
        "threshold_clear": "on",
        "ignored": "keep",
        "muted": "keep",
        "mute_minutes": "",
    })
    assert resp.status_code == 200, resp.data
    p = profiles(ctx)["客厅灯"]
    assert p.group == ""
    assert p.offline_threshold is None


def test_batch_ignored_and_muted_tristate(web):
    client, ctx = web
    save(ctx, "灯", ignored=True, muted=False)

    client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["灯"], "ignored": "off", "muted": "on", "mute_minutes": "",
    })
    p = profiles(ctx)["灯"]
    assert p.ignored is False and p.muted is True


def test_batch_skips_unknown_and_dedupes(web):
    client, ctx = web
    save(ctx, "客厅灯")

    resp = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅 灯(蓝牙)", "客厅灯", "不存在的设备"],
        "group": "X",
        "ignored": "keep", "muted": "keep", "mute_minutes": "",
    })
    assert resp.status_code == 200, resp.data
    # 前两个规范化后是同一个档案
    assert resp.json["updated"] == 1
    assert resp.json["skipped"] == 1
    assert "跳过" in resp.json["message"]


def test_batch_rejects_bad_input(web):
    client, ctx = web
    save(ctx, "客厅灯")

    empty = client.post("/api/profile/batch", headers=CSRF, data={"group": "X"})
    assert empty.status_code == 400 and "勾选" in empty.json["message"]

    nothing = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅灯"], "ignored": "keep", "muted": "keep", "mute_minutes": "",
    })
    assert nothing.status_code == 400 and "没有选择" in nothing.json["message"]

    bad_th = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅灯"], "offline_threshold": "abc",
    })
    assert bad_th.status_code == 400

    zero_th = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["客厅灯"], "offline_threshold": "0",
    })
    assert zero_th.status_code == 400

    all_unknown = client.post("/api/profile/batch", headers=CSRF, data={
        "key": ["没有这个档案"], "group": "X",
    })
    assert all_unknown.status_code == 400 and "还没有档案" in all_unknown.json["message"]


def test_batch_requires_login(web):
    _, ctx = web
    save(ctx, "客厅灯")
    anon = create_app(ctx).test_client()
    # 带上 CSRF Token 才能走到登录校验：CSRF 是 before_request，先于 login_required
    with anon.session_transaction() as sess:
        sess["_csrf_token"] = "t"
    resp = anon.post("/api/profile/batch", headers=CSRF, data={"key": ["客厅灯"], "group": "X"})
    assert resp.status_code == 401
    assert resp.json["need_login"] is True


def test_devices_page_tabs_and_dialogs(web):
    client, ctx = web
    save(ctx, "客厅灯")
    ctx.storage.save_name_alias("mijia_cloud", "did-1", "客厅灯", "客厅灯")

    devices_html = client.get("/devices?tab=devices").data.decode("utf-8")
    assert 'id="devices-pane"' in devices_html
    assert 'id="profiles-pane"' not in devices_html
    assert 'id="dlg-profile"' in devices_html
    assert 'id="dlg-batch"' in devices_html
    assert "批量配置" in devices_html
    assert ".innerHTML" not in devices_html

    profiles_html = client.get("/devices?tab=profiles").data.decode("utf-8")
    assert 'id="profiles-pane"' in profiles_html
    assert 'id="devices-pane"' not in profiles_html
    assert "关联设备" in profiles_html
    assert 'id="dlg-profile"' in profiles_html

    fallback = client.get("/devices?tab=bogus").data.decode("utf-8")
    assert 'id="devices-pane"' in fallback


def test_single_profile_save_still_works(web):
    """弹窗改造不能破坏原有保存接口（含临时静音）。"""
    client, ctx = web
    resp = client.post("/api/profile/save", headers=CSRF, data={
        "key": "阳台 灯(蓝牙)", "display_name": "阳台灯", "mute_minutes": "60",
    })
    assert resp.status_code == 200, resp.data
    p = profiles(ctx)["阳台灯"]
    assert p.muted_until is not None
    assert p.display_name == "阳台灯"
