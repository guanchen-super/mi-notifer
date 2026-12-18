"""本轮新增功能与修复的回归测试

覆盖：
  1. Bark key / server 格式校验（避免占位文案被存进配置）
  2. BarkNotifier 把 HTTP 错误体记进 last_error（测试推送要回显原因）
  3. 未登录访问 /api/* 返回 401 JSON（而不是 302 到登录页）
  4. /api/notify/test 的启用检查与失败原因透传
  5. /api/profile/auto-link 批量建档案与关联
  6. 修改密码流程（旧密码校验、改后强制重新登录）
"""
import os
import re
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(tmp, "features.db")
os.environ["MIJIA_AUTH_FILE"] = os.path.join(tmp, "auth", "mijia.json")
os.environ["REPORT_DIR"] = os.path.join(tmp, "reports")
os.environ["BARK_ENABLED"] = "false"
os.environ["BARK_KEY"] = ""

from src.app_context import AppContext
from src.models import Device, DeviceState
from src.notifiers.bark import BarkNotifier, validate_bark_key, validate_bark_server
from src.web.app import create_app

passed = 0


def check(label, cond):
    global passed
    assert cond, "FAILED: " + label
    passed += 1
    print("OK", label)


def csrf_of(html):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html) or \
        re.search(r'name="csrf-token" content="([^"]+)"', html)
    return m.group(1) if m else ""


class FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = {"Content-Type": "application/json"}
        self.text = text or ('{"code":%d}' % (payload or {}).get("code", status_code))

    def json(self):
        return self._payload


print("--- Bark key / server 校验 ---")
check("合法 key 通过", validate_bark_key("PpBMLSVFoGouRSTTGY9fFd") is None)
check("空 key 被拒", validate_bark_key("") is not None)
check("占位文案被拒", validate_bark_key("在这里填Bark的key") is not None)
check("含斜杠被拒", validate_bark_key("https://api.day.app/abc") is not None)
check("含空格被拒", validate_bark_key("abc def ghi") is not None)
check("过短被拒", validate_bark_key("abc") is not None)
check("合法 server 通过", validate_bark_server("https://api.day.app") is None)
check("缺协议头被拒", validate_bark_server("api.day.app") is not None)
check("空 server 被拒", validate_bark_server("") is not None)

print("--- Bark 失败原因回传 ---")
n = BarkNotifier({"enabled": True, "key": "PpBMLSVFoGouRSTTGY9fFd",
                  "server": "https://api.day.app", "group": "g"})
with mock.patch("src.notifiers.bark.requests.post",
                return_value=FakeResp(400, {"code": 400, "message": "invalid key"},
                                      '{"code":400,"message":"invalid key"}')):
    from src.models import Event

    ok = n.send(Event(kind="heartbeat", title="t", message="m"))
check("400 判定失败", ok is False)
check("last_error 含状态码", "HTTP 400" in n.last_error)
check("last_error 含响应体", "invalid key" in n.last_error)

n2 = BarkNotifier({"enabled": True, "key": "PpBMLSVFoGouRSTTGY9fFd", "group": "g"})
with mock.patch("src.notifiers.bark.requests.post",
                return_value=FakeResp(200, {"code": 200, "message": "success"})):
    ok2 = n2.send(Event(kind="heartbeat", title="t", message="m"))
check("200 判定成功且无残留错误", ok2 is True and n2.last_error == "")

print("--- Web 初始化 ---")
ctx = AppContext()
app = create_app(ctx)
client = app.test_client()

resp = client.get("/api/login/status")
check("未登录访问接口返回 401", resp.status_code == 401)
check("401 携带 need_login 标记", resp.json.get("need_login") is True)

html = client.get("/login").data.decode("utf-8", "ignore")
csrf = csrf_of(html)
setup_token = ctx.storage.get_setting("web_setup_token")
resp = client.post("/login", data={"username": "admin", "password": "test1234",
                                   "setup_token": setup_token, "csrf_token": csrf})
check("首次设置密码成功", resp.status_code == 302)

home = client.get("/").data.decode("utf-8", "ignore")
csrf = csrf_of(home)
check("登录后页面含账号入口", "账号" in home)

print("--- 测试推送接口 ---")
resp = client.post("/api/notify/test", data={"csrf_token": csrf})
check("未启用 Bark 时拒绝", resp.status_code == 400 and "未启用" in resp.json["message"])

ctx.runtime.set("bark_enabled", True)
ctx.runtime.set("bark_key", "PpBMLSVFoGouRSTTGY9fFd")
with mock.patch("src.notifiers.bark.requests.post",
                return_value=FakeResp(200, {"code": 200, "message": "success"})):
    resp = client.post("/api/notify/test", data={"csrf_token": csrf})
