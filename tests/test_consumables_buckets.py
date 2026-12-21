"""耗材拉取：米家按状态分组返回，不能只取 items[0] 那一组。

回归用户的真实场景：米家 App 显示「耗材未知 (2) + 耗材充足 (18)」共 20 项，
服务原来只拿到第一组的 2 项。这里从 compat 层到 provider 层跑完整链路。
"""
from __future__ import annotations

from src import mijia_compat
from src.providers.mijia_cloud import MijiaCloudProvider


class _BucketApi:
    def __init__(self):
        self.calls = []

    def get_homes_list(self):
        return [{"id": "100", "name": "A&M's home"}]

    def get_consumable_items(self):
        # 库的公开方法只返回第一组——模拟旧行为（2 项）
        return [{"did": "ac", "name": "小米空调", "details": {"description": "米家健康滤网"},
                 "state": 2, "value": "状态未知"}]

    def _get_home_owner(self, home_id):
        return 7

    def _request(self, uri, data):
        self.calls.append((uri, data))
        unknown = [
            {"did": "ac", "name": "小米空调 巨省电 Pro",
             "details": {"description": "米家健康滤网", "state": 2, "value": "状态未知"},
             "is_online": False},
            {"did": "oven", "name": "米家智能蒸烤箱",
             "details": {"description": "净水盒", "state": 2, "value": "状态未知"},
             "is_online": True},
        ]
        sufficient = []
        # 16 组电池 + 滤芯 + 扫地机多耗材，全部落在第二组
        for i in range(16):
            sufficient.append({
                "did": f"bat{i}", "name": f"设备{i}",
                "details": {"description": "电池", "state": 1, "value": str(60 + i),
                            "type_name": "battery"},
                "is_online": True,
            })
        sufficient.append({
            "did": "purifier", "name": "空气净化器",
            "details": {"description": "滤芯", "state": 1, "value": "21",
                        "left_time": "744"},
            "is_online": True,
        })
        sufficient.append({
            "did": "robot", "name": "小石头",
            "details": [
                {"description": "主刷", "state": 1, "value": "63", "left_time": "432"},
                {"description": "边刷", "state": 1, "value": "44", "left_time": "300"},
                {"description": "滤网", "state": 1, "value": "25", "left_time": "168"},
            ],
            "is_online": False,
        })
        return {"items": [
            {"state": 2, "count": len(unknown), "consumes_data": unknown},
            {"state": 1, "count": len(sufficient), "consumes_data": sufficient},
        ]}


def test_compat_returns_all_groups():
    items = mijia_compat.list_consumables(_BucketApi())
    assert len(items) == 20, "两组共 20 项都要返回"
    assert {i["did"] for i in items} >= {"ac", "oven", "purifier", "robot"}


def test_provider_maps_batteries_and_filters(tmp_path):
    provider = MijiaCloudProvider({"auth_file": str(tmp_path / "a.json")})
    provider._get_api = lambda: _BucketApi()
    out = provider.fetch_consumables()

    assert len(out) == 22, "扫地机 3 项耗材要分别展开，共 22 项"
    batteries = [c for c in out if c.is_battery]
    assert len(batteries) == 16
    assert all(c.percent is not None for c in batteries)
    by_name = {c.name: c for c in out}
    assert by_name["滤芯"].percent == 21
    assert by_name["滤芯"].left_days == 31
    assert by_name["米家健康滤网"].percent is None


def test_no_false_low_alarm_from_sufficient_group(tmp_path):
    provider = MijiaCloudProvider({"auth_file": str(tmp_path / "a.json")})
    provider._get_api = lambda: _BucketApi()
    low = [c for c in provider.fetch_consumables() if c.low or c.depleted]
    # 充足组里没有 state=3/4，低电量由 app_context 按百分比阈值另行判断
    assert low == []
