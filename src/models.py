"""统一数据模型：屏蔽不同数据源的差异"""
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional


class DeviceState(str, Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


@dataclass
class Device:
    """归一化后的设备"""

    did: str
    name: str
    model: str = ""
    state: DeviceState = DeviceState.UNKNOWN
    room: str = ""
    # 子设备归属（网关 did），用于报告里标注
    parent_did: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.name}（{self.model}）" if self.model else self.name


@dataclass
class CheckResult:
    """一次检测的结果"""

    provider: str
    checked_at: datetime
    devices: list[Device] = field(default_factory=list)
    # 上游整体异常（如云端不可达、token 失效），此时设备状态不可信
    error: Optional[str] = None
    # 附加数据（档案匹配报告等）
    raw: dict = field(default_factory=dict)

    @property
    def total(self) -> int:
        return len(self.devices)

    @property
    def online_count(self) -> int:
        return sum(1 for d in self.devices if d.state == DeviceState.ONLINE)

    @property
    def offline_devices(self) -> list[Device]:
        return [d for d in self.devices if d.state == DeviceState.OFFLINE]

    @property
    def offline_ratio(self) -> float:
        return len(self.offline_devices) / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class Event:
    """检测判定后产生的事件，供通知与报告使用"""

    kind: str  # device_offline | device_recovered | cloud_degraded | cloud_recovered | provider_error | provider_recovered | heartbeat
    title: str
    message: str
    detail: dict = field(default_factory=dict)
    ts: datetime = field(default_factory=datetime.now)


@dataclass
class ProviderSpec:
    """数据源元数据"""
    name: str
    description: str
    need_login: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


# 事件类型的中文名：页面与推送文案共用，未知类型原样显示
EVENT_LABELS = {
    "device_offline": "设备离线",
    "device_recovered": "设备恢复",
    "offline_digest": "离线汇总",
    "cloud_degraded": "云端异常",
    "cloud_recovered": "云端恢复",
    "provider_error": "数据源故障",
    "provider_recovered": "数据源恢复",
    "heartbeat": "心跳",
    "auth_expiring": "登录到期",
    "consumable_low": "耗材不足",
}


def event_label(kind: str) -> str:
    return EVENT_LABELS.get(str(kind or ""), str(kind or ""))


@dataclass
class Consumable:
    """一项耗材/电池的剩余状况

    字段对应米家 /v2/home/standard_consumable_items 的 details：
    value 是剩余百分比字符串，state 是 1充足/2未知/3不足/4耗尽，
    left_time 是剩余小时数。type_name 目前只有 "battery" 一种取值。
    """

    did: str
    device: str
    name: str
    percent: Optional[int] = None
    left_days: Optional[float] = None
    state: int = 0
    is_battery: bool = False
    online: bool = True
    room: str = ""

    @property
    def depleted(self) -> bool:
        return self.state == 4

    @property
    def low(self) -> bool:
        return self.state == 3

    def describe(self) -> str:
        """一行人类可读描述，用于推送正文"""
        if self.depleted:
            status = "已耗尽"
        elif self.low:
            status = "已不足"
        elif self.percent is not None:
            status = f"剩余 {self.percent}%"
        else:
            status = "状态未知"
        if self.left_days is not None and 0 <= self.left_days < 999:
            left = "不足 1 天" if self.left_days < 1 else f"约 {int(self.left_days)} 天"
            status += f"（{left}）"
        return f"{self.device} · {self.name}：{status}"
