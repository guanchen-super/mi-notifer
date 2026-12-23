"""按房间分页：设备列表、概览耗材与电池、耗材阈值配置三处动态页签回归。"""
from __future__ import annotations

from datetime import datetime

import pytest
from werkzeug.security import generate_password_hash

from src.app_context import AppContext
from src.models import CheckResult, Consumable, Device, DeviceState
from src.providers.mijia_cloud import MijiaCloudProvider
from src.web.app import create_app

CSRF = {"X-CSRF-Token": "t"}


def _cfg(tmp_path):
    return {
        "provider": {
            "active": "mijia_cloud",
            "mijia_cloud": {"auth_file": str(tmp_path / "auth.json")},
            "home_assistant": {},
        },
        "detection": {
            "offline_threshold": 2, "cloud_failure_ratio": 0.95,
            "cloud_failure_min_devices": 99, "recovery_cooldown_minutes": 0,
            "cron": "*/5 * * * *", "timezone": "Asia/Shanghai",
        },
        "heartbeat": {"enabled": False, "interval_hours": 24},
        "report": {
            "db_path": str(tmp_path / "app.db"), "dir": str(tmp_path / "reports"),
            "retention_days": 0, "generate_markdown": False,
        },
        "notify": {
            "bark": {"enabled": False, "server": "https://api.day.app",
                     "key": "", "group": "mi-notifier"},
            "consumable": {"enabled": True, "threshold": 20},
            "push": {"enabled": True, "quiet_start": "", "quiet_end": "",
                     "threshold_report_time": "09:00"},
        },
        "log_level": "INFO",
    }


@pytest.fixture()
def ctx(tmp_path):
    c = AppContext(base_cfg=_cfg(tmp_path))
    devices = [
        Device(did="d1", name="客厅灯", room="客厅", state=DeviceState.ONLINE),
        Device(did="d2", name="客厅空调", room="客厅", state=DeviceState.ONLINE),
        Device(did="d3", name="卧室插座", room="卧室", state=DeviceState.OFFLINE),
        Device(did="d4", name="厨房净水器", room="厨房", state=DeviceState.ONLINE),
    ]
    with c._lock:
        c._devices_cache = devices
        c._devices_cache_at = datetime.now()
        # 故意不填 room，验证通过 did -> 房间映射回查
        c._consumables_cache = [
            Consumable(did="d1", device="客厅灯", name="电池", percent=15, state=1),
            Consumable(did="d3", device="卧室插座", name="电池", percent=10, state=1),
            Consumable(did="d4", device="厨房净水器", name="滤芯", percent=8, state=1),
        ]
        c._consumables_at = datetime.now()
    return c


@pytest.fixture()
def client(ctx):
    ctx.storage.save_user("admin", generate_password_hash("test1234"))
    app = create_app(ctx)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "admin"
        sess["_csrf_token"] = "t"
    return c


def test_devices_room_tabs_and_filter(client):
    html = client.get("/devices?tab=devices").data.decode("utf-8")
    assert 'id="room-tabs"' in html
    assert "客厅" in html and "卧室" in html and "厨房" in html
    assert "全部<span class=\"count\">4</span>" in html
    assert "客厅<span class=\"count\">2</span>" in html

    living = client.get("/devices?tab=devices&room=客厅").data.decode("utf-8")
    assert "客厅灯" in living and "客厅空调" in living
    assert "卧室插座" not in living and "厨房净水器" not in living
    assert 'class="room-tab active" data-keep-scroll href="/devices?tab=devices&amp;room=%E5%AE%A2%E5%8E%85"' in living

    # 非法房间回退到全部
    fallback = client.get("/devices?tab=devices&room=不存在的房间").data.decode("utf-8")
    assert "客厅灯" in fallback and "卧室插座" in fallback


def test_index_consumables_room_tabs_and_filter(client):
    html = client.get("/").data.decode("utf-8")
    assert 'id="consumable-room-tabs"' in html
    assert "客厅<span class=\"count\">1</span>" in html
    assert "厨房<span class=\"count\">1</span>" in html

    living = client.get("/?room=客厅").data.decode("utf-8")
    assert "客厅灯" in living and "电池" in living
    assert "卧室插座" not in living and "厨房净水器" not in living
    # 房间切换不影响其他卡片
    assert "在线率趋势" in living and "最近事件" in living

    bedroom = client.get("/?room=卧室&trend=168").data.decode("utf-8")
    assert "卧室插座" in bedroom and "客厅灯" not in bedroom
    assert "7 天" in bedroom and 'room=%E5%8D%A7%E5%AE%A4' in bedroom


