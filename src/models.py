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
