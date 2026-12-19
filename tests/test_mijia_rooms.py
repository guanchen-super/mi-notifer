"""房间归属：设备列表不带 room_name，要单独查 gethome_merged。"""
from __future__ import annotations

from datetime import datetime

from src import mijia_compat
from src.models import CheckResult
from src.providers.mijia_cloud import MijiaCloudProvider


class _FakeApi:
    def get_homes_list(self):
        return [
            {"name": "我的家", "roomlist": [
                {"name": "客厅", "dids": ["a", "b"]},
                {"name": "", "dids": ["c"]},      # 空房间名忽略
                {"name": "厨房"},                  # 没有 dids
            ]},
        ]


def test_room_map_reads_roomlist_dids():
    assert mijia_compat.room_map(_FakeApi()) == {"a": "客厅", "b": "客厅"}


def test_fill_prefers_raw_room_then_map(tmp_path):
    provider = MijiaCloudProvider({"auth_file": str(tmp_path / "a.json")})
    result = CheckResult(provider="mijia_cloud", checked_at=datetime.now())

    provider._fill(result, [
        {"did": "1", "name": "灯"},
        {"did": "2", "name": "灯2", "room_name": "书房"},
    ], {"1": "客厅", "2": "厨房"})

    assert result.devices[0].room == "客厅"
    assert result.devices[1].room == "书房"  # 接口直接给的优先


def test_room_map_is_cached(tmp_path, monkeypatch):
    calls = []

    def fake_room_map(api):
        calls.append(1)
        return {"d1": "客厅"}

    monkeypatch.setattr("src.providers.mijia_cloud.mijia_compat.room_map", fake_room_map)
    provider = MijiaCloudProvider({"auth_file": str(tmp_path / "a.json")})
    provider._get_api = lambda: object()

    assert provider._room_map() == {"d1": "客厅"}
    assert provider._room_map() == {"d1": "客厅"}
    assert len(calls) == 1  # 6 小时内不再请求


def test_room_map_failure_falls_back(tmp_path, monkeypatch):
    def boom(api):
        raise RuntimeError("接口不可用")

    monkeypatch.setattr("src.providers.mijia_cloud.mijia_compat.room_map", boom)
    provider = MijiaCloudProvider({"auth_file": str(tmp_path / "a.json")})
    provider._get_api = lambda: object()

    assert provider._room_map() == {}
