"""检测周期：把 config.yaml / Web 的配置变成调度器触发器与展示文案。

独立成模块，是因为启动（main）和 Web 保存后热更新（app_context）都要用，
放在 main 里会形成 app_context → main → app_context 的循环导入。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

log = logging.getLogger(__name__)

DEFAULT_CRON = "*/5 * * * *"


def humanize_period(seconds: Optional[float]) -> str:
    """把检测周期换算成人话：300 → "每 5 分钟"。

    概览页原来直接显示 "cron */5 * * * *"，不熟 cron 的人读不出来；
    原始表达式仍保留在卡片第二行，方便对照 config.yaml。
    """
    if not seconds or seconds <= 0:
        return ""
    total = int(round(seconds))
    if total % 86400 == 0:
        days = total // 86400
        return "每天" if days == 1 else f"每 {days} 天"
    if total % 3600 == 0:
        hours = total // 3600
        return "每小时" if hours == 1 else f"每 {hours} 小时"
    if total % 60 == 0:
        minutes = total // 60
        return "每分钟" if minutes == 1 else f"每 {minutes} 分钟"
    return f"每 {total} 秒"


def build_check_trigger(det: dict) -> tuple:
    """按配置构造检测触发器，返回 (trigger, 原始表达式描述)。

    interval_minutes > 0 时按固定间隔跑，否则用 cron；两者都写时以间隔为准，
    并打日志说明——否则"改了 cron 没反应"会被当成 bug 查半天。
    """
    tz = det.get("timezone", "Asia/Shanghai")
    try:
        interval = int(det.get("interval_minutes") or 0)
    except (TypeError, ValueError):
        interval = 0
    cron = det.get("cron", DEFAULT_CRON)
    if interval > 0:
        if cron:
            log.info("检测周期使用 interval_minutes=%d，忽略 cron=%r", interval, cron)
        return IntervalTrigger(minutes=interval, timezone=tz), f"interval_minutes={interval}"
    try:
        return CronTrigger.from_crontab(cron, timezone=tz), f"cron {cron}"
    except ValueError as exc:
        log.error("cron 表达式无效：%s（%s），使用默认周期", cron, exc)
        return (
            CronTrigger.from_crontab(DEFAULT_CRON, timezone=tz),
            f"cron {DEFAULT_CRON}（回退）",
        )


def schedule_summary(trigger, tz: str, raw: str) -> tuple[Optional[float], str]:
    """采样接下来几次触发，返回 (周期秒, 展示文案)。

    文案按真实触发间隔算，而不是照抄 cron；周期不固定时（例如只在白天跑）
    直接显示原始表达式——"每 5 分钟"在夜里不成立，会误导人。
    """
    try:
        from zoneinfo import ZoneInfo

        tzinfo = ZoneInfo(str(tz))
        fires = []
        nxt = trigger.get_next_fire_time(None, datetime.now(tzinfo))
        while nxt is not None and len(fires) < 5:
            fires.append(nxt)
            nxt = trigger.get_next_fire_time(nxt, nxt)
        gaps = [int(round((b - a).total_seconds())) for a, b in zip(fires, fires[1:])]
    except Exception as exc:
        log.warning("无法推算检测周期，健康检查将使用默认阈值：%s", exc)
        return None, raw
    if not gaps:
        return None, raw
    period = gaps[0]
    if len(set(gaps)) == 1:
        return period, humanize_period(period) or raw
    return period, raw