check("测试推送成功", resp.status_code == 200 and resp.json["ok"] is True)

with mock.patch("src.notifiers.bark.requests.post",
                return_value=FakeResp(400, {"code": 400, "message": "device not found"},
                                      '{"code":400,"message":"device not found"}')):
    resp = client.post("/api/notify/test", data={"csrf_token": csrf})
check("测试推送失败回显原因", resp.status_code == 502 and "device not found" in resp.json["message"])

resp = client.post("/notify", data={"csrf_token": csrf, "bark_enabled": "on",
                                    "bark_server": "https://api.day.app",
                                    "bark_key": "在这里填Bark的key"})
body = resp.data.decode("utf-8", "ignore")
check("保存占位 key 被拒", "占位文案" in body)
check("占位 key 未落库", ctx.storage.get_setting("bark_key") != "在这里填Bark的key")

ctx.runtime.set("bark_key", "")
resp = client.post("/notify", data={"csrf_token": csrf, "bark_enabled": "on",
                                    "bark_server": "https://api.day.app"})
check("启用但无 key 被拒", "还没有填写 key" in resp.data.decode("utf-8", "ignore"))
ctx.runtime.set("bark_key", "PpBMLSVFoGouRSTTGY9fFd")

print("--- 一键批量关联 ---")
ctx._devices_cache = [
    Device(did="d1", name="客厅灯", state=DeviceState.ONLINE),
    Device(did="d2", name="客厅灯 亮度", state=DeviceState.ONLINE),
    Device(did="d3", name="卧室插座", state=DeviceState.ONLINE),
]
resp = client.post("/api/profile/auto-link", data={"csrf_token": csrf})
j = resp.json
check("批量关联成功", resp.status_code == 200 and j["ok"] is True)
check("三台设备全部关联", j["linked"] == 3)
check("同名设备复用档案（只新建 2 个）", j["created"] == 2)
check("档案数量正确", len(ctx.storage.all_profiles()) == 2)
check("别名写入 3 条", len(ctx.storage.all_name_aliases()) == 3)
check("重复调用幂等", client.post("/api/profile/auto-link",
                                  data={"csrf_token": csrf}).json["linked"] == 0)

print("--- 修改密码 ---")
page = client.get("/account").data.decode("utf-8", "ignore")
check("账号页可访问且含改密表单", "修改登录密码" in page and "confirm_password" in page)
check("账号页给出忘记密码恢复命令", "delete_all_users" in page)
resp = client.post("/account", data={"csrf_token": csrf, "old_password": "wrong",
                                     "new_password": "newpass123",
                                     "confirm_password": "newpass123"})
check("旧密码错误被拒", "原密码不正确" in resp.data.decode("utf-8", "ignore"))
resp = client.post("/account", data={"csrf_token": csrf, "old_password": "test1234",
                                     "new_password": "short",
                                     "confirm_password": "short"})
check("新密码过短被拒", "至少 8 位" in resp.data.decode("utf-8", "ignore"))
resp = client.post("/account", data={"csrf_token": csrf, "old_password": "test1234",
                                     "new_password": "newpass123",
                                     "confirm_password": "newpass999"})
check("两次输入不一致被拒", "不一致" in resp.data.decode("utf-8", "ignore"))

resp = client.post("/account", data={"csrf_token": csrf, "old_password": "test1234",
                                     "new_password": "newpass123",
                                     "confirm_password": "newpass123"})
check("改密码成功并跳登录页", resp.status_code == 302 and "/login" in resp.headers["Location"])

page = client.get("/login?changed=1").data.decode("utf-8", "ignore")
check("登录页提示密码已修改", "密码已修改" in page)
csrf = csrf_of(page)
resp = client.post("/login", data={"username": "admin", "password": "test1234",
                                   "csrf_token": csrf})
check("旧密码已失效", "用户名或密码错误" in resp.data.decode("utf-8", "ignore"))
csrf = csrf_of(client.get("/login").data.decode("utf-8", "ignore"))
resp = client.post("/login", data={"username": "admin", "password": "newpass123",
                                   "csrf_token": csrf})
check("新密码可登录", resp.status_code == 302 and "/login" not in resp.headers["Location"])

print("--- 会话过期跳转提示 ---")
client.get("/logout", method="POST", data={"csrf_token": csrf})
page = client.get("/login?expired=1").data.decode("utf-8", "ignore")
check("登录页提示会话过期", "登录已过期" in page)

print("ALL_FEATURES_PASSED (%d 项)" % passed)
