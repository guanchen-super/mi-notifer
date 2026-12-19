"""Bark 通知渠道：支持官方服务与自建 Bark Server"""
from __future__ import annotations

import logging
import re
from typing import Any

import requests

from ..models import Event
from .base import Notifier

log = logging.getLogger(__name__)

# 事件类型 -> Bark 提示音，空串表示用服务端默认
SOUND_MAP: dict[str, str] = {
    "device_offline": "alarm",
    "device_recovered": "glass",
    "offline_digest": "alarm",
    "cloud_degraded": "warning",
    "cloud_recovered": "glass",
    "provider_error": "error",
    "provider_recovered": "glass",
    "auth_expiring": "alarm",
    "heartbeat": "silent",
}

# 设备 key 形如 PpBMLSVFoGouRSTTGY9fFd：字母数字与 _-，官方/自建都适用
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# 常见的"忘了替换"的占位文案。原样提交会得到 400，而页面只显示"已保存"，
# 排障时非常难定位，因此保存与测试时都直接拦下并给出可操作的提示。
_PLACEHOLDERS = ("在这里填", "填bark", "填 bark", "your", "xxx", "placeholder", "<", ">")


def validate_bark_key(key: str) -> str | None:
    """校验 Bark 设备 key 格式，返回错误描述；None 表示可用。

    key 是 URL 路径的一部分，含空格、斜杠、中文都会让请求落到错误端点，
    Bark 返回 400 或 404。这里提前拦掉，避免用户以为"保存成功"。
    """
    text = (key or "").strip()
    if not text:
        return "Bark Key 为空，请在 Bark App 首页复制设备 key"
    lowered = text.lower()
    for token in _PLACEHOLDERS:
        if token in lowered:
            return f"Bark Key 仍是占位文案（含「{token}」），请填入 Bark App 中的真实 key"
    if "/" in text or " " in text:
        return "Bark Key 只填设备 key（形如 PpBMLSVFoGouRSTTGY9fFd），不要带地址或斜杠"
    if not _KEY_RE.match(text):
        return "Bark Key 格式不正确：只允许字母、数字、下划线和短横线，长度 8~64"
    return None


def validate_bark_server(server: str) -> str | None:
    """校验推送服务地址；返回错误描述，None 表示可用"""
    text = (server or "").strip()
    if not text:
        return "Bark Server 不能为空，官方服务填 https://api.day.app"
    if not text.lower().startswith(("http://", "https://")):
        return "Bark Server 必须以 http:// 或 https:// 开头"
    return None


class BarkNotifier(Notifier):
    name = "bark"

    def __init__(self, cfg: dict):
        self.server = str(cfg.get("server", "https://api.day.app")).rstrip("/")
        self.key = str(cfg.get("key", "")).strip()
        self.group = str(cfg.get("group", "mi-notifier"))
        self.enabled = bool(cfg.get("enabled", False))
        self.timeout = int(cfg.get("timeout_seconds", 10))
        # 最近一次失败的详情。Web「发送测试通知」要把 HTTP 状态码与响应体回显给用户，
        # 否则只能去翻容器日志——上次那个 400 就是这样耗掉的。
        self.last_error = ""

    def should_send(self, event: Event) -> bool:
        return self.enabled and bool(self.key) and super().should_send(event)

    def send(self, event: Event) -> bool:
        if not self.should_send(event):
            return False
        payload: dict[str, Any] = {
            "title": event.title,
            "body": event.message,
            "group": self.group,
            "sound": SOUND_MAP.get(event.kind, ""),
        }
        self.last_error = ""
        try:
            resp = requests.post(
                f"{self.server}/{self.key}",
                json=payload,
                timeout=self.timeout,
            )
            # 不用 raise_for_status：Bark 的 400 响应体里通常写明了原因
            # （invalid key / device not found），直接丢弃等于让用户瞎猜。
            if resp.status_code >= 400:
                self.last_error = f"HTTP {resp.status_code}：{self._body_snippet(resp)}"
                log.error("Bark 推送失败：%s（server=%s）", self.last_error, self.server)
                return False
            data = resp.json() if resp.headers.get("Content-Type", "").startswith("application/json") else {}
            if isinstance(data, dict) and data.get("code") not in (None, 200):
                self.last_error = f"Bark 返回 code={data.get('code')}：{data.get('message') or data}"
                log.error("Bark 推送返回错误：%s", data)
                return False
            log.info("Bark 推送成功：%s", event.title)
            return True
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.error("Bark 推送失败：%s", self.last_error)
            return False

    @staticmethod
    def _body_snippet(resp, limit: int = 200) -> str:
        """取响应体片段用于回显；JSON 也原样返回（Bark 的错误信息在里面）"""
        try:
            text = resp.text or ""
        except Exception:
            return "(响应体不可读)"
        text = " ".join(text.split())
        return text[:limit] + ("…" if len(text) > limit else "")
