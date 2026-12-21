import os
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.storage import Storage
from src.detector import Detector
from src.models import CheckResult, Device, DeviceState
from src.providers.mijia_cloud import pick_online
from src.providers.home_assistant import HomeAssistantProvider

tmp = tempfile.mkdtemp()
db = os.path.join(tmp, "t.db")
cfg = {
    "detection": {
        "offline_threshold": 2,
        "cloud_failure_ratio": 0.8,
        "cloud_failure_min_devices": 3,
        "notify_cloud_recovery": True,
    },
    "heartbeat": {"enabled": True, "interval_hours": 24},
}
st = Storage(db, retention_days=1)
det = Detector(cfg, st)


def mk(devices, error=None, at=None):
    return CheckResult(
        provider="mijia_cloud",
        checked_at=at or datetime.now(),
        devices=devices,
        error=error,
    )


def dev(did, state):
    return Device(did=did, name="设备" + did, model="m", state=state)


def check(label, cond):
    assert cond, "FAILED: " + label
    print("OK", label)


print("--- 字段解析 ---")
check("isOnline True", pick_online({"isOnline": True}) == DeviceState.ONLINE)
check("isOnline False", pick_online({"isOnline": False}) == DeviceState.OFFLINE)
check("字段缺失为 unknown", pick_online({}) == DeviceState.UNKNOWN)

print("--- 连续阈值 ---")
e1 = det.evaluate(mk([dev("a", DeviceState.OFFLINE), dev("b", DeviceState.ONLINE)]))
check("第1次不告警", not any(x.kind == "device_offline" for x in e1))
e2 = det.evaluate(mk([dev("a", DeviceState.OFFLINE), dev("b", DeviceState.ONLINE)]))
check("第2次告警", any(x.kind == "device_offline" for x in e2))

print("--- 恢复通知 ---")
e3 = det.evaluate(mk([dev("a", DeviceState.ONLINE), dev("b", DeviceState.ONLINE)]))
check("恢复通知", any(x.kind == "device_recovered" for x in e3))

print("--- 云端故障抑制 ---")
many = [dev(str(i), DeviceState.OFFLINE) for i in range(10)]
e4 = det.evaluate(mk(many))
check("判定云端异常", any(x.kind == "cloud_degraded" for x in e4))
check("抑制逐台告警", not any(x.kind == "device_offline" for x in e4))

print("--- 云端恢复 ---")
e5 = det.evaluate(mk([dev(str(i), DeviceState.ONLINE) for i in range(10)]))
check("推送云端恢复", any(x.kind == "cloud_recovered" for x in e5))

print("--- 上游异常 ---")
e6 = det.evaluate(mk([], error="cloud unreachable"))
check("推送上游异常", any(x.kind == "provider_error" for x in e6))

print("--- 心跳 ---")
st2 = Storage(os.path.join(tmp, "t2.db"), retention_days=1)
det2 = Detector(cfg, st2)
h = det2.maybe_heartbeat(now=datetime.now())
check("心跳触发", any(x.kind == "heartbeat" for x in h))
check("心跳不重复", det2.maybe_heartbeat(now=datetime.now()) == [])

print("--- HA 聚合 ---")
p = HomeAssistantProvider(
    {
        "url": "http://x",
        "token": "t",
        "include_domains": [],
        "include_entity_regex": "",
    }
)
r = CheckResult(provider="home_assistant", checked_at=datetime.now())
p._fill(
    r,
    [
        {
            "entity_id": "switch.a",
            "state": "unavailable",
            "attributes": {"device_id": "d1", "friendly_name": "灯 开关"},
        },
        {
            "entity_id": "sensor.a",
            "state": "unavailable",
            "attributes": {"device_id": "d1", "friendly_name": "灯 功率"},
        },
    ],
)
# /api/states 不返回 device_id，provider 只做"一个实体 -> 一台设备"，
# 多实体的折叠由 detector 按设备档案完成（见 tests/test_new_features.py）
check(
    "每个实体产出一台设备",
    len(r.devices) == 2 and all(d.state == DeviceState.OFFLINE for d in r.devices),
)

print("ALL_SELFTEST_PASSED")