def test_push_settings_room_tabs_and_save_in_room(client, ctx):
    html = client.get("/push-settings").data.decode("utf-8")
    assert 'id="consumable-room-tabs"' in html
    assert "全部<span class=\"count\">3</span>" in html
    assert "卧室<span class=\"count\">1</span>" in html

    kitchen = client.get("/push-settings?room=厨房").data.decode("utf-8")
    assert "厨房净水器" in kitchen and "滤芯" in kitchen
    assert "客厅灯" not in kitchen and "卧室插座" not in kitchen
    assert 'action="/push-settings?room=%E5%8E%A8%E6%88%BF"' in kitchen
    assert 'name="consumable_rows" id="consumable-rows" value="1"' in kitchen

    # 在当前房间分页下保存配置，房间归属被保留，且停留在同一房间页签
    resp = client.post("/push-settings?room=厨房", headers=CSRF, data={
        "csrf_token": "t", "push_enabled": "on", "consumable_rows": "1",
        "c_0_key": "d4|滤芯", "c_0_room": "厨房", "c_0_did": "d4",
        "c_0_device": "厨房净水器", "c_0_name": "滤芯",
        "c_0_enabled": "on", "c_0_threshold": "35", "c_0_in_report": "on",
    })
    assert resp.status_code == 200
    conf = ctx.storage.all_consumable_configs()["d4|滤芯"]
    assert conf["threshold"] == 35 and conf["room"] == "厨房"
    body = resp.data.decode("utf-8")
    assert "滤芯" in body and "卧室插座" not in body and 'value="35"' in body


def test_consumable_room_filled_from_provider_room_map():
    class _Api:
        def get_homes_list(self):
            return [{"id": "100", "roomlist": [
                {"name": "客厅", "dids": ["d1"]},
                {"name": "厨房", "dids": ["d4"]},
            ]}]

        def get_consumable_items(self):
            return [{"did": "d1", "name": "客厅灯", "details": {"description": "电池"},
                     "state": 1, "value": "15"}]

        def _get_home_owner(self, home_id):
            return 7

        def _request(self, uri, data):
            return {"items": [
                    {"state": 1, "count": 2, "consumes_data": [
                        {"did": "d1", "name": "客厅灯", "is_online": True,
                         "details": {"description": "电池", "state": 1, "value": "15"}},
                        {"did": "d4", "name": "厨房净水器", "is_online": True,
                         "details": {"description": "滤芯", "state": 1, "value": "8"}},
                    ]},
            ]}

    provider = MijiaCloudProvider({"auth_file": "unused.json"})
    provider._get_api = lambda: _Api()
    items = provider.fetch_consumables()
    assert {c.did: c.room for c in items} == {"d1": "客厅", "d4": "厨房"}


def test_roomless_items_grouped_as_other_and_scroll_preserved(client, ctx):
    # 追加无房间设备与无房间耗材
    with ctx._lock:
        ctx._devices_cache = list(ctx._devices_cache) + [
            Device(did="d9", name="无房间设备", room="", state=DeviceState.ONLINE)
        ]
        ctx._consumables_cache = list(ctx._consumables_cache) + [
            Consumable(did="d9", device="无房间设备", name="电池", percent=30, state=1)
        ]
    dev_html = client.get("/devices?tab=devices").data.decode("utf-8")
    assert "其他<span class=\"count\">1</span>" in dev_html
    assert 'data-keep-scroll href="/devices?tab=devices&amp;room=%E5%85%B6%E4%BB%96"' in dev_html
    other = client.get("/devices?tab=devices&room=其他").data.decode("utf-8")
    assert "无房间设备" in other and "客厅灯" not in other and "卧室插座" not in other

    cons_html = client.get("/").data.decode("utf-8")
    assert "其他<span class=\"count\">1</span>" in cons_html
    other_cons = client.get("/?room=其他").data.decode("utf-8")
    assert "无房间设备" in other_cons and "厨房净水器" not in other_cons

    push_html = client.get("/push-settings").data.decode("utf-8")
    assert "其他<span class=\"count\">1</span>" in push_html
    assert 'data-keep-scroll href="/push-settings?room=%E5%85%B6%E4%BB%96"' in push_html


def test_web_settings_write_back_to_config_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv("MI_NOTIFIER_NO_CONFIG_WRITEBACK", raising=False)
    cfg_file = tmp_path / "config.yaml"
    ctx = AppContext(config_path=str(cfg_file), base_cfg=_cfg(tmp_path))
    ctx.storage.save_user("admin", generate_password_hash("test1234"))
    app = create_app(ctx)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "admin"
        sess["_csrf_token"] = "t"

    resp = c.post("/push-settings", headers=CSRF, data={
        "csrf_token": "t", "push_enabled": "on",
        "quiet_start": "22:00", "quiet_end": "07:00",
        "threshold_report_time": "18:30",
        "consumable_rows": "1",
        "c_0_key": "d4|滤芯", "c_0_room": "厨房", "c_0_did": "d4",
        "c_0_device": "厨房净水器", "c_0_name": "滤芯",
        "c_0_enabled": "on", "c_0_threshold": "35", "c_0_in_report": "on",
    })
    assert resp.status_code == 200
    assert cfg_file.exists()
    import yaml
    written = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert written["notify"]["push"]["enabled"] is True
    assert written["notify"]["push"]["quiet_start"] == "22:00"
    assert written["notify"]["push"]["threshold_report_time"] == "18:30"
    assert written["notify"]["consumable"]["items"][0]["threshold"] == 35
    assert written["notify"]["consumable"]["items"][0]["room"] == "厨房"

    # /notify 的改动同样写回
    c.post("/notify", headers=CSRF, data={
        "csrf_token": "t", "offline_threshold": "7",
        "heartbeat_enabled": "on", "heartbeat_hours": "12",
    })
    written = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert written["detection"]["offline_threshold"] == 7
    assert written["heartbeat"]["interval_hours"] == 12.0
