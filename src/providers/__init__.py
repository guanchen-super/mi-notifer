"""数据源包"""
from .base import DeviceProvider
from .home_assistant import HomeAssistantProvider
from .mijia_cloud import MijiaCloudProvider


def build_provider(cfg: dict) -> DeviceProvider:
    """工厂：根据 provider.active 返回对应实现"""
    active = cfg["provider"]["active"]
    if active == "mijia_cloud":
        return MijiaCloudProvider(cfg["provider"]["mijia_cloud"])
    if active == "home_assistant":
        return HomeAssistantProvider(cfg["provider"]["home_assistant"])
    raise ValueError(f"未知数据源：{active}")


__all__ = [
    "DeviceProvider",
    "MijiaCloudProvider",
    "HomeAssistantProvider",
    "build_provider",
]
