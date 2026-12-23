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

from .. import mijia_compat
from ..models import CheckResult, Consumable, Device, DeviceState, ProviderSpec
from .base import DeviceProvider

log = logging.getLogger(__name__)

# 房间缓存：成功后 6 小时再刷；失败后 10 分钟重试，别每轮检测都打一次接口
ROOM_TTL_SECONDS = 6 * 3600
ROOM_RETRY_SECONDS = 600


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _to_percent(value: Any) -> int | None:
    """value 是"剩余百分比"字符串（"45" 表示还剩 45%）

    解析不出来时返回 None，让这一项不参与阈值判断——宁可漏报一项，
    也不要因为把 "状态未知" 当成 0% 而天天推送。
    """
    if value is None:
        return None
    text = str(value).strip().rstrip("%")
    try:
        number = float(text)
    except ValueError:
        return None
    if number < 0:
        return None
    return int(round(min(number, 100)))


def _to_days(hours: Any) -> float | None:
    """left_time 单位是小时；转成天数供"约 N 天"展示"""
    try:
        value = float(str(hours).strip())
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value / 24.0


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
        # 房间归属不在设备列表里，要单独查 gethome_merged 并缓存：
        # 房间很少变，每 5 分钟拉一遍既浪费又增加被米家限流的风险。
        self._rooms: dict[str, str] = {}
        self._rooms_at = 0.0
        self._rooms_ok = False

    def _room_map(self) -> dict[str, str]:
        """did -> 房间名，带缓存；失败时退回档案里的分组。"""
        now = time.time()
        ttl = ROOM_TTL_SECONDS if self._rooms_ok else ROOM_RETRY_SECONDS
        if now - self._rooms_at < ttl:
            return self._rooms
        try:
            self._rooms = mijia_compat.room_map(self._get_api())
            self._rooms_ok = True
            log.info("拉取到 %d 台设备的房间归属", len(self._rooms))
        except Exception as exc:
            log.warning("获取房间列表失败（分组将沿用档案）：%s", exc)
            self._rooms_ok = False
        self._rooms_at = now
        return self._rooms

    def _get_api(self):
        if self._api is None:
            # 库的认证文件默认在 ~/.config/mijia-api/auth.json，这里显式指定以便挂载卷持久化。
            # 依赖缺失、认证文件损坏的提示统一由 mijia_compat 给出。
            self._api = mijia_compat.open_api(self.auth_file)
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
                raw_devices = mijia_compat.list_devices(api)
                if self.include_shared:
                    try:
                        raw_devices.extend(mijia_compat.list_shared_devices(api))
                    except Exception as exc:  # 共享设备失败不影响主列表
                        log.warning("获取共享设备列表失败：%s", exc)
                self._fill(result, raw_devices, self._room_map())
                return result
            except Exception as exc:
                last_error = exc
                log.warning("拉取米家设备列表失败（第 %d/%d 次）：%s", attempt, self.retries, exc)
                if attempt < self.retries:
                    time.sleep(2 * attempt)

        result.error = f"米家云端接口不可用：{type(last_error).__name__}: {last_error}"
        return result

    def _fill(self, result: CheckResult, raw_devices: list[dict],
              rooms: dict[str, str] | None = None) -> None:
        rooms = rooms or {}
        seen: set[str] = set()
        for raw in raw_devices:
            if not isinstance(raw, dict):
                continue
            did = str(raw.get("did") or raw.get("device_id") or "")
            if not did or did in seen:
                continue
            seen.add(did)

            state = pick_online(raw)
            # 少数接口会直接给 room_name；没有就用 gethome_merged 的映射
            room = str(raw.get("room_name") or raw.get("roomName") or "") or rooms.get(did, "")
            result.devices.append(
                Device(
                    did=did,
                    name=str(raw.get("name") or raw.get("deviceName") or did),
                    model=str(raw.get("model") or raw.get("spec_type") or ""),
                    state=state,
                    room=room,
                    parent_did=str(raw.get("parent_id") or raw.get("parentId") or ""),
                    raw=raw,
                )
            )
        log.info("拉取到 %d 台米家设备（云端）", len(result.devices))

    def fetch_consumables(self) -> list[Consumable]:
        """拉取耗材/电池剩余状况。

        米家接口 /v2/home/standard_consumable_items 按家庭返回，库已经做了遍历。
        一次请求会覆盖全部家庭，所以调用方必须限频（默认每天一次），
        不能跟着 5 分钟一轮的检测跑——米家对这类接口有频控。
        """
        api = self._get_api()
        items = mijia_compat.list_consumables(api)
        rooms = self._room_map()
        out: list[Consumable] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            did = str(item.get("did") or "")
            device = str(item.get("name") or did)
            details = item.get("details")
            # 库在"单耗材"时已经把 list 折成 dict，多耗材时仍是 list
            if isinstance(details, dict):
                details = [details]
            if not isinstance(details, list):
                continue
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                out.append(Consumable(
                    did=did,
                    device=device,
                    name=str(detail.get("description")
                             or detail.get("consumable_type") or "耗材"),
                    percent=_to_percent(detail.get("value")),
                    left_days=_to_days(detail.get("left_time")),
                    state=_to_int(detail.get("state")),
                    is_battery=str(detail.get("type_name") or "").strip().lower() == "battery",
                    online=bool(item.get("is_online", True)),
                    room=rooms.get(did, ""),
                ))
        log.info("拉取到 %d 项耗材信息", len(out))
        return out
