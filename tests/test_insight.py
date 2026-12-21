"""可观测性与新能力的回归测试

1. 网关离线抑制：网关掉线时子设备合并成一条，不逐台刷屏；网关恢复后子设备仍离线照常告警
2. 事件历史：按类型/关键字/时间筛选与分页
3. 在线率趋势：检测历史分桶与 SVG 折线坐标
4. 耗材/电池预警：字段解析、阈值过滤、同日去重、离线设备不参与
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
from src.models import CheckResult, Consumable, Device, DeviceState, Event
from src.providers.mijia_cloud import _to_days, _to_percent
from src.storage import Storage
from src.web.app import _sparkline

passed = 0


def check(label, cond):
    global passed
    assert cond, "FAILED: " + label
    passed += 1
    print("OK", label)


def mk(devices, provider="mijia_cloud"):
    return CheckResult(provider=provider, checked_at=datetime.now(), devices=devices)


def dev(did, state, name=None, parent=""):
    return Device(did=did, name=name or did, state=state, parent_did=parent)


tmp = tempfile.mkdtemp()
base_cfg = {
    "detection": {"offline_threshold": 1, "cloud_failure_ratio": 0.9,
                  "cloud_failure_min_devices": 99, "notify_cloud_recovery": True,
                  "recovery_cooldown_minutes": 0},
    "heartbeat": {"enabled": False, "interval_hours": 24},
}

print("--- 网关离线抑制子设备 ---")
st = Storage(os.path.join(tmp, "gw.db"), retention_days=0)
det = Detector(json.loads(json.dumps(base_cfg)), st)
OFF, ON = DeviceState.OFFLINE, DeviceState.ONLINE
gw_off = dev("gw1", OFF, "米家网关")
sub_a = dev("sub1", OFF, "温湿度计", parent="gw1")
sub_b = dev("sub2", OFF, "门窗传感器", parent="gw1")

result = mk([gw_off, sub_a, sub_b])
e1 = det.evaluate(result)
offline_events = [e for e in e1 if e.kind == "device_offline"]
check("网关+2 台子设备只推 1 条", len(offline_events) == 1)
check("推送的是网关本身", offline_events and "米家网关" in offline_events[0].title)
check("正文注明受影响的子设备数量", "2 台子设备" in offline_events[0].message)
check("报告层拿到抑制清单", len(result.raw.get("suppressed_children") or {}) == 2)

# 网关与子设备一起恢复：子设备从未单独告过警，不该补发恢复通知
e2 = det.evaluate(mk([dev("gw1", ON, "米家网关"),
                      dev("sub1", ON, "温湿度计", parent="gw1"),
                      dev("sub2", ON, "门窗传感器", parent="gw1")]))
check("网关恢复会推一条恢复通知",
      any(e.kind == "device_recovered" and "米家网关" in e.title for e in e2))
check("子设备未告警过就不推恢复",
      not any("温湿度计" in e.title for e in e2 if e.kind == "device_recovered"))

# 网关恢复但子设备仍离线：抑制解除，正常累计并告警
e3 = det.evaluate(mk([dev("gw1", ON, "米家网关"),
                      dev("sub1", OFF, "温湿度计", parent="gw1")]))
check("网关恢复后子设备仍离线会正常告警",
      any(e.kind == "device_offline" and "温湿度计" in e.title for e in e3))

# 父设备不在本次结果里（被忽略/已删除）时不推断，避免漏报
st2 = Storage(os.path.join(tmp, "gw2.db"), retention_days=0)
det2 = Detector(json.loads(json.dumps(base_cfg)), st2)
e4 = det2.evaluate(mk([dev("sub9", OFF, "孤立子设备", parent="ghost")]))
check("父设备缺失时不抑制", any(e.kind == "device_offline" for e in e4))

# 关掉开关后回到逐台告警（数据源父子字段语义异常时的逃生口）
cfg_off = json.loads(json.dumps(base_cfg))
cfg_off["detection"]["suppress_gateway_children"] = False
det3 = Detector(cfg_off, Storage(os.path.join(tmp, "gw3.db"), retention_days=0))
e5 = det3.evaluate(mk([dev("gw1", OFF, "米家网关"),
                       dev("sub1", OFF, "温湿度计", parent="gw1"),
                       dev("sub2", OFF, "门窗传感器", parent="gw1")]))
check("关闭开关后逐台告警", len([e for e in e5 if e.kind == "device_offline"]) == 3)

print("--- 事件历史查询 ---")
st3 = Storage(os.path.join(tmp, "hist.db"), retention_days=0)
for i in range(60):
    st3.record_event(Event(kind="device_offline" if i % 2 else "heartbeat",
                           title=f"事件 {i}", message="连续 2 次离线"), notified=bool(i % 3))
old_ev = Event(kind="provider_error", title="很久以前", message="x",
               ts=datetime.now() - timedelta(days=40))
st3.record_event(old_ev, notified=False)

rows, total = st3.query_events(days=7, page=1, page_size=50)
check("首页返回一页 50 条", len(rows) == 50)
check("总数只算时间范围内的", total == 60)
rows2, _ = st3.query_events(days=7, page=2, page_size=50)
check("第二页拿到剩余 10 条", len(rows2) == 10)
check("分页不重复", {r["id"] for r in rows}.isdisjoint({r["id"] for r in rows2}))
rows3, total3 = st3.query_events(kind="heartbeat", days=7)
check("按类型筛选", total3 == 30 and all(r["kind"] == "heartbeat" for r in rows3))
rows4, total4 = st3.query_events(keyword="连续", days=7)
check("按关键字筛选", total4 == 60)
rows5, total5 = st3.query_events(days=90)
check("放宽时间范围能看到旧事件", total5 == 61)
kinds = {k["kind"]: k["c"] for k in st3.event_kinds(days=7)}
check("类型统计正确", kinds.get("device_offline") == 30 and kinds.get("provider_error") is None)
check("越界页码不报错", len(st3.query_events(days=7, page=99)[0]) == 0)

print("--- 在线率趋势 ---")
st4 = Storage(os.path.join(tmp, "trend.db"), retention_days=0)
now = datetime.now()
for i in range(30):
    r = CheckResult(provider="mijia_cloud", checked_at=now - timedelta(minutes=5 * i),
                    devices=[dev(f"d{j}", ON if j < 8 else OFF) for j in range(10)])
    st4.record_check(r, degraded=False)
series = st4.check_series("mijia_cloud", hours=24, points=48)
check("趋势有数据点", 2 <= len(series) <= 48)
check("在线率在 0~1 之间", all(0 <= p["ratio"] <= 1 for p in series))
check("按时间升序", [p["at"] for p in series] == sorted(p["at"] for p in series))
check("无记录的区间返回空", st4.check_series("home_assistant", hours=24) == [])

spark = _sparkline(series)
check("折线点数与采样点一致", len(spark["points"].split()) == len(series))
ys = [float(p.split(",")[1]) for p in spark["points"].split()]
check("y 坐标落在画布内", all(0 <= y <= 30 for y in ys))
check("点太少时不画线", _sparkline([])["ok"] is False and _sparkline(series[:1])["ok"] is False)
flat = _sparkline([{"ratio": 1.0}, {"ratio": 1.0}])
check("全在线时也能出线", flat["ok"] and flat["points"])

print("--- 耗材字段解析 ---")
check("百分比字符串", _to_percent("45") == 45)
check("带百分号", _to_percent("45%") == 45)
check("超范围截断", _to_percent("130") == 100)
check("状态未知返回 None", _to_percent("状态未知") is None and _to_percent(None) is None)
check("小时转天", abs(_to_days("240") - 10.0) < 1e-6)
check("非法小时返回 None", _to_days("") is None and _to_days("abc") is None)
check("负数小时返回 None", _to_days("-5") is None)

c = Consumable(did="d1", device="客厅净水器", name="滤芯", percent=12, left_days=8.4, state=1)
check("描述含设备与耗材名", "客厅净水器 · 滤芯" in c.describe())
check("描述含剩余与天数", "剩余 12%" in c.describe() and "约 8 天" in c.describe())
c2 = Consumable(did="d2", device="门锁", name="电池", state=4, is_battery=True)
check("耗尽优先于百分比", "已耗尽" in c2.describe())

print("--- 耗材预警 ---")
os.environ["DB_PATH"] = os.path.join(tmp, "cons.db")
os.environ["REPORT_DIR"] = os.path.join(tmp, "reports")
auth = os.path.join(tmp, "auth", "cons.json")
os.makedirs(os.path.dirname(auth), exist_ok=True)
with open(auth, "w", encoding="utf-8") as f:
    json.dump({"expireTime": (datetime.now() + timedelta(days=30)).timestamp() * 1000,
               "serviceToken": "s", "passToken": "p"}, f)
os.environ["MIJIA_AUTH_FILE"] = auth
ctx = AppContext()

items = [
    Consumable(did="a", device="净水器", name="PP 滤芯", percent=8, left_days=6, state=1),
    Consumable(did="b", device="门锁", name="电池", percent=3, state=3, is_battery=True),
    Consumable(did="c", device="扫地机", name="边刷", percent=70, state=1),
    Consumable(did="d", device="加湿器", name="滤网", percent=5, state=1, online=False),
]
fake_provider = mock.Mock(fetch_consumables=lambda: items)
ctx.build_provider = lambda: fake_provider

fake = mock.Mock(sent=[])


def _send(event):
    fake.sent.append(event)
    return True


fake.should_send = lambda event: True
fake.send = _send
with mock.patch("src.app_context.build_notifiers", return_value=[fake]):
    low = ctx.check_consumables()
names = {c.name for c in low}
check("低于阈值被选中", "PP 滤芯" in names)
check("米家标记不足也会选中", "电池" in names)
check("余量充足的不提醒", "边刷" not in names)
check("离线设备的百分比不参与", "滤网" not in names)
check("只推一条聚合通知", len(fake.sent) == 1)
check("通知正文包含各项耗材",
      "PP 滤芯" in fake.sent[0].message and "电池" in fake.sent[0].message)
check("事件已落库", any(r["kind"] == "consumable_low" for r in ctx.storage.recent_events(20)))

with mock.patch("src.app_context.build_notifiers", return_value=[fake]):
    ctx.check_consumables()
check("同一天同一批不重复推送", len(fake.sent) == 1)

# 阈值调高后新增一项进入名单，集合变化应再次提醒
ctx.runtime.set("consumable_threshold", 80)
with mock.patch("src.app_context.build_notifiers", return_value=[fake]):
    ctx.check_consumables()
check("名单变化会再次提醒", len(fake.sent) == 2)

cached, at = ctx.consumables_view()
check("耗材列表已缓存供页面展示", len(cached) == 4 and at is not None)
check("不足的排在前面", cached[0].percent is None or cached[0].percent <= 8)

ctx.runtime.set("consumable_enabled", False)
with mock.patch("src.app_context.build_notifiers", return_value=[fake]):
    ctx.check_consumables()
check("关闭后不再拉取推送", len(fake.sent) == 2)

print("--- 页面渲染 ---")
import re

from werkzeug.security import generate_password_hash

from src.web.app import create_app

ctx.storage.save_user("admin", generate_password_hash("test1234"))
app = create_app(ctx)
client = app.test_client()
login_html = client.get("/login").data.decode("utf-8", "ignore")
csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
client.post("/login", data={"username": "admin", "password": "test1234", "csrf_token": csrf})

home = client.get("/?trend=168").data.decode("utf-8", "ignore")
check("概览页渲染趋势卡片", "在线率趋势" in home)
check("概览页渲染耗材卡片", "耗材与电池" in home)
check("概览页有事件历史入口", "/history" in home)

hist = client.get("/history?days=7")
check("历史页可访问", hist.status_code == 200)
body = hist.data.decode("utf-8", "ignore")
check("历史页渲染筛选栏", "事件历史" in body and "全部类型" in body)
check("历史页把类型翻成中文", "耗材不足" in body)
check("历史页显示送达状态", "已送达" in body or "未送达" in body)
check("按类型筛选可用", client.get("/history?kind=consumable_low").status_code == 200)
check("关键字筛选可用", client.get("/history?q=PP").status_code == 200)
check("越界页码自动回到最后一页", client.get("/history?page=999").status_code == 200)
check("非法参数不报错", client.get("/history?days=abc&page=-3").status_code == 200)

print("--- 本轮修复回归 ---")

# 1. 设备页「按设备名新建并关联」提交的是整张档案表单（display_name/raw_name）
page = client.get("/").data.decode("utf-8", "ignore")
csrf2 = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
new_p = client.post("/api/profile/new",
                    data={"display_name": "书房灯", "raw_name": "书房灯", "key": "书房灯",
                          "did": "d-new"},
                    headers={"X-CSRF-Token": csrf2})
check("profile/new 接受设备页表单字段", new_p.status_code == 200 and new_p.json["ok"])
check("新建的档案已入库",
      "书房灯" in {p.canonical_key for p in ctx.storage.all_profiles()})
check("/api/state 死代码已移除", client.get("/api/state").status_code == 404)

# 2. 父链成环：A.parent=B 且 B.parent=A，互相抑制会让整组静默漏报
st_cyc = Storage(os.path.join(tmp, "cycle.db"), retention_days=0)
det_cyc = Detector(json.loads(json.dumps(base_cfg)), st_cyc)
e_cyc = det_cyc.evaluate(mk([dev("A", OFF, "设备A", parent="B"),
                             dev("B", OFF, "设备B", parent="A")]))
check("父链成环时不互相抑制",
      len([x for x in e_cyc if x.kind == "device_offline"]) == 2)

# 3. 趋势分桶以窗口起点为基准：近期密集数据不该被拉伸铺满整窗
st5 = Storage(os.path.join(tmp, "trend2.db"), retention_days=0)
for i in range(30):
    st5.record_check(CheckResult(
        provider="mijia_cloud", checked_at=datetime.now() - timedelta(minutes=4 * i),
        devices=[dev(f"t{j}", ON if j < 8 else OFF) for j in range(10)]), degraded=False)
s5 = st5.check_series("mijia_cloud", hours=24, points=48)
check("近期密集数据不会被拉伸成整窗", 2 <= len(s5) <= 8)

# 4. LIKE 通配符转义：搜 "%" 不能把全部事件都搜出来
st6 = Storage(os.path.join(tmp, "like.db"), retention_days=0)
st6.record_event(Event(kind="heartbeat", title="正常事件", message="无"), notified=True)
st6.record_event(Event(kind="heartbeat", title="电量 100%", message="无"), notified=True)
check("百分号不再当通配符", st6.query_events(keyword="%", days=7)[1] == 1)
check("下划线不再当通配符", st6.query_events(keyword="_", days=7)[1] == 0)

# 5. 配置批量读取：一轮刷新只重建一次配置，而不是每项一次
det_r = Detector(json.loads(json.dumps(base_cfg)), st6)
det_r.set_runtime(ctx.runtime)
_calls = [0]
_orig_snap = ctx.runtime.snapshot


def _count_snap():
    _calls[0] += 1
    return _orig_snap()


ctx.runtime.snapshot = _count_snap
try:
    det_r._refresh_from_runtime()
finally:
    ctx.runtime.snapshot = _orig_snap
check("一轮配置刷新只读一次 settings 表", _calls[0] == 1)
check("批量读取缺键不报错",
      "不存在.的.键" not in ctx.runtime.read("provider.active", "不存在.的.键"))

# 6. 未登录时设备页不该先打一次必然失败的云端请求
_cloud_calls = []


class _NoFetch:
    def fetch(self):
        _cloud_calls.append(1)
        raise AssertionError("未登录时不该请求云端")


ctx.build_provider = lambda: _NoFetch()
_orig_token = ctx.login_service.token_info
ctx.login_service.token_info = lambda: {"has_token": False, "error": ""}
try:
    ctx.invalidate_devices_cache()
    lst_n, msg_n = ctx.devices_view()
finally:
    ctx.login_service.token_info = _orig_token
check("未登录时不请求云端", lst_n == [] and not _cloud_calls)
check("未登录时给出可操作提示", "扫码" in msg_n)

# 7. 数据源：HA 地址格式校验 + 显式清空
bad_url = client.post("/datasource", data={"provider": "home_assistant",
                                           "ha_url": "192.168.1.10:8123",
                                           "csrf_token": csrf2})
check("HA 地址缺协议被拦下",
      bad_url.status_code == 200
      and "必须以 http:// 或 https:// 开头" in bad_url.data.decode("utf-8", "ignore"))
check("非法地址未落库", ctx.runtime.get("provider.home_assistant.url") != "192.168.1.10:8123")
client.post("/datasource", data={"provider": "mijia_cloud",
                                 "ha_url": "http://10.0.0.2:8123",
                                 "csrf_token": csrf2})
check("合法地址已保存", ctx.runtime.get("provider.home_assistant.url") == "http://10.0.0.2:8123")
client.post("/datasource", data={"provider": "mijia_cloud", "ha_clear": "on",
                                 "csrf_token": csrf2})
check("勾选清空后地址被删除", ctx.runtime.get("provider.home_assistant.url") == "")

# 8. 模板层：报告页不再拼 innerHTML；扫码页会处理会话过期且刷新后继续轮询
check("报告页不再给 DOM 赋值 innerHTML",
      ".innerHTML" not in client.get("/report").data.decode("utf-8", "ignore"))
qr_page = client.get("/login-mijia").data.decode("utf-8", "ignore")
check("扫码页刷新后仍会轮询", "startPolling" in qr_page)
check("扫码页处理会话过期", "401" in qr_page and "/login" in qr_page)

# 9. 启动不阻塞：调度器立刻返回，首次检测放后台线程
import time as _time

from src.main import start_scheduler

_t0 = _time.time()
_sch = start_scheduler(mock.Mock(), {"detection": {"cron": "*/5 * * * *",
                                                   "timezone": "Asia/Shanghai"}})
_elapsed = _time.time() - _t0
_sch.shutdown(wait=False)
check("启动不阻塞外部请求", _elapsed < 2)

# 10. 依赖上界：容器重建不会装到不兼容的主版本
_req = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "requirements.txt"), encoding="utf-8").read()
check("关键依赖有主版本上界",
      "Flask>=3.0.0,<4" in _req and "requests>=2.32.0,<3" in _req
      and "mijiaAPI>=5.0.0,<5.1" in _req)

print("ALL_INSIGHT_PASSED (%d 项)" % passed)
