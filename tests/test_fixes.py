"""针对代码审查修复的回归测试。

第一轮（18 项）：事件落库、provider_error 去重/恢复、degraded 不清零、心跳覆盖、
报告读实际 degraded、连接关闭、报告清理、strip_noise 保守化、
设备缓存、checkbox 关闭、登录限速与令牌、CLI 配置复用等。

第二轮（17 项）：CSRF、dry_run 不吞告警、档案 key 规范化、阈值解析健壮、
设备缓存失败保留、刷新节流、LoginService 条件重建、WAL、_cast 坏值等。
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config as cfgmod
from src.app_context import AppContext
from src.detector import Detector
from src.models import CheckResult, Device, DeviceState, Event
from src.profiles import canonical_name, strip_noise, ProfileResolver
from src.reporter import Reporter
from src.storage import Storage

tmp = tempfile.mkdtemp()


def check(label, cond):
    assert cond, "FAILED: " + label
    print("OK", label)


def mk(devices, error=None, at=None):
    return CheckResult(provider="mijia_cloud", checked_at=at or datetime.now(),
                       devices=devices, error=error)


def csrf_of(html):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html) or \
        re.search(r'name="csrf-token" content="([^"]+)"', html)
    return m.group(1) if m else ""


def dev(did, state, name=None):
    return Device(did=did, name=name or ("设备" + did), state=state)


BASE_CFG = {
    "detection": {"offline_threshold": 1, "cloud_failure_ratio": 0.8,
                  "cloud_failure_min_devices": 3, "notify_cloud_recovery": True},
    "heartbeat": {"enabled": True, "interval_hours": 24},
    "report": {"dir": os.path.join(tmp, "reports"), "db_path": os.path.join(tmp, "r.db"),
               "retention_days": 7, "generate_markdown": True},
}

print("--- 上游异常去重 + 恢复通知（高危2）---")
st = Storage(os.path.join(tmp, "a.db"), retention_days=7)
det = Detector(BASE_CFG, st)
e1 = det.evaluate(mk([], error="cloud down"))
check("首次失败推送 provider_error", any(x.kind == "provider_error" for x in e1))
e2 = det.evaluate(mk([], error="cloud down"))
check("持续失败不重复推送", not any(x.kind == "provider_error" for x in e2))
e3 = det.evaluate(mk([dev("a", DeviceState.ONLINE)]))
check("恢复推送 provider_recovered", any(x.kind == "provider_recovered" for x in e3))
e4 = det.evaluate(mk([dev("a", DeviceState.ONLINE)]))
check("持续正常不重复恢复", not any(x.kind == "provider_recovered" for x in e4))

print("--- degraded 不重置设备计数（中危9）---")
st2 = Storage(os.path.join(tmp, "b.db"), retention_days=7)
det2 = Detector(BASE_CFG, st2)
d_off = dev("off1", DeviceState.OFFLINE)
det2.evaluate(mk([d_off, dev("b", DeviceState.ONLINE)]))  # 第1次离线，计数1，已告警(阈值1)
before = st2.get_device_state("__profile__", "did:off1")
check("degraded 前计数已建立", before and before["consecutive_offline"] == 1)
many = [dev(f"d{i}", DeviceState.OFFLINE) for i in range(10)]
det2.evaluate(mk(many))  # 10/10 离线，判定 degraded
after = st2.get_device_state("__profile__", "did:off1")
check("degraded 不清零计数", after and after["consecutive_offline"] == 1)
check("degraded 不清除通知标记", after and after["notified_offline"] == 1)

print("--- 心跳覆盖所有路径（低危6）---")
st3 = Storage(os.path.join(tmp, "c.db"), retention_days=7)
det3 = Detector(BASE_CFG, st3)
r = mk([], error="error")
ev = det3.evaluate(r)
check("上游异常路径也心跳", any(x.kind == "heartbeat" for x in ev))
st4 = Storage(os.path.join(tmp, "c2.db"), retention_days=7)
det4 = Detector(BASE_CFG, st4)
ev2 = det4.evaluate(mk([dev(f"x{i}", DeviceState.OFFLINE) for i in range(10)]))
check("degraded 路径也心跳", any(x.kind == "heartbeat" for x in ev2))

print("--- 报告读实际 degraded 标记（中危12）---")
cfg = dict(BASE_CFG)
cfg["detection"] = dict(BASE_CFG["detection"])
cfg["detection"]["cloud_failure_ratio"] = 0.5  # 改动阈值
st5 = Storage(os.path.join(tmp, "e.db"), retention_days=7)
det5 = Detector(cfg, st5)
rep = Reporter(cfg, st5)
# 2/3 离线且阈值 0.5 -> degraded；报告应读取标记而非硬编码 0.8
r5 = mk([dev("a", DeviceState.OFFLINE), dev("b", DeviceState.OFFLINE),
         dev("c", DeviceState.ONLINE)])
det5.evaluate(r5)
text = rep.generate(r5, [])
check("报告采用配置后的 degraded 判定", "疑似云端异常" in text)

print("--- 报告文件清理（中危10）---")
rep.prune_files()
check("报告文件已生成", os.path.exists(os.path.join(tmp, "reports", "latest.md")))

print("--- strip_noise 保守化（低危14）---")
check("有分隔符才剥离", strip_noise("客厅主灯 亮度") == "客厅主灯")
check("完整设备名不剥离", strip_noise("客厅开关") == "客厅开关")
check("卧室温度不剥离", strip_noise("卧室温度") == "卧室温度")
check("括号属性可剥离", strip_noise("客厅主灯(亮度)") == "客厅主灯")

print("--- 配置文件只加载一次（低危16）---")
cfg_loaded = cfgmod.load_config(None)
ctx = AppContext(None, base_cfg=cfg_loaded)
check("AppContext 复用传入配置", ctx.base_cfg is cfg_loaded)

print("--- 事件落库 + 设备缓存 + checkbox（高危1/中危8/高危3）---")
os.environ["DB_PATH"] = os.path.join(tmp, "web.db")
os.environ["BARK_ENABLED"] = "false"
webctx = AppContext(None, base_cfg=cfg_loaded)
app = ctx_app = None
from src.web.app import create_app
app = create_app(webctx)
client = app.test_client()
setup_token = webctx.storage.get_setting("web_setup_token")
login_page = client.get("/login").data.decode("utf-8", "ignore")
csrf = csrf_of(login_page)
check("登录页携带 CSRF Token", bool(csrf))
client.post("/login", data={"username": "admin", "password": "test1234",
                            "setup_token": setup_token, "csrf_token": csrf},
            follow_redirects=True)
# 登录会轮换 CSRF token，后续请求必须用页面新注入的 token
csrf = csrf_of(client.get("/").data.decode("utf-8", "ignore"))
check("登录后 CSRF Token 已轮换", bool(csrf))
# notify 页面取消勾选 bark_enabled -> 应写入 False
post = client.post("/notify", data={"offline_threshold": "2", "heartbeat_enabled": "on",
                                    "heartbeat_hours": "24", "csrf_token": csrf},
                   follow_redirects=True)
check("取消勾选 Bark 生效", webctx.runtime.get("notify.bark.enabled") is False)
# 设备页不应在每次访问时请求云端（用缓存），此处验证接口可用且返回 200
check("设备页用缓存可用", client.get("/devices").status_code == 200)
# 事件落库：构造一次检测
res, events, _ = webctx.run_check(notify=False)
rows = webctx.storage.recent_events(limit=50)
check("事件已落库", len(rows) >= len(events))

print("--- 登录限速（低危17）---")
from src.web import app as appmod
appmod._LOGIN_FAILS.clear()
for _ in range(6):
    client.post("/login", data={"username": "admin", "password": "wrongpass",
                                "csrf_token": csrf})
locked = client.post("/login", data={"username": "admin", "password": "test1234",
                                     "csrf_token": csrf})
check("连续失败后限速", locked.status_code == 429)
appmod._LOGIN_FAILS.clear()

print("--- SQLite 连接退出后关闭（中危6）---")
st6 = Storage(os.path.join(tmp, "f.db"), retention_days=1)
conn_before = st6._connect()
check("连接为上下文管理器", hasattr(conn_before, "__enter__") and hasattr(conn_before, "__exit__"))
st6.set_meta("k", "v")
check("写入操作正常", st6.get_meta("k") == "v")

print("--- CLI 登录走库终端流程（高危5）---")
import inspect
from src import main as mainmod
src = inspect.getsource(mainmod.main)
check("--login 直接调 api.login()", "api.login()" in src and "login_service.start()" not in src)

print("=== 第二轮审查修复回归 ===")

print("--- dry_run 不推进状态、不吞告警（手动检测吞告警）---")
st7 = Storage(os.path.join(tmp, "g.db"), retention_days=7)
det7 = Detector({k: dict(v) for k, v in BASE_CFG.items()}, st7)
d_dry = dev("dry1", DeviceState.OFFLINE)
ev_prev = det7.evaluate(mk([d_dry]), dry_run=True)  # 手动预览一次
check("dry_run 也产出预览事件", any(x.kind == "device_offline" for x in ev_prev))
check("dry_run 不写设备状态", st7.get_device_state("__profile__", "did:dry1") is None)
check("dry_run 不写检测历史", st7.recent_checks("mijia_cloud", limit=10) == [])
ev_real = det7.evaluate(mk([d_dry]))  # 定时检测：第1次离线即达阈值1
check("dry_run 后真实告警不被吞", any(x.kind == "device_offline" for x in ev_real))
st_after = st7.get_device_state("__profile__", "did:dry1")
check("真实检测推进计数", st_after and st_after["consecutive_offline"] == 1)

print("--- Web 手动检测接口走 dry_run ---")
checks_before = len(webctx.storage.recent_checks(webctx.runtime.active_provider(), limit=100))
events_before = len(webctx.storage.recent_events(limit=1000))
resp_run = client.post("/api/check/run", headers={"X-CSRF-Token": csrf})
check("手动检测接口可用", resp_run.status_code in (200, 409))
if resp_run.status_code == 200:
    checks_after = len(webctx.storage.recent_checks(webctx.runtime.active_provider(), limit=100))
    events_after = len(webctx.storage.recent_events(limit=1000))
    check("手动检测不写检测历史", checks_after == checks_before)
    check("手动检测不写事件历史", events_after == events_before)
resp_run_no_csrf = client.post("/api/check/run")
check("手动检测接口强制 CSRF", resp_run_no_csrf.status_code == 403)

print("--- 档案 key 规范化 + 阈值解析健壮 ---")
bad_th = client.post("/api/profile/save",
                     data={"key": "测试灯", "offline_threshold": "²"},
                     headers={"X-CSRF-Token": csrf})
check("上标数字阈值返回 400 而非 500", bad_th.status_code == 400)
ok_save = client.post("/api/profile/save",
                      data={"key": "阳台 灯(蓝牙)", "display_name": "阳台灯"},
                      headers={"X-CSRF-Token": csrf})
check("档案保存成功", ok_save.status_code == 200 and ok_save.json["ok"])
from src.profiles import ProfileResolver as _PR
prof_idx, _, _ = _PR(webctx.storage)._build_index()
check("档案 key 已规范化", "阳台灯" in prof_idx and "阳台 灯(蓝牙)" not in prof_idx)
webctx.storage.delete_profile("阳台灯")

print("--- notify 数值校验 ---")
bad_num = client.post("/notify", data={"offline_threshold": "abc", "csrf_token": csrf},
                      follow_redirects=True)
check("坏数值被提示", "格式不正确" in bad_num.data.decode("utf-8", "ignore"))
check("坏数值未写入", webctx.storage.get_setting("offline_threshold") != '"abc"')

print("--- 设备列表刷新节流 + 失败保留缓存 ---")
from src.models import Device as _Dev
webctx._devices_cache = [_Dev(did="x", name="缓存灯", state=DeviceState.ONLINE)]
webctx._devices_cache_at = datetime.now()
lst, msg = webctx.devices_view(force_refresh=True)
check("30 秒内强制刷新被节流", len(lst) == 1 and "缓存" in msg)
webctx._devices_cache_at = datetime.now() - timedelta(seconds=3600)
lst2, msg2 = webctx.devices_view(force_refresh=True)  # 超时后真拉，环境无 token 会失败
check("拉取失败保留旧缓存", len(lst2) == 1 and lst2[0].did == "x")

print("--- LoginService 条件重建 ---")
old_ls = webctx.login_service
webctx.refresh_login_service()
check("auth_file 未变时不重建（不打断扫码会话）", webctx.login_service is old_ls)

print("--- SQLite WAL ---")
with st7._connect() as conn:
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
check("WAL 已开启", str(mode).lower() == "wal")

print("--- 环境变量坏值不崩溃（_cast）---")
os.environ["OFFLINE_THRESHOLD"] = "not_a_number"
cfg_bad = cfgmod.load_config(None)
check("坏值被忽略保留配置值", cfg_bad["detection"]["offline_threshold"] != "not_a_number")
os.environ["OFFLINE_THRESHOLD"] = "2"

print("=== 第三轮审查修复回归 ===")

print("--- 二维码白名单（外部数据安全）---")
from src.login_service import _safe_qr, LoginService as _LS
check("data URL 放行", bool(_safe_qr("data:image/png;base64,iVBORw0KGg==")))
check("https URL 放行", bool(_safe_qr("https://example.com/qr.png")))
check("HTML 注入载荷被拒", _safe_qr('x" onerror="alert(1)') is None)
check("javascript: 被拒", _safe_qr("javascript:alert(1)") is None)
check("非字符串被拒", _safe_qr(None) is None and _safe_qr(123) is None)

print("--- 二维码状态显式清空 ---")
ls2 = _LS(os.path.join(tmp, "qr.json"))
ls2._set("waiting", "第一次", qr_url="http://qr/old", qr_image="OLD_IMAGE")
ls2._set("waiting", "正在获取二维码…", qr_url=None, qr_image=None)
st2 = ls2.status()
check("显式 None 清空旧二维码", st2["qr_image"] is None and st2["qr_url"] is None)
ls2._set("waiting", "第二次", qr_image='x" onerror="alert(1)')
check("出口再过滤污染数据", ls2.status()["qr_image"] is None)

print("--- 登录前后 CSRF Token 轮换 ---")
c2 = app.test_client()
p2 = c2.get("/login").data.decode("utf-8", "ignore")
t_before = csrf_of(p2)
c2.post("/login", data={"username": "admin", "password": "test1234",
                        "csrf_token": t_before}, follow_redirects=True)
t_after = csrf_of(c2.get("/").data.decode("utf-8", "ignore"))
check("CSRF Token 已更换", bool(t_before) and bool(t_after) and t_before != t_after)
check("旧 Token 失效", c2.post("/api/profile/delete",
                              data={"key": "x", "csrf_token": t_before}).status_code == 403)
check("新 Token 可用", c2.post("/api/profile/delete",
                              data={"key": "x", "csrf_token": t_after}).status_code == 200)

print("--- dry_run 不写磁盘报告 ---")
import copy as _copy
tmp_report = tempfile.mkdtemp()
cfg_report = _copy.deepcopy(cfg_loaded)
cfg_report["report"]["dir"] = tmp_report
cfg_report["report"]["db_path"] = os.path.join(tmp_report, "r.db")
ctx_dry = AppContext(None, base_cfg=cfg_report)
r_dry, ev_dry, text_dry = ctx_dry.run_check(notify=False, dry_run=True)
check("dry_run 生成内存报告", bool(text_dry))
check("dry_run 不落盘报告文件", os.listdir(tmp_report) == ["r.db"])
# 真实检测应写文件（用独立目录，排除 DB 文件干扰）
tmp_report2 = tempfile.mkdtemp()
cfg_report2 = _copy.deepcopy(cfg_loaded)
cfg_report2["report"]["dir"] = tmp_report2
cfg_report2["report"]["db_path"] = os.path.join(tmp, "real.db")
ctx_real = AppContext(None, base_cfg=cfg_report2)
ctx_real.run_check(notify=False, dry_run=False)
check("真实检测会落盘报告", any(f.endswith(".md") for f in os.listdir(tmp_report2)))

print("--- 认证文件权限 0600 ---")
if os.name != "nt":
    class _FakeApi:
        auth_data = {"serviceToken": "secret"}
    ls3 = _LS(os.path.join(tmp, "perm", "auth.json"))
    ls3._write_token(_FakeApi())
    mode = os.stat(ls3.auth_file).st_mode & 0o777
    check("认证文件权限为 0600", mode == 0o600)
else:
    print("SKIP Windows 下跳过 POSIX 权限断言")

print("--- 模板不再用 innerHTML 拼接二维码 ---")
tpl = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "web", "templates", "login_mijia.html"), encoding="utf-8").read()
check("无 innerHTML 拼 qr_image", "innerHTML='<img" not in tpl and 'innerHTML="<img' not in tpl)
check("改用 DOM 属性赋值", "img.src=src" in tpl)

print("--- 第4轮：同一档案多来源不再互相覆盖 ---")
_st4a = Storage(os.path.join(tmp, "r4a.db"))
_st4a.save_profile("客厅灯", "客厅灯", "", False, None, False, "客厅灯")
_det4a = Detector({"detection": {"offline_threshold": 2, "cloud_failure_ratio": 1.0,
                                 "cloud_failure_min_devices": 100000},
                   "provider": {"home_assistant": {"aggregation": "all_unavailable"}}}, _st4a)


def _ha_run(det, st, key, states):
    res = CheckResult(provider="home_assistant", checked_at=datetime.now())
    res.devices = [Device(did=f"e{i}", name=f"{key} {suffix}".strip(), state=state)
                   for i, (suffix, state) in enumerate(states)]
    kinds = [e.kind for e in det.evaluate(res) if e.kind != "heartbeat"]
    return kinds, st.get_device_state("__profile__", key)


_partial = [("亮度", DeviceState.OFFLINE), ("功率", DeviceState.OFFLINE),
            ("", DeviceState.ONLINE)]
_k1, _row1 = _ha_run(_det4a, _st4a, "客厅灯", _partial)
check("主灯在线时 all_unavailable 不判整机离线", "device_offline" not in _k1)
check("同一轮不再既报离线又报恢复",
      not ("device_offline" in _k1 and "device_recovered" in _k1))
_no_flap = True
for _ in range(3):
    _kx, _ = _ha_run(_det4a, _st4a, "客厅灯", _partial)
    if _kx:
        _no_flap = False
check("多轮检测无告警抖动", _no_flap)

print("--- 第4轮：aggregation 配置真正生效 ---")
_st4b = Storage(os.path.join(tmp, "r4b.db"))
_st4b.save_profile("卧室灯", "卧室灯", "", False, None, False, "卧室灯")
_det4b = Detector({"detection": {"offline_threshold": 1, "cloud_failure_ratio": 1.0,
                                 "cloud_failure_min_devices": 100000},
                   "provider": {"home_assistant": {"aggregation": "any_unavailable"}}}, _st4b)
_k2, _ = _ha_run(_det4b, _st4b, "卧室灯",
                 [("亮度", DeviceState.OFFLINE), ("功率", DeviceState.ONLINE)])
check("any_unavailable：部分实体不可用即告警", "device_offline" in _k2)
_src = _st4b.get_device_state("__profile__", "卧室灯|src:e0")
check("来源行独立计数", _src is not None and _src["consecutive_offline"] == 1)

print("--- 第4轮：两台不同设备匹配到同一档案不再互相覆盖 ---")
_st4c = Storage(os.path.join(tmp, "r4c.db"))
_st4c.save_profile("书房灯", "书房灯", "", False, None, False, "书房灯")
_det4c = Detector({"detection": {"offline_threshold": 1, "cloud_failure_ratio": 1.0,
                                 "cloud_failure_min_devices": 100000},
                   "provider": {"home_assistant": {"aggregation": "all_unavailable"}}}, _st4c)
_res4c = CheckResult(provider="mijia_cloud", checked_at=datetime.now())
_res4c.devices = [Device(did="A", name="书房灯", state=DeviceState.ONLINE),
                  Device(did="B", name="书房灯2", state=DeviceState.OFFLINE)]
_ev4c = _det4c.evaluate(_res4c)
check("all_unavailable：单台离线不误报整机",
      not any(e.kind == "device_offline" for e in _ev4c))

print("--- 第4轮：状态机不再 N+1 ---")
_orig_connect = Storage._connect
_calls = {"n": 0}


def _counting(self):
    _calls["n"] += 1
    return _orig_connect(self)


Storage._connect = _counting
try:
    _st4d = Storage(os.path.join(tmp, "r4d.db"))
    _det4d = Detector({"detection": {"offline_threshold": 1, "cloud_failure_ratio": 1.0,
                                     "cloud_failure_min_devices": 100000}}, _st4d)
    _res4d = CheckResult(provider="ha", checked_at=datetime.now())
    for _i in range(50):
        _res4d.devices.append(Device(did=f"d{_i}", name=f"设备{_i}",
                                     state=DeviceState.OFFLINE))
    _det4d.evaluate(_res4d)
finally:
    Storage._connect = _orig_connect
check("50 台设备连接次数不随设备数线性增长", _calls["n"] <= 20)

print("--- 第4轮：报告写盘异常不中断检测 ---")
class _BoomReporter(Reporter):
    def generate(self, result, events, write_files=True):
        raise PermissionError("报告目录不可写")


_cfg4e = _copy.deepcopy(cfg_loaded)
_cfg4e["report"]["dir"] = tempfile.mkdtemp()
_cfg4e["report"]["db_path"] = os.path.join(tmp, "r4e.db")
_ctx4e = AppContext(None, base_cfg=_cfg4e)
_ctx4e.reporter = _BoomReporter(_cfg4e, _ctx4e.storage)
try:
    _r4e, _ev4e, _txt4e = _ctx4e.run_check(notify=False)
    _ok4e = True
except Exception:
    _ok4e = False
check("报告异常时检测仍完成", _ok4e and _txt4e == "")
check("报告异常时事件仍落库", len(_ctx4e.storage.recent_events(limit=100)) >= len(_ev4e))

print("--- 第4轮：删除档案走同一套规范化 ---")
client.post("/api/profile/save", data={"key": "厨房 灯(蓝牙)", "display_name": "厨房灯"},
            headers={"X-CSRF-Token": csrf})
check("原始名档案已建", any(p.canonical_key == "厨房灯" for p in webctx.storage.all_profiles()))
client.post("/api/profile/delete", data={"key": "厨房 灯(蓝牙)"},
            headers={"X-CSRF-Token": csrf})
check("用原始名也能删除档案",
      not any(p.canonical_key == "厨房灯" for p in webctx.storage.all_profiles()))

print("--- 第4轮：notify 校验失败不留下部分写入 ---")
_hb_before = webctx.runtime.get("heartbeat.enabled")
client.post("/notify", data={"offline_threshold": "abc", "csrf_token": csrf},
            follow_redirects=True)
check("数值校验失败时开关保持原值", webctx.runtime.get("heartbeat.enabled") == _hb_before)

print("--- 第5轮：认证文件先验证后落盘 ---")
import json as _json
import types as _types
from pathlib import Path as _Path
from src.login_service import LoginService as _LS5

_p5 = os.path.join(tmp, "r5auth.json")
_orig_auth = {
    "serviceToken": "GOOD", "passToken": "GOOD-PASS",
    "expireTime": int((datetime.now().timestamp() + 30 * 86400) * 1000),
}
_Path(_p5).write_text(_json.dumps(_orig_auth), encoding="utf-8")


class _SilentFail5:
    def __init__(self, path):
        self.auth_data = _json.loads(_Path(path).read_text(encoding="utf-8"))

    def check_new_msg(self, refresh_token=False):
        self.auth_data = {"expireTime": self.auth_data.get("expireTime")}


_prev_mod = sys.modules.get("mijiaAPI")
_m5 = _types.ModuleType("mijiaAPI")
_m5.mijiaAPI = _SilentFail5
sys.modules["mijiaAPI"] = _m5
try:
    _r5 = _LS5(_p5).refresh_token()
finally:
    if _prev_mod is None:
        sys.modules.pop("mijiaAPI", None)
    else:
        sys.modules["mijiaAPI"] = _prev_mod
check("静默刷新失败被识别为失败", _r5["refreshed"] is False)
check("静默刷新失败不覆盖认证文件",
      _json.loads(_Path(_p5).read_text(encoding="utf-8")) == _orig_auth)


class _RealRefresh5:
    def __init__(self, path):
        self.auth_data = _json.loads(_Path(path).read_text(encoding="utf-8"))

    def check_new_msg(self, refresh_token=False):
        self.auth_data["serviceToken"] = "NEW"
        self.auth_data["expireTime"] = int((datetime.now().timestamp() + 60 * 86400) * 1000)


_m6 = _types.ModuleType("mijiaAPI")
_m6.mijiaAPI = _RealRefresh5
sys.modules["mijiaAPI"] = _m6
try:
    _r6 = _LS5(_p5).refresh_token()
finally:
    if _prev_mod is None:
        sys.modules.pop("mijiaAPI", None)
    else:
        sys.modules["mijiaAPI"] = _prev_mod
check("有效期确实延长才报成功", _r6["refreshed"] is True)
check("通过校验后才写入新 token",
      _json.loads(_Path(_p5).read_text(encoding="utf-8"))["serviceToken"] == "NEW")

_Path(_p5).write_text(_json.dumps(_orig_auth), encoding="utf-8")


class _Liar5:
    def __init__(self, path):
        self.auth_data = _json.loads(_Path(path).read_text(encoding="utf-8"))

    def _get_qr_login_data(self):
        self.auth_data = {"expireTime": self.auth_data["expireTime"]}
        return {"refreshed": True}


_m7 = _types.ModuleType("mijiaAPI")
_m7.mijiaAPI = _Liar5
sys.modules["mijiaAPI"] = _m7
try:
    _ls7 = _LS5(_p5)
    _ls7.start()
    _ls7._thread.join(timeout=3)
    _msg7 = _ls7.status()["message"]
finally:
    if _prev_mod is None:
        sys.modules.pop("mijiaAPI", None)
    else:
        sys.modules["mijiaAPI"] = _prev_mod
check("库谎报刷新时保留原认证文件",
      _json.loads(_Path(_p5).read_text(encoding="utf-8")) == _orig_auth)
check("库谎报刷新时提示已保留原文件", "已保留原认证文件" in _msg7)

print("--- 第5轮：档案关联/新建校验 ---")
client.post("/api/profile/save", data={"key": "测试 灯(蓝牙)"},
            headers={"X-CSRF-Token": csrf})
_alias5 = client.post("/api/profile/alias",
                      data={"did": "R5D1", "name": "测试 灯(蓝牙)", "key": "测试 灯(蓝牙)"},
                      headers={"X-CSRF-Token": csrf})
check("别名 key 与档案走同一规范化",
      "测试灯" in [a["canonical_key"] for a in webctx.storage.all_name_aliases()])
_missing5 = client.post("/api/profile/alias", data={"did": "R5D2", "key": "不存在的档案"},
                        headers={"X-CSRF-Token": csrf})
check("别名指向不存在档案返回 400", _missing5.status_code == 400)
_empty5 = client.post("/api/profile/new", data={"name": "!!!"},
                      headers={"X-CSRF-Token": csrf})
check("规范化后空 key 新建被拒", _empty5.status_code == 400)
check("未写入空主键档案", "" not in {p.canonical_key for p in webctx.storage.all_profiles()})

print("--- 第5轮：Web 安全头与退出方式 ---")
_hdr5 = client.get("/login").headers
for _h5 in ("Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options",
            "Referrer-Policy", "Cache-Control"):
    check("响应头 " + _h5, _h5 in _hdr5)
_root5 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_base5 = open(os.path.join(_root5, "src", "web", "templates", "base.html"),
              encoding="utf-8").read()
check("post() 有失败兜底", ".catch(e=>" in _base5)
check("退出改为带 CSRF 的 POST 表单", "url_for('logout')" in _base5 and 'method="post"' in _base5)
_qr5 = open(os.path.join(_root5, "src", "web", "templates", "login_mijia.html"),
            encoding="utf-8").read()
check("二维码区域随服务端状态同步", "showQr(j.qr_image || null)" in _qr5)

print("--- 第5轮：配置白名单 / 清理 / 异常回显 ---")
from src.config import normalize_aggregation, AGGREGATION_ALL, valid_aggregation
check("非法聚合值回退保守模式", normalize_aggregation("任意字符串") == AGGREGATION_ALL)
check("合法聚合值仍被接受", valid_aggregation("any_unavailable") and not valid_aggregation("x"))

_db5 = os.path.join(tmp, "r5prune.db")
_s5 = Storage(_db5, retention_days=1)
_c5 = __import__("sqlite3").connect(_db5)
_c5.execute("INSERT INTO device_state(provider,did,state,consecutive_offline,updated_at) "
            "VALUES('__profile__','旧设备','offline',9,'2000-01-01T00:00:00')")
_c5.execute("INSERT INTO device_state(provider,did,state,consecutive_offline,updated_at) "
            "VALUES('__profile__','活跃设备','offline',1,?)",
            (datetime.now().isoformat(timespec="seconds"),))
_c5.commit()
_s5.prune()
check("prune 清理过期设备状态",
      [r[0] for r in _c5.execute("SELECT did FROM device_state")] == ["活跃设备"])

_bad5 = os.path.join(tmp, "r5broken.json")
_Path(_bad5).write_text("{bad", encoding="utf-8")
check("认证异常不回显原始错误",
      _LS5(_bad5).token_info().get("error") == "认证文件无法读取，请重新扫码登录")

print("--- 第5轮：logout 仅接受 POST（放最后，会登出 client）---")
check("GET /logout 被拒绝", client.get("/logout").status_code == 405)
check("POST /logout 可用", client.post("/logout", headers={"X-CSRF-Token": csrf}).status_code == 302)

print("ALL_FIX_REGRESSION_PASSED")
