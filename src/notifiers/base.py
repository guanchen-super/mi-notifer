"""通知渠道抽象基类"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Event


class Notifier(ABC):
    name: str = "base"

    @abstractmethod
    def send(self, event: Event) -> bool:
        """推送一条事件，返回是否成功"""

    def should_send(self, event: Event) -> bool:
        """默认全部推送；子类可覆盖做分级过滤"""
        return True
