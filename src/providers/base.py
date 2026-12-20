"""数据源抽象基类"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import CheckResult, Consumable, ProviderSpec


class DeviceProvider(ABC):
    """统一的数据源接口；切换数据源只需更换实现，上层检测逻辑不变"""

    spec: ProviderSpec

    @abstractmethod
    def fetch(self) -> CheckResult:
        """拉取当前所有设备状态。上游异常时应返回带 error 的 CheckResult，而不是抛异常"""

    def login(self) -> bool:
        """需要交互式登录的数据源实现此方法；返回是否执行了登录"""
        return False

    def fetch_consumables(self) -> list[Consumable]:
        """拉取耗材/电池剩余状况。

        非必需能力：不支持的数据源返回空列表即可，上层只在数据源声明支持时调用。
        """
        return []
