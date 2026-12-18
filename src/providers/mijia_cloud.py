"""B 数据源：社区米家云 API（mijiaAPI，扫码登录）

覆盖米家 App 中账号下全部设备，包括网关子设备与第三方接入设备。
状态字段取云端 isOnline，与米家 App 显示一致。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..models import CheckResult, Device, DeviceState, ProviderSpec
from .base import DeviceProvider

log = logging.getLogger(__name__)


def _to_bool(value: Any) -> DeviceState:
    if value is None:
        return DeviceState.UNKNOWN
    if isinstance(value, bool):
        return DeviceState.ONLINE if value else DeviceState.OFFLINE
    if isinstance(value, (int, float)):
        return DeviceState.ONLINE if value != 0 else DeviceState.OFFLINE
    text = str(value).strip().lower()
    if text in ("true", "1", "online", "yes", "on"):
        return DeviceState.ONLINE
    if text in ("false", "0", "offline", "no", "off"):
        return DeviceState.OFFLINE
    return DeviceState.UNKNOWN


def pick_online(raw: dict) -> DeviceState:
    """兼容多种在线状态字段名。已知 mijiaAPI / python-miio 使用 isOnline / is_online"""
    for key in ("isOnline", "is_online", "online", "Online"):
        if key in raw:
            return _to_bool(raw[key])
    return DeviceState.UNKNOWN


class MijiaCloudProvider(DeviceProvider):
    spec = ProviderSpec(
        name="mijia_cloud",
        description="社区米家云 API（扫码登录，覆盖全部设备含子设备与第三方设备）",
        need_login=True,
    )

    def __init__(self, cfg: dict):
        self.auth_file = Path(cfg["auth_file"]).expanduser()
        self.include_shared = bool(cfg.get("include_shared", True))
        self.retries = max(1, int(cfg.get("retries", 2)))
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        self._api = None

    def _get_api(self):
        if self._api is None:
            try:
                from mijiaAPI import mijiaAPI
            except ImportError as exc:
                raise RuntimeError(
                    "缺少 mijiaAPI 依赖，请在容器中执行 pip install mijiaAPI 或重建镜像"
                ) from exc
            # 库的认证文件默认在 ~/.config/mijia-api/auth.json，这里显式指定以便挂载卷持久化。
            # 扫码写入采用「临时文件 + 原子替换」，正常不会读到半截 JSON；
            # 但若历史上残留损坏文件，给出明确错误而不是让检测静默失败。
            try:
                self._api = mijiaAPI(str(self.auth_file))
            except ValueError as exc:
                raise RuntimeError(
                    f"认证文件格式损坏（{self.auth_file}），请在后台重新扫码登录：{exc}"
                ) from exc
        return self._api

    def login(self) -> bool:
        api = self._get_api()
        log.info("请在终端用米家 App 扫描二维码完成登录，认证信息将保存到 %s", self.auth_file)
        api.login()
        log.info("登录完成")
        return True

    def fetch(self) -> CheckResult:
        result = CheckResult(provider=self.spec.name, checked_at=datetime.now())

        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                api = self._get_api()
                raw_devices = list(api.get_devices_list() or [])
                if self.include_shared:
                    try:
                        raw_devices.extend(list(api.get_shared_devices_list() or []))
                    except Exception as exc:  # 共享设备失败不影响主列表
                        log.warning("获取共享设备列表失败：%s", exc)
                self._fill(result, raw_devices)
                return result
            except Exception as exc:
                last_error = exc
                log.warning("拉取米家设备列表失败（第 %d/%d 次）：%s", attempt, self.retries, exc)
                if attempt < self.retries:
                    time.sleep(2 * attempt)

        result.error = f"米家云端接口不可用：{type(last_error).__name__}: {last_error}"
        return result

    def _fill(self, result: CheckResult, raw_devices: list[dict]) -> None:
        seen: set[str] = set()
        for raw in raw_devices:
            if not isinstance(raw, dict):
                continue
            did = str(raw.get("did") or raw.get("device_id") or "")
            if not did or did in seen:
                continue
            seen.add(did)

            state = pick_online(raw)
            result.devices.append(
                Device(
                    did=did,
                    name=str(raw.get("name") or raw.get("deviceName") or did),
                    model=str(raw.get("model") or raw.get("spec_type") or ""),
                    state=state,
                    room=str(raw.get("room_name") or raw.get("roomName") or ""),
                    parent_did=str(raw.get("parent_id") or raw.get("parentId") or ""),
                    raw=raw,
                )
            )
        log.info("拉取到 %d 台米家设备（云端）", len(result.devices))
