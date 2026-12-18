import os
import re
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.storage import Storage
from src.profiles import ProfileResolver, canonical_name, strip_noise, STATE_PROVIDER
from src.detector import Detector
from src.models import CheckResult, Device, DeviceState
from src.runtime_config import RuntimeConfig
from src.login_service import LoginService

tmp = tempfile.mkdtemp()
st = Storage(os.path.join(tmp, "t.db"), retention_days=1)


def check(label, cond):
    assert cond, "FAILED: " + label
    print("OK", label)


def dev(did, name, model="m"):
    return Device(did=did, name=name, model=model, state=DeviceState.ONLINE)


def csrf_of(html):
    """从页面提取 CSRF Token（登录页用隐藏域，后台页用 meta）"""
    m = re.search(r'name="csrf_token" value="([^"]+)"', html) or \
        re.search(r'name="csrf-token" content="([^"]+)"', html)
    return m.group(1) if m else ""


print("--- 名称规范化 ---")
check("去空格括号", canonical_name("客厅 主灯(蓝牙)") == "客厅主灯")
check("去属性后缀", strip_noise("客厅主灯 亮度") == "客厅主灯")

print("--- 档案匹配 ---")
st.save_profile("客厅主灯", "客厅主灯", "客厅", False, 3, False, "客厅主灯")
r = ProfileResolver(st)
p, how = r.resolve(dev("a", "客厅主灯"))
check("精确匹配到档案", p is not None and p.offline_threshold == 3)
p2, how2 = r.resolve(dev("b", "客厅主灯 亮度"))
check("去后缀匹配", p2 is not None and how2 == "noise")

print("--- 忽略设备过滤 ---")
st.save_profile("卧室插座", "卧室插座", "", True, None, False, "卧室插座")
kept, report = r.apply([dev("a", "客厅主灯"), dev("c", "卧室插座")])
check("忽略设备被过滤", len(kept) == 1 and kept[0].did == "a")
check("忽略报告标记", any(m.get("ignored") for m in report))

print("--- 未匹配设备 ---")
kept2, report2 = r.apply([dev("z", "陌生设备XYZ")])
check("未匹配标记", any(m.get("match") == "unmatched" for m in report2))

print("--- 手动关联 ---")
st.save_name_alias("mijia_cloud", "z", "陌生设备XYZ", "客厅主灯")
p3, how3 = r.resolve(dev("z", "陌生设备XYZ"))
check("手动关联优先", p3 is not None and how3 == "manual")

print("--- 跨数据源状态延续 ---")
cfg = {
    "detection": {"offline_threshold": 2, "cloud_failure_ratio": 0.8,
                  "cloud_failure_min_devices": 3, "notify_cloud_recovery": True},
    "heartbeat": {"enabled": False, "interval_hours": 24},
}
det = Detector(cfg, st)
# 数据源 A：客厅主灯离线两次 -> 告警
d_off = Device(did="did-a", name="客厅主灯", state=DeviceState.OFFLINE)


def run_off():
    return det.evaluate(CheckResult(
        provider="mijia_cloud", checked_at=datetime.now(), devices=[d_off]
    ))


e1 = run_off()
e2 = run_off()
check("单设备阈值3：第1、2次不告警",
      not any(x.kind == "device_offline" for x in e1 + e2))
e3 = run_off()
check("单设备阈值3：第3次告警", any(x.kind == "device_offline" for x in e3))
# 切换数据源 B：did 变了，但档案 key 相同 -> 不重复告警
d_off_b = Device(did="device-id-b", name="客厅主灯", state=DeviceState.OFFLINE)
e3 = det.evaluate(CheckResult(provider="home_assistant", checked_at=datetime.now(), devices=[d_off_b]))
check("切数据源后不重复告警", not any(x.kind == "device_offline" for x in e3))

print("--- 静音 ---")
st.save_profile("静音灯", "静音灯", "", False, None, True, "静音灯")
d_silent = Device(did="s", name="静音灯", state=DeviceState.OFFLINE)
e4 = det.evaluate(CheckResult(provider="mijia_cloud", checked_at=datetime.now(), devices=[d_silent]))
e5 = det.evaluate(CheckResult(provider="mijia_cloud", checked_at=datetime.now(), devices=[d_silent]))
check("静音设备不推送离线告警", not any(x.kind == "device_offline" for x in e5))

print("--- 运行时配置热生效 ---")
rt = RuntimeConfig(cfg, st)
rt.set("provider", "home_assistant")
check("数据源切换读到新值", rt.active_provider() == "home_assistant")
rt.set("offline_threshold", 5)
check("阈值热更新", rt.get("detection.offline_threshold") == 5)

print("--- 扫码状态接口 ---")
ls = LoginService(os.path.join(tmp, "auth.json"))
s = ls.status()
check("初始无 token", s["has_token"] is False and s["state"] == "idle")

print("--- Web 登录页与鉴权 ---")
from src.web.app import create_app
from src.app_context import AppContext

os.environ["DB_PATH"] = os.path.join(tmp, "web.db")
os.environ["BARK_ENABLED"] = "false"
webctx = AppContext()
app = create_app(webctx)
client = app.test_client()
resp = client.get("/")
check("未登录重定向到登录页", resp.status_code == 302 and "/login" in resp.headers["Location"])
resp2 = client.get("/login")
html2 = resp2.data.decode("utf-8", "ignore")
check("首次访问提示设置密码", "首次" in html2 or "设置登录密码" in html2)
csrf = csrf_of(html2)
check("登录页注入 CSRF Token", bool(csrf))
setup_token = webctx.storage.get_setting("web_setup_token")
resp_no_csrf = client.post("/login", data={"username": "admin", "password": "test1234"})
check("缺少 CSRF Token 被拒绝", resp_no_csrf.status_code == 403)
resp_no_token = client.post("/login", data={"username": "admin", "password": "test1234",
                                            "csrf_token": csrf})
check("无初始化令牌不能设置密码",
      resp_no_token.status_code == 200 and "令牌不正确" in resp_no_token.data.decode("utf-8", "ignore"))
resp3 = client.post("/login", data={"username": "admin", "password": "test1234",
                                    "setup_token": setup_token, "csrf_token": csrf},
                    follow_redirects=True)
check("设置密码后进入概览", resp3.status_code == 200 and "概览" in resp3.data.decode("utf-8", "ignore"))
resp4 = client.get("/devices")
check("登录后可访问设备页", resp4.status_code == 200)
resp5 = client.get("/api/login/status")
check("登录后可读扫码状态", resp5.status_code == 200 and resp5.json["state"] == "idle")

print("ALL_WEB_SELFTEST_PASSED")
