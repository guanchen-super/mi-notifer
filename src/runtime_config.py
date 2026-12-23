"""运行时配置：Web 页面写入 settings 表，覆盖 YAML/环境变量，热生效"""
from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from .storage import Storage

# 可被 Web 覆盖的设置项及类型
OVERRIDABLE: dict[str, tuple[str, type]] = {
    "provider": ("provider.active", str),
    "bark_enabled": ("notify.bark.enabled", bool),
    "bark_server": ("notify.bark.server", str),
    "bark_key": ("notify.bark.key", str),
    "bark_group": ("notify.bark.group", str),
    "ha_notify_enabled": ("notify.home_assistant.enabled", bool),
    "ha_notify_service": ("notify.home_assistant.service", str),
    "deadman_url": ("notify.deadman.url", str),
    "show_lan_ip": ("ui.show_lan_ip", bool),
    "offline_threshold": ("detection.offline_threshold", int),
    "recovery_cooldown_minutes": ("detection.recovery_cooldown_minutes", int),
    "suppress_gateway_children": ("detection.suppress_gateway_children", bool),
    "cloud_failure_ratio": ("detection.cloud_failure_ratio", float),
    "cloud_failure_min_devices": ("detection.cloud_failure_min_devices", int),
    "heartbeat_enabled": ("heartbeat.enabled", bool),
    "heartbeat_hours": ("heartbeat.interval_hours", float),
    "check_interval_minutes": ("detection.interval_minutes", int),
    "consumable_enabled": ("notify.consumable.enabled", bool),
    "consumable_threshold": ("notify.consumable.threshold", int),
    "push_enabled": ("notify.push.enabled", bool),
    "push_quiet_start": ("notify.push.quiet_start", str),
    "push_quiet_end": ("notify.push.quiet_end", str),
    "threshold_report_time": ("notify.push.threshold_report_time", str),
    "ha_url": ("provider.home_assistant.url", str),
    "ha_token": ("provider.home_assistant.token", str),
    "mijia_auth_file": ("provider.mijia_cloud.auth_file", str),
}


def _get(cfg: dict, path: str) -> Any:
    node: Any = cfg
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(path)
        node = node[part]
    return node


def _set(cfg: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    node = cfg
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


class RuntimeConfig:
    """每次读取时合并 settings 表，实现配置热生效"""

    def __init__(self, base: dict, storage: Storage):
        self.base = base
        self.storage = storage

    def snapshot(self) -> dict:
        cfg = deepcopy(self.base)
        stored = self.storage.all_settings()
        for key, (path, target) in OVERRIDABLE.items():
            if key not in stored:
                continue
            raw = stored[key]
            try:
                value = json.loads(raw)
            except (ValueError, TypeError):
                value = raw
            if target is bool and isinstance(value, str):
                value = value.lower() in ("1", "true", "yes", "on")
            else:
                try:
                    value = target(value)
                except (ValueError, TypeError):
                    continue
            _set(cfg, path, value)
        return cfg

    def get(self, path: str, default: Any = None) -> Any:
        try:
            return _get(self.snapshot(), path)
        except KeyError:
            return default

    def read(self, *paths: str) -> dict[str, Any]:
        """一次 snapshot 读多个配置项，返回 {path: value}（不存在的键不出现在结果里）

        get() 每次都完整重建配置（全表读 settings + deepcopy 基础配置），
        调用方连着读七八项时开销是叠加的；批量读只需要一次。
        """
        if not paths:
            return {}
        cfg = self.snapshot()
        out: dict[str, Any] = {}
        for path in paths:
            try:
                out[path] = _get(cfg, path)
            except KeyError:
                continue
        return out

    def set(self, key: str, value: Any) -> None:
        if key not in OVERRIDABLE:
            raise KeyError(f"不可覆盖的设置项：{key}")
        self.storage.set_setting(key, json.dumps(value, ensure_ascii=False))

    def clear(self, key: str) -> None:
        """删除 Web 覆盖值，让该项回到 config.yaml / 环境变量"""
        if key not in OVERRIDABLE:
            raise KeyError(f"不可覆盖的设置项：{key}")
        self.storage.delete_setting(key)

    def active_provider(self) -> str:
        return str(self.get("provider.active", "mijia_cloud"))
