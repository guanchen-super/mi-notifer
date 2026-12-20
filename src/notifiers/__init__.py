"""通知渠道包"""
from .base import Notifier
from .bark import BarkNotifier
from .home_assistant import HomeAssistantNotifier


def build_notifiers(cfg: dict) -> list[Notifier]:
    """通知渠道工厂。后续新增渠道只需在此注册。

    Bark 是主通道，HA 通知是备用通道：两者都发，任一成功即视为已送达。
    HA 通知复用数据源里配置的地址与令牌，避免再让用户填一遍。
    """
    notifiers: list[Notifier] = []
    notify = cfg.get("notify") or {}
    bark_cfg = notify.get("bark")
    if bark_cfg:
        notifiers.append(BarkNotifier(bark_cfg))
    ha_cfg = notify.get("home_assistant")
    if ha_cfg:
        provider_cfg = (cfg.get("provider") or {}).get("home_assistant") or {}
        notifiers.append(HomeAssistantNotifier(ha_cfg, provider_cfg))
    return notifiers
