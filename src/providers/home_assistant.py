"""C 数据源：Home Assistant REST API

依赖用户自行在 NAS 上部署 HA，并安装 Xiaomi Home / Xiaomi Miot Auto 集成。
HA 中实体状态为 unavailable 表示设备或集成不可达，unknown 表示无读数（不算离线）。

这里只做"一个实体 -> 一台设备"的映射；同一台设备的多个实体如何折叠成一次
判定，统一交给 detector 按设备档案做（/api/states 不返回 device_id，
provider 层拿不到实体归属关系）。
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
        """一个实体产出一台设备。

        早期实现在这里用 attrs["device_id"] 分组再按 aggregation 折叠，但
        /api/states 并不返回 device_id，每组的实体数恒为 1，那段逻辑等于
        第二份口径（且绕过了 config.normalize_aggregation）。现在聚合只有
        detector 一处：它按设备档案把同一台设备的多个实体折成一次判定。
        """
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
            raw_state = str(entity.get("state", ""))
            # unavailable = 设备/集成不可达；unknown 表示暂时没有读数，不算离线
            state = (
                DeviceState.OFFLINE if raw_state == UNAVAILABLE else DeviceState.ONLINE
            )
            result.devices.append(
                Device(
                    did=entity_id,
                    name=str(attrs.get("friendly_name") or entity_id),
                    model=str(attrs.get("model") or attrs.get("integration") or ""),
                    state=state,
                    raw={"entity_id": entity_id, "ha_state": raw_state},
                )
            )
        log.info("拉取到 %d 个 HA 实体（域过滤=%s）", len(result.devices), self.domains or "全部")
