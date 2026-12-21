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


class _FakeConsumableApi:
    """底层请求返回两个状态分组：第一组 1 项未知，第二组 2 项充足。"""

    def __init__(self):
        self.calls = []

    def get_homes_list(self):
        return [{"id": "100", "name": "家"}]

    def get_consumable_items(self):
        # 库的公开方法只返回第一组，用来对照"漏项"的旧行为
        return [{"did": "d1", "name": "空调", "details": {"description": "健康滤网"},
                 "state": 2, "value": "状态未知"}]

    def _get_home_owner(self, home_id):
        return 42

    def _request(self, uri, data):
        self.calls.append((uri, data))
        return {"items": [
            {"state": 2, "count": 1, "consumes_data": [{
                "did": "d1", "name": "空调",
                "details": {"description": "健康滤网", "state": 2, "value": "状态未知"},
                "is_online": False,
            }]},
            {"state": 1, "count": 2, "consumes_data": [
                {"did": "d2", "name": "门窗传感器",
                 "details": [{"description": "电池", "state": 1, "value": "100",
                              "type_name": "battery"},
                             {"description": "备用电池", "state": 1, "value": "90",
                              "type_name": "battery"}]},
                {"did": "d3", "name": "空气净化器",
                 "details": [{"description": "滤芯", "state": 1, "value": "21",
                              "left_time": "744"}]},
            ]},
        ]}


def test_list_consumables_reads_all_state_groups():
    api = _FakeConsumableApi()
    items = mijia_compat.list_consumables(api)

    assert len(items) == 3, "应跨所有状态分组拉取，而不是只取第一组"
    assert {i["did"] for i in items} == {"d1", "d2", "d3"}
    assert all(i["home_id"] == "100" for i in items)
    # 请求参数沿用库的约定：home_id / owner_id / filter_ignore
    uri, data = api.calls[0]
    assert uri == "/v2/home/standard_consumable_items"
    assert data == {"home_id": 100, "owner_id": 42, "filter_ignore": True}


def test_list_consumables_folds_single_detail():
    api = _FakeConsumableApi()
    items = {i["did"]: i for i in mijia_compat.list_consumables(api)}
    assert isinstance(items["d1"]["details"], dict), "单耗材的 details 应折成 dict"
    assert isinstance(items["d2"]["details"], list), "多耗材的 details 保持 list"


def test_list_consumables_falls_back_without_private_methods():
    class _PublicOnly:
        def get_consumable_items(self):
            return [{"did": "only"}]

    assert mijia_compat.list_consumables(_PublicOnly()) == [{"did": "only"}]


def test_list_consumables_skips_bad_home():
    class _OneBad(_FakeConsumableApi):
        def _get_home_owner(self, home_id):
            raise RuntimeError("token 失效")

    assert mijia_compat.list_consumables(_OneBad()) == []
