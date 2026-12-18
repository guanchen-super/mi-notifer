"""Bark 通知渠道：支持官方服务与自建 Bark Server"""
from __future__ import annotations

import logging
from typing import Any

import requests

from ..models import Event
from .base import Notifier

log = logging.getLogger(__name__)

# 事件类型 -> Bark 提示音，空串表示用服务端默认
SOUND_MAP: dict[str, str] = {
    "device_offline": "alarm",
    "device_recovered": "glass",
    "cloud_degraded": "warning",
    "cloud_recovered": "glass",
    "provider_error": "error",
    "provider_recovered": "glass",
    "heartbeat": "silent",
}


class BarkNotifier(Notifier):
    name = "bark"

    def __init__(self, cfg: dict):
        self.server = str(cfg.get("server", "https://api.day.app")).rstrip("/")
        self.key = str(cfg.get("key", ""))
        self.group = str(cfg.get("group", "miNotifier"))
        self.enabled = bool(cfg.get("enabled", False))
        self.timeout = int(cfg.get("timeout_seconds", 10))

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
        try:
            resp = requests.post(
                f"{self.server}/{self.key}",
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json() if resp.headers.get("Content-Type", "").startswith("application/json") else {}
            if isinstance(data, dict) and data.get("code") not in (None, 200):
                log.error("Bark 推送返回错误：%s", data)
                return False
            log.info("Bark 推送成功：%s", event.title)
            return True
        except Exception as exc:
            log.error("Bark 推送失败：%s: %s", type(exc).__name__, exc)
            return False
