"""备用通知渠道：Home Assistant 通知服务。

用途是给 Bark 补第二条腿：复用「数据源」里已填的 HA 地址与长期令牌，
把事件转发到 HA 的 notify 服务（如 mobile_app_iphone）。
Bark 挂了、手机收不到推送时，这条还能把告警送到 HA App。
"""
from __future__ import annotations

import logging

import requests

from ..models import Event
from .base import Notifier

log = logging.getLogger(__name__)


def _snippet(resp, limit: int = 200) -> str:
    try:
        text = " ".join((resp.text or "").split())
    except Exception:
        return "(响应体不可读)"
    return text[:limit] + ("…" if len(text) > limit else "")


class HomeAssistantNotifier(Notifier):
    name = "home_assistant"

    def __init__(self, cfg: dict, provider_cfg: dict | None = None):
        provider_cfg = provider_cfg or {}
        self.url = str(provider_cfg.get("url") or "").rstrip("/")
        self.token = str(provider_cfg.get("token") or "")
        service = str(cfg.get("service") or "").strip()
        # 用户可能填 "notify.mobile_app_x" 或 "mobile_app_x"，统一去掉域前缀
        if service.startswith("notify."):
            service = service[len("notify."):]
        self.service = service
        self.enabled = bool(cfg.get("enabled"))
        self.timeout = int(cfg.get("timeout_seconds", 10))
        # 与 Bark 一致：失败原因回显给「发送测试通知」，不必去翻容器日志
        self.last_error = ""

    def should_send(self, event: Event) -> bool:
        return (
            self.enabled
            and bool(self.url)
            and bool(self.token)
            and bool(self.service)
            and super().should_send(event)
        )

    def send(self, event: Event) -> bool:
        if not self.should_send(event):
            return False
        self.last_error = ""
        payload = {"title": event.title, "message": event.message}
        try:
            resp = requests.post(
                f"{self.url}/api/services/notify/{self.service}",
                headers={"Authorization": f"Bearer {self.token}"},
                json=payload,
                timeout=self.timeout,
            )
            if resp.status_code >= 400:
                self.last_error = f"HTTP {resp.status_code}：{_snippet(resp)}"
                log.error("HA 通知发送失败：%s（service=%s）", self.last_error, self.service)
                return False
            log.info("HA 通知发送成功：%s", event.title)
            return True
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.error("HA 通知发送失败：%s", self.last_error)
            return False
