"""通知渠道包"""
from .base import Notifier
from .bark import BarkNotifier


def build_notifiers(cfg: dict) -> list[Notifier]:
    """通知渠道工厂。后续新增渠道只需在此注册。"""
    notifiers: list[Notifier] = []
    bark_cfg = cfg.get("notify", {}).get("bark")
    if bark_cfg:
        notifiers.append(BarkNotifier(bark_cfg))
    return notifiers
