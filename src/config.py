"""配置加载：YAML + 环境变量覆盖"""
from __future__ import annotations

import logging
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "config.yaml"

# 环境变量 -> 配置键路径
ENV_MAP: dict[str, tuple[str, type]] = {
    "PROVIDER": ("provider.active", str),
    "MIJIA_AUTH_FILE": ("provider.mijia_cloud.auth_file", str),
    "MIJIA_INCLUDE_SHARED": ("provider.mijia_cloud.include_shared", bool),
    "HA_URL": ("provider.home_assistant.url", str),
    "HA_TOKEN": ("provider.home_assistant.token", str),
    # 默认 compose 不挂载 config.yaml，没有这个环境变量，聚合方式在容器里改不了
    "HA_AGGREGATION": ("provider.home_assistant.aggregation", str),
    "CHECK_CRON": ("detection.cron", str),
    "CHECK_INTERVAL_MINUTES": ("detection.interval_minutes", int),
    "TZ": ("detection.timezone", str),
    "OFFLINE_THRESHOLD": ("detection.offline_threshold", int),
    "RECOVERY_COOLDOWN_MINUTES": ("detection.recovery_cooldown_minutes", int),
    "SUPPRESS_GATEWAY_CHILDREN": ("detection.suppress_gateway_children", bool),
    "CLOUD_FAILURE_RATIO": ("detection.cloud_failure_ratio", float),
    "CLOUD_FAILURE_MIN_DEVICES": ("detection.cloud_failure_min_devices", int),
    "HEARTBEAT_ENABLED": ("heartbeat.enabled", bool),
    "HEARTBEAT_HOURS": ("heartbeat.interval_hours", float),
    "REPORT_DIR": ("report.dir", str),
    "DB_PATH": ("report.db_path", str),
    "RETENTION_DAYS": ("report.retention_days", int),
    "BARK_ENABLED": ("notify.bark.enabled", bool),
    "BARK_SERVER": ("notify.bark.server", str),
    "BARK_KEY": ("notify.bark.key", str),
    "BARK_GROUP": ("notify.bark.group", str),
    "HA_NOTIFY_ENABLED": ("notify.home_assistant.enabled", bool),
    "HA_NOTIFY_SERVICE": ("notify.home_assistant.service", str),
    "DEADMAN_URL": ("notify.deadman.url", str),
    "CONSUMABLE_ENABLED": ("notify.consumable.enabled", bool),
    "CONSUMABLE_THRESHOLD": ("notify.consumable.threshold", int),
    "LOG_LEVEL": ("log_level", str),
}

TRUE_VALUES = {"1", "true", "yes", "on", "y"}

# 设备聚合方式：白名单，非法值一律回退到保守的 all_unavailable。
# 早先实现只判断 startswith("all")，任意字符串会静默变成激进的 any 模式。
AGGREGATION_ALL = "all_unavailable"
AGGREGATION_ANY = "any_unavailable"
AGGREGATION_ALIASES = {
    "all": AGGREGATION_ALL, AGGREGATION_ALL: AGGREGATION_ALL,
    "any": AGGREGATION_ANY, AGGREGATION_ANY: AGGREGATION_ANY,
}


def normalize_aggregation(value) -> str:
    """把各种写法归一化为合法值；无法识别时回退到保守模式"""
    key = str(value or "").strip().lower()
    return AGGREGATION_ALIASES.get(key, AGGREGATION_ALL)


def valid_aggregation(value) -> bool:
    return str(value or "").strip().lower() in AGGREGATION_ALIASES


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


def _cast(value: str, target: type) -> Any:
    if target is bool:
        return value.lower() in TRUE_VALUES
    return target(value)


