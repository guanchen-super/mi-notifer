"""米家扫码登录服务：异步化二维码与轮询，供 Web 页面调用

mijiaAPI 的 QRlogin 是阻塞式（长轮询最多 120 秒），这里拆成两步：
  start()  -> 调 _get_qr_login_data() 拿到二维码链接（非阻塞），存会话
  后台线程 -> 调 _complete_qr_login() 等待扫码，完成后写 token 文件、更新状态
  status() -> Web 轮询当前状态与 token 有效期
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

STATE_IDLE = "idle"
STATE_WAITING = "waiting"
STATE_SUCCESS = "success"
STATE_FAILED = "failed"

# 哨兵：区分「调用方没传该参数（保持原值）」与「显式传 None（清空旧值）」。
# 原实现用 `is not None` 判断，导致 start() 想清空旧二维码时传 None 无效，
# 重新扫码期间页面一直显示上一次已失效的二维码。
_UNSET = object()

# 二维码来自米家云 API（外部不可信数据）。只允许 data:image/...;base64 与 http(s)
# 两类 URL，其余（含 javascript:、特殊字符注入）一律丢弃，杜绝进入前端 <img src>。
_QR_DATA_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+$")
_QR_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)


def _safe_qr(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _QR_DATA_RE.match(text) or _QR_HTTP_RE.match(text):
        return text
    return None


class LoginService:
    def __init__(self, auth_file: str):
        self.auth_file = Path(auth_file).expanduser()
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        # 写操作先落临时文件再原子替换，避免检测线程读到写了一半的 JSON
        self._tmp_file = self.auth_file.with_suffix(self.auth_file.suffix + ".tmp")
        self._state = STATE_IDLE
        self._qr_url: Optional[str] = None
        self._qr_image: Optional[str] = None
        self._message = ""
        self._updated_at = datetime.now()
        self._lock = threading.Lock()
        self._op_lock = threading.Lock()  # start/refresh 互斥，防止两个会话并发写同一文件
        self._thread: Optional[threading.Thread] = None

    def _write_token(self, api) -> None:
        """把库内存中的认证数据安全落盘：先写临时文件，再原子替换。"""
        import json

        self._tmp_file.parent.mkdir(parents=True, exist_ok=True)
        # 认证文件含米家 token，必须以 0600 创建（write_text 默认 0644 会让同机其他用户读走）
        fd = os.open(self._tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(api.auth_data, indent=2, ensure_ascii=False))
        os.replace(self._tmp_file, self.auth_file)
        try:
            os.chmod(self.auth_file, 0o600)  # 覆盖已存在的宽松权限文件
        except OSError:
            log.warning("设置认证文件权限失败：%s", self.auth_file)

    def status(self) -> dict:
        with self._lock:
            info = {
                "state": self._state,
                "message": self._message,
                # 出口再过滤一次：即便内部状态被意外污染，也不会把不可信数据交给前端
                "qr_url": _safe_qr(self._qr_url),
                "qr_image": _safe_qr(self._qr_image),
                "updated_at": self._updated_at.strftime("%Y-%m-%d %H:%M:%S"),
            }
        info.update(self.token_info())
        return info

    def token_info(self) -> dict:
        """读取认证文件，返回 token 状态与剩余天数"""
        if not self.auth_file.exists():
            return {"has_token": False, "expire_at": None, "days_left": None}
        try:
            import json

            data = json.loads(self.auth_file.read_text(encoding="utf-8"))
            expire = data.get("expireTime")
            if not expire:
                return {"has_token": True, "expire_at": None, "days_left": None}
            # expireTime 是毫秒时间戳
            expire_dt = datetime.fromtimestamp(float(expire) / 1000)
            days_left = round((expire_dt - datetime.now()).total_seconds() / 86400, 1)
            return {
                "has_token": True,
                "expire_at": expire_dt.strftime("%Y-%m-%d"),
                "days_left": max(days_left, 0),
            }
        except Exception as exc:
            log.warning("读取认证文件失败：%s", exc)
            # 异常详情只进日志，不把文件路径/解析细节回传给前端
            return {
                "has_token": False, "expire_at": None, "days_left": None,
                "error": "认证文件无法读取，请重新扫码登录",
            }

    def _set(self, state: str, message: str, qr_url=_UNSET,
             qr_image=_UNSET) -> None:
        with self._lock:
            self._state = state
            self._message = message
            self._updated_at = datetime.now()
            if qr_url is not _UNSET:
                self._qr_url = qr_url  # 显式传 None 即清空
            if qr_image is not _UNSET:
                self._qr_image = qr_image

    def _seed_tmp(self) -> None:
        """刷新场景需要已有 token 作为基础，扫码新登录则从空文件开始。"""
        if self.auth_file.exists():
            shutil.copyfile(self.auth_file, self._tmp_file)
            try:
                os.chmod(self._tmp_file, 0o600)  # 库读写期间也不暴露 token
            except OSError:
                pass
        elif self._tmp_file.exists():
            self._tmp_file.unlink()

    def start(self) -> dict:
        """启动一次扫码。若 token 仍有效可自动刷新则直接返回成功（免扫码）"""
        if not self._op_lock.acquire(blocking=False):
            return {"started": False, "message": "已有登录/刷新操作进行中", **self.status()}
        if self._thread and self._thread.is_alive():
            self._op_lock.release()
            return {"started": False, "message": "已有扫码会话进行中", **self.status()}

        self._set(STATE_WAITING, "正在获取二维码…", qr_url=None, qr_image=None)

        def worker() -> None:
            try:
                from mijiaAPI import mijiaAPI

                self._seed_tmp()
                # 让库把认证信息写到临时文件，完成后由 _write_token 原子替换
                api = mijiaAPI(str(self._tmp_file))
                # 扫码流程依赖库的私有方法；升级 mijiaAPI 后它们可能改名，
                # 否则用户只会看到一句 AttributeError，猜不到是版本问题。
                if not hasattr(api, "_get_qr_login_data"):
                    raise RuntimeError(
                        "当前 mijiaAPI 版本不支持扫码登录（缺少 _get_qr_login_data），"
                        "请把 requirements.txt 里的 mijiaAPI 固定为 5.0.x"
                    )
                data = api._get_qr_login_data()
                if data.get("refreshed"):
                    # 库的 refreshed 标志不等于"认证文件确实变好"：
                    # 校验通过才覆盖；否则旧 token 若仍有效就原样保留。
                    old = self._read_auth(self.auth_file) or {}
                    new = getattr(api, "auth_data", None)
                    before = self._expire_of(old)
                    after = self._expire_of(new)
                    safe = self._auth_is_safe(old, new)
                    extended = after is not None and (before is None or after > before)
                    if safe and extended:
                        self._write_token(api)
                        self._set(STATE_SUCCESS, "Token 已自动刷新，无需扫码",
                                  qr_url=None, qr_image=None)
                    elif old:
                        self._set(STATE_SUCCESS, "Token 仍有效，无需扫码（已保留原认证文件）",
                                  qr_url=None, qr_image=None)
                    else:
                        raise ValueError("库报告已刷新但认证信息无效，已拒绝写入空 token")
                    return

                login_url = data.get("loginUrl")
                qr_image = _safe_qr(data.get("qr"))
                if not qr_image:
                    raise ValueError("米家云返回的二维码格式不被接受，已拒绝渲染")
                self._set(
                    STATE_WAITING,
                    "请用米家 App 扫描二维码",
                    qr_url=_safe_qr(login_url),
                    qr_image=qr_image,
                )
                log.info("二维码已生成，等待扫码（%d 字节）", len(qr_image))

                if not hasattr(api, "_complete_qr_login"):
                    raise RuntimeError(
                        "当前 mijiaAPI 版本不支持扫码登录（缺少 _complete_qr_login），"
                        "请把 requirements.txt 里的 mijiaAPI 固定为 5.0.x"
                    )
                api._complete_qr_login(data)  # 库写 self._tmp_file
                self._write_token(api)  # 原子替换到 auth_file
                self._set(STATE_SUCCESS, "登录成功，认证信息已保存", qr_url=None, qr_image=None)
                log.info("扫码登录完成")
            except Exception as exc:
                # 失败同样清空旧二维码，避免页面残留失效的码误导用户重复扫码
                self._set(STATE_FAILED, f"登录失败：{type(exc).__name__}: {exc}",
                          qr_url=None, qr_image=None)
                log.exception("扫码登录失败")
            finally:
                self._op_lock.release()

        self._thread = threading.Thread(target=worker, daemon=True, name="mijia-login")
        self._thread.start()
        return {"started": True, **self.status()}

    @staticmethod
    def _read_auth(path: Path) -> Optional[dict]:
        try:
            import json

            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _expire_of(data: Optional[dict]) -> Optional[float]:
        """取 expireTime（毫秒时间戳），读不到返回 None"""
        if not isinstance(data, dict):
            return None
        value = data.get("expireTime")
        try:
            return float(value) if value else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _auth_is_safe(old: Optional[dict], new) -> bool:
        """刷新结果是否允许覆盖现有认证文件。

        mijiaAPI 可能"不抛异常但把 auth_data 改成残缺字典"。若直接写回，
        还能用的 serviceToken / passToken 会被抹掉，页面却仍显示已登录。
        这里要求：关键字段仍在、旧字段一个不少、至少有一个 token 非空。
        """
        if not isinstance(new, dict):
            return False
        old = old or {}
        for key in ("serviceToken", "passToken"):
            if key in old and not new.get(key):
                return False
        if set(old) - set(new):
            return False
        return bool(new.get("serviceToken") or new.get("passToken"))

    def _expire_ms(self) -> Optional[float]:
        return self._expire_of(self._read_auth(self.auth_file))

    def refresh_token(self) -> dict:
        """尝试免扫码刷新 token。只有有效期确实延长才算成功，否则提示扫码"""
        if not self.auth_file.exists():
            return {"refreshed": False, "message": "尚未登录，请先扫码", **self.token_info()}
        if not self._op_lock.acquire(blocking=False):
            return {"refreshed": False, "message": "已有登录/刷新操作进行中"}
        try:
            from mijiaAPI import mijiaAPI

            old = self._read_auth(self.auth_file) or {}
            before = self._expire_of(old)
            self._seed_tmp()
            api = mijiaAPI(str(self._tmp_file))
            # check_new_msg 内部会用 passToken 刷新 serviceToken，写临时文件
            api.check_new_msg(refresh_token=True)
            new = getattr(api, "auth_data", None)
            after = self._expire_of(new)
            # 原实现先 _write_token 再检查有效期：库若静默失败并把 auth_data
            # 改成残缺字典，旧 token 就被抹掉了，而接口还显示"已登录"。
            # 现在必须先验证通过才落盘；不通过则原文件一个字节都不动。
            extended = after is not None and (before is None or after > before)
            if not (self._auth_is_safe(old, new) and extended):
                return {
                    "refreshed": False,
                    "message": "刷新结果未通过校验，已保留原认证文件；临期请重新扫码",
                    **self.token_info(),
                }
            self._write_token(api)
            return {"refreshed": True, "message": "Token 已刷新", **self.token_info()}
        except Exception as exc:
            return {
                "refreshed": False,
                "message": f"刷新失败：{type(exc).__name__}: {exc}；请重新扫码",
            }
        finally:
            self._op_lock.release()
