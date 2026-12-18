"""C 数据源：Home Assistant REST API

依赖用户自行在 NAS 上部署 HA，并安装 Xiaomi Home / Xiaomi Miot Auto 集成。
HA 中实体状态为 unavailable 表示设备或集成不可达，unknown 表示无读数（不算离线）。
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime

import requests

from ..models import CheckResult, Device, DeviceState, ProviderSpec
from .base import DeviceProvider

log = logging.getLogger(__name__)

UNAVAILABLE = "unavailable"


class HomeAssistantProvider(DeviceProvider):
    spec = ProviderSpec(
        name="home_assistant",
        description="Home Assistant REST API（需自行部署 HA 并接入米家集成）",
    )

    def __init__(self, cfg: dict):
        self.url = str(cfg["url"]).rstrip("/")
        self.token = str(cfg["token"])
        self.domains = [d.lower() for d in cfg.get("include_domains") or []]
        regex = cfg.get("include_entity_regex") or ""
        self.entity_re = re.compile(regex, re.IGNORECASE) if regex else None
        self.aggregation = cfg.get("aggregation", "all_unavailable")
        self.timeout = int(cfg.get("timeout_seconds", 15))
        self.retries = max(1, int(cfg.get("retries", 2)))

    def _request_states(self) -> list[dict]:
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = requests.get(
                    f"{self.url}/api/states",
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Content-Type": "application/json",
                    },
                    timeout=self.timeout,
                )
                if resp.status_code in (401, 403):
                    raise PermissionError(f"HA token 无效或无权限（HTTP {resp.status_code}）")
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, list):
                    raise ValueError("HA /api/states 返回格式异常")
                return data
            except Exception as exc:
                last_error = exc
                log.warning("请求 HA 失败（第 %d/%d 次）：%s", attempt, self.retries, exc)
                if attempt < self.retries:
                    time.sleep(2 * attempt)
        raise RuntimeError(f"Home Assistant API 不可用：{type(last_error).__name__}: {last_error}")

    def fetch(self) -> CheckResult:
        result = CheckResult(provider=self.spec.name, checked_at=datetime.now())
        try:
            states = self._request_states()
            self._fill(result, states)
        except Exception as exc:
            result.error = str(exc)
        return result

    def _fill(self, result: CheckResult, states: list[dict]) -> None:
        grouped: dict[str, list[dict]] = {}
        for entity in states:
            if not isinstance(entity, dict):
                continue
            entity_id = str(entity.get("entity_id") or "")
            if not entity_id:
                continue
            domain = entity_id.split(".", 1)[0].lower()
            if self.domains and domain not in self.domains:
                continue
            if self.entity_re and not self.entity_re.search(entity_id):
                continue

            attrs = entity.get("attributes") or {}
            # 优先用 HA 设备注册表里的 device_id 聚合，没有则用实体 ID
            device_key = str(attrs.get("device_id") or entity_id)
            grouped.setdefault(device_key, []).append(entity)

        for device_key, entities in grouped.items():
            states_list = [str(e.get("state", "")) for e in entities]
            all_unavailable = all(s == UNAVAILABLE for s in states_list)
            any_unavailable = any(s == UNAVAILABLE for s in states_list)
            if all_unavailable:
                state = DeviceState.OFFLINE
            elif any_unavailable and self.aggregation == "any_unavailable":
                state = DeviceState.OFFLINE
            else:
                state = DeviceState.ONLINE

            primary = entities[0]
            attrs = primary.get("attributes") or {}
            name = str(attrs.get("friendly_name") or device_key)
            # friendly_name 常带属性后缀（如 "客厅灯 亮度"），多实体时取设备级名称的首段
            if len(entities) > 1 and " " in name:
                name = name.split(" ", 1)[0]

            result.devices.append(
                Device(
                    did=device_key,
                    name=name,
                    model=str(attrs.get("model") or attrs.get("integration") or ""),
                    state=state,
                    raw={
                        "entity_ids": [e.get("entity_id") for e in entities],
                        "states": states_list,
                    },
                )
            )
        log.info("拉取到 %d 台设备实体组（HA），域过滤=%s", len(result.devices), self.domains or "全部")