def load_config(path: str | Path | None = None) -> dict:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        fallback = cfg_path.parent / "config.example.yaml"
        if fallback.exists():
            cfg_path = fallback
        else:
            raise FileNotFoundError(f"配置文件不存在：{cfg_path}")
    if cfg_path.is_dir():
        # 宿主机上漏建 config.yaml 时，Docker 会把 bind mount 建成同名目录。
        # 直接 open() 只会得到 IsADirectoryError，很难从堆栈看出是挂载问题。
        raise RuntimeError(
            f"配置路径是目录而不是文件：{cfg_path}。"
            "如果是容器里的 bind mount，请先在宿主机创建同名文件，"
            "或注释掉 docker-compose.yml 里那行挂载。"
        )
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    for env, (key, target) in ENV_MAP.items():
        if env in os.environ:
            try:
                _set(cfg, key, _cast(os.environ[env], target))
            except (ValueError, TypeError):
                # 坏值（如 OFFLINE_THRESHOLD=abc）不应让进程启动即崩
                log.warning("环境变量 %s=%r 无法转换为 %s，已忽略并使用配置文件值",
                            env, os.environ[env], target.__name__)

    ha = cfg.get("provider", {}).get("home_assistant", {})
    if "aggregation" in ha and not valid_aggregation(ha["aggregation"]):
        log.warning("HA_AGGREGATION=%r 无法识别，已回退到 %s",
                    ha["aggregation"], AGGREGATION_ALL)
    ha["aggregation"] = normalize_aggregation(ha.get("aggregation"))
    return cfg


def validate(cfg: dict) -> list[str]:
    """返回配置错误列表"""
    errors: list[str] = []
    active = _safe_get(cfg, "provider.active")
    if active not in ("mijia_cloud", "home_assistant"):
        errors.append(f"provider.active 必须是 mijia_cloud 或 home_assistant，当前为 {active!r}")
    if active == "mijia_cloud" and not _safe_get(cfg, "provider.mijia_cloud.auth_file"):
        errors.append("provider.mijia_cloud.auth_file 不能为空")
    if active == "home_assistant":
        if not _safe_get(cfg, "provider.home_assistant.url"):
            errors.append("provider.home_assistant.url 不能为空")
        if not _safe_get(cfg, "provider.home_assistant.token"):
            errors.append("provider.home_assistant.token 不能为空，请用 HA_TOKEN 环境变量提供")
    threshold = _safe_get(cfg, "detection.offline_threshold", 1)
    if not isinstance(threshold, int) or threshold < 1:
        errors.append("detection.offline_threshold 必须是不小于 1 的整数")
    ratio = _safe_get(cfg, "detection.cloud_failure_ratio", 1)
    if not isinstance(ratio, (int, float)) or not 0 < ratio <= 1:
        errors.append("detection.cloud_failure_ratio 必须在 (0, 1] 区间")
    interval = _safe_get(cfg, "detection.interval_minutes", 0)
    if not isinstance(interval, int) or not 0 <= interval <= 1440:
        errors.append("detection.interval_minutes 必须是 0~1440 的整数（0 表示用 cron）")
    agg = _safe_get(cfg, "provider.home_assistant.aggregation", AGGREGATION_ALL)
    if not valid_aggregation(agg):
        errors.append(
            f"provider.home_assistant.aggregation 必须是 "
            f"{AGGREGATION_ALL} 或 {AGGREGATION_ANY}，当前为 {agg!r}"
        )
    if _safe_get(cfg, "notify.bark.enabled"):
        # 格式校验与 Web 保存、启动日志共用同一套规则，避免三处各写一份正则后漂移。
        # 函数内导入：bark.py 依赖 models，顶层导入会把配置层和通知层绑死。
        from .notifiers.bark import validate_bark_key

        problem = validate_bark_key(str(_safe_get(cfg, "notify.bark.key", "") or ""))
        if problem:
            errors.append(problem)
    c_threshold = _safe_get(cfg, "notify.consumable.threshold", 20)
    if not isinstance(c_threshold, int) or not 1 <= c_threshold <= 100:
        errors.append("notify.consumable.threshold 必须是 1~100 的整数（剩余百分比）")
    return errors


def _safe_get(cfg: dict, path: str, default: Any = None) -> Any:
    try:
        return _get(cfg, path)
    except (KeyError, TypeError):
        return default


def public_config(cfg: dict) -> dict:
    """去掉敏感信息，用于 --check 输出"""
    out = deepcopy(cfg)
    ha = out.get("provider", {}).get("home_assistant", {})
    if ha.get("token"):
        ha["token"] = "***"
    bark = out.get("notify", {}).get("bark", {})
    if bark.get("key"):
        bark["key"] = "***"
    return out
