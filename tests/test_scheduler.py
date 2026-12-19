"""检测周期：interval_minutes 与 cron 的优先级、坏值回退。"""
from __future__ import annotations

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.schedule import build_check_trigger, humanize_period, schedule_summary


def test_interval_takes_precedence_over_cron():
    trigger, text = build_check_trigger(
        {"interval_minutes": 10, "cron": "*/5 * * * *", "timezone": "UTC"})
    assert isinstance(trigger, IntervalTrigger)
    assert trigger.interval.total_seconds() == 600
    assert text == "interval_minutes=10"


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


def test_humanize_period():
    assert humanize_period(300) == "每 5 分钟"
    assert humanize_period(60) == "每分钟"
    assert humanize_period(3600) == "每小时"
    assert humanize_period(7200) == "每 2 小时"
    assert humanize_period(86400) == "每天"
    assert humanize_period(90) == "每 90 秒"
    assert humanize_period(None) == ""
    assert humanize_period(0) == ""


def test_schedule_summary_for_uniform_cron():
    trigger = CronTrigger.from_crontab("*/5 * * * *", timezone="UTC")
    period, text = schedule_summary(trigger, "UTC", "cron */5 * * * *")
    assert period == 300
    assert text == "每 5 分钟"


def test_schedule_summary_for_daily_cron():
    trigger = CronTrigger.from_crontab("0 9 * * *", timezone="UTC")
    period, text = schedule_summary(trigger, "UTC", "cron 0 9 * * *")
    assert period == 86400
    assert text == "每天"


def test_schedule_summary_keeps_raw_for_irregular_cron():
    # 每月 1 号：间隔 28~31 天不等，不能说"每 N 天"
    raw = "cron 0 9 1 * *"
    trigger = CronTrigger.from_crontab("0 9 1 * *", timezone="UTC")
    _, text = schedule_summary(trigger, "UTC", raw)
    assert text == raw


def test_schedule_summary_for_interval_trigger():
    trigger = IntervalTrigger(minutes=10)
    period, text = schedule_summary(trigger, "UTC", "interval_minutes=10")
    assert period == 600
    assert text == "每 10 分钟"
