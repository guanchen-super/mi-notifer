"""可靠性三件套的回归测试

1. 抖动冷却期：恢复后 N 分钟内再次离线不重复告警，冷却结束后仍离线照常告警
2. 推送失败重试：上一轮未送达的事件在下一轮检测时补发并标记
3. 米家 token：缺失/过期时给出可操作错误；临期自动续期，失败每天只提醒一次
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app_context import AppContext
from src.detector import Detector
from src.models import CheckResult, Device, DeviceState, Event
from src.storage import Storage

passed = 0


def check(label, cond):
    global passed
    assert cond, "FAILED: " + label
    passed += 1
    print("OK", label)


def mk(devices, error=None):
    return CheckResult(provider="mijia_cloud", checked_at=datetime.now(),
                       devices=devices, error=error)


def dev(did, state, name="客厅灯"):
    return Device(did=did, name=name, state=state)


class FakeNotifier:
    name = "fake"

    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def should_send(self, event):
        return True

    def send(self, event):
        self.sent.append(event)
        return self.ok


print("--- 抖动冷却期 ---")
tmp = tempfile.mkdtemp()
st = Storage(os.path.join(tmp, "cool.db"), retention_days=0)
cfg = {
    "detection": {"offline_threshold": 1, "cloud_failure_ratio": 0.9,
                  "cloud_failure_min_devices": 99, "notify_cloud_recovery": True,
                  "recovery_cooldown_minutes": 30},
    "heartbeat": {"enabled": False, "interval_hours": 24},
}
det = Detector(cfg, st)
off = [dev("c1", DeviceState.OFFLINE)]
on = [dev("c1", DeviceState.ONLINE)]

e1 = det.evaluate(mk(off))
check("首次离线正常告警", any(x.kind == "device_offline" for x in e1))
e2 = det.evaluate(mk(on))
check("恢复时推送恢复通知", any(x.kind == "device_recovered" for x in e2))
e3 = det.evaluate(mk(off))
check("冷却期内再次离线不告警", not any(x.kind == "device_offline" for x in e3))

# 把恢复时间改成 2 小时前：冷却结束，且一直离线应重新告警
old = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds")
with st._connect() as conn:
    conn.execute("UPDATE device_state SET recovered_at=? WHERE did='did:c1'", (old,))
e4 = det.evaluate(mk(off))
check("冷却结束后仍离线会再次告警", any(x.kind == "device_offline" for x in e4))

print("--- 冷却期关闭 ---")
st2 = Storage(os.path.join(tmp, "nocool.db"), retention_days=0)
cfg_off = json.loads(json.dumps(cfg))
cfg_off["detection"]["recovery_cooldown_minutes"] = 0
det2 = Detector(cfg_off, st2)
det2.evaluate(mk(off))
det2.evaluate(mk(on))
e5 = det2.evaluate(mk(off))
check("冷却关闭时恢复后再次离线会告警", any(x.kind == "device_offline" for x in e5))

print("--- 推送失败重试 ---")
os.environ["DB_PATH"] = os.path.join(tmp, "retry.db")
os.environ["REPORT_DIR"] = os.path.join(tmp, "reports")
retry_auth = os.path.join(tmp, "auth", "retry.json")
os.makedirs(os.path.dirname(retry_auth), exist_ok=True)
with open(retry_auth, "w", encoding="utf-8") as f:
    json.dump({"expireTime": (datetime.now() + timedelta(days=30)).timestamp() * 1000,
               "serviceToken": "s", "passToken": "p"}, f)
os.environ["MIJIA_AUTH_FILE"] = retry_auth
ctx = AppContext()
# 先造一条"上一轮没送达"的事件
lost = Event(kind="device_offline", title="设备离线：卧室插座", message="连续 2 次离线")
lost_id = ctx.storage.record_event(lost, notified=False)
check("未送达事件已入库", len(ctx.storage.pending_notifications()) == 1)

fake = FakeNotifier(ok=True)
ctx.build_provider = lambda: mock.Mock(fetch=lambda: mk([]))
with mock.patch("src.app_context.build_notifiers", return_value=[fake]):
    ctx.run_check(notify=True)
check("补发调用了推送", any(e.title == "设备离线：卧室插座" for e in fake.sent))
with ctx.storage._connect() as conn:
    row = conn.execute("SELECT notified FROM events WHERE id=?", (lost_id,)).fetchone()
check("补发成功后标记已送达", int(row["notified"]) == 1)
check("待重发队列已清空", len(ctx.storage.pending_notifications()) == 0)

# 推送仍失败时不标记，留待下一轮
fake_fail = FakeNotifier(ok=False)
lost2 = ctx.storage.record_event(Event(kind="device_offline", title="离线X", message="m"),
                                 notified=False)
with mock.patch("src.app_context.build_notifiers", return_value=[fake_fail]):
    ctx.run_check(notify=True)
with ctx.storage._connect() as conn:
    row2 = conn.execute("SELECT notified FROM events WHERE id=?", (lost2,)).fetchone()
check("推送失败保持未送达", int(row2["notified"]) == 0)

print("--- token 缺失与过期 ---")
os.environ["DB_PATH"] = os.path.join(tmp, "auth1.db")
os.environ["MIJIA_AUTH_FILE"] = os.path.join(tmp, "auth", "missing.json")
ctx_auth = AppContext()
ctx_auth.build_provider = lambda: (_ for _ in ()).throw(AssertionError("不应请求云端"))
res, events, _ = ctx_auth.run_check(notify=False, dry_run=True)
check("认证缺失时不请求云端", res.ok is False)
check("错误提示引导扫码", "扫码" in (res.error or ""))
check("产生 provider_error 事件", any(e.kind == "provider_error" for e in events))

os.environ["DB_PATH"] = os.path.join(tmp, "auth2.db")
expired_file = os.path.join(tmp, "auth", "expired.json")
os.makedirs(os.path.dirname(expired_file), exist_ok=True)
with open(expired_file, "w", encoding="utf-8") as f:
    json.dump({"expireTime": (datetime.now() - timedelta(hours=1)).timestamp() * 1000,
               "serviceToken": "s", "passToken": "p"}, f)
os.environ["MIJIA_AUTH_FILE"] = expired_file
ctx_exp = AppContext()
ctx_exp.build_provider = lambda: (_ for _ in ()).throw(AssertionError("不应请求云端"))
res2, _, _ = ctx_exp.run_check(notify=False, dry_run=True)
check("认证过期提示重新扫码", "已过期" in (res2.error or ""))

print("--- token 临期自动续期 ---")
os.environ["DB_PATH"] = os.path.join(tmp, "refresh.db")
soon_file = os.path.join(tmp, "auth", "soon.json")
with open(soon_file, "w", encoding="utf-8") as f:
    json.dump({"expireTime": (datetime.now() + timedelta(days=3)).timestamp() * 1000,
               "serviceToken": "s", "passToken": "p"}, f)
os.environ["MIJIA_AUTH_FILE"] = soon_file
ctx_r = AppContext()
check("临期 token 被识别", (ctx_r.login_service.token_info().get("days_left") or 99) < 7)

fake_r = FakeNotifier(ok=True)
with mock.patch.object(ctx_r.login_service, "refresh_token",
                       return_value={"refreshed": False, "message": "未通过校验"}), \
     mock.patch("src.app_context.build_notifiers", return_value=[fake_r]):
    ctx_r.auto_refresh_token()
check("续期失败会推送提醒", any(e.kind == "auth_expiring" for e in fake_r.sent))
check("提醒已落库", any(r["kind"] == "auth_expiring"
                        for r in ctx_r.storage.recent_events(10)))
check("已记录当天提醒标记", ctx_r.storage.get_meta("auth_reminded") == datetime.now().strftime("%Y-%m-%d"))

fake_r2 = FakeNotifier(ok=True)
with mock.patch.object(ctx_r.login_service, "refresh_token",
                       return_value={"refreshed": False, "message": "again"}), \
     mock.patch("src.app_context.build_notifiers", return_value=[fake_r2]):
    ctx_r.auto_refresh_token()
check("同一天不重复提醒", len(fake_r2.sent) == 0)

fake_r3 = FakeNotifier(ok=True)
with mock.patch.object(ctx_r.login_service, "refresh_token",
                       return_value={"refreshed": True, "days_left": 30}), \
     mock.patch("src.app_context.build_notifiers", return_value=[fake_r3]):
    ctx_r.storage.set_meta("auth_reminded", "")
    ctx_r.auto_refresh_token()
check("续期成功时不推送提醒", len(fake_r3.sent) == 0)

print("ALL_RELIABILITY_PASSED (%d 项)" % passed)
