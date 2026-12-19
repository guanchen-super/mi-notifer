"""检测周期：interval_minutes 与 cron 的优先级、坏值回退。"""
from __future__ import annotations

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.main import build_check_trigger


def test_interval_takes_precedence_over_cron():
    trigger, text = build_check_trigger(
        {"interval_minutes": 10, "cron": "*/5 * * * *", "timezone": "UTC"})
    assert isinstance(trigger, IntervalTrigger)
    assert trigger.interval.total_seconds() == 600
    assert text == "每 10 分钟"


def test_cron_used_when_interval_is_zero():
    trigger, text = build_check_trigger(
        {"interval_minutes": 0, "cron": "*/5 * * * *", "timezone": "UTC"})
    assert isinstance(trigger, CronTrigger)
    assert "*/5 * * * *" in text


def test_garbage_interval_falls_back_to_cron():
    trigger, _ = build_check_trigger(
        {"interval_minutes": "abc", "cron": "0 * * * *", "timezone": "UTC"})
    assert isinstance(trigger, CronTrigger)


def test_invalid_cron_falls_back_to_default():
    trigger, text = build_check_trigger({"cron": "not a cron", "timezone": "UTC"})
    assert isinstance(trigger, CronTrigger)
    assert "回退" in text


def test_missing_keys_use_defaults():
    trigger, text = build_check_trigger({})
    assert isinstance(trigger, CronTrigger)
    assert "*/5" in text
