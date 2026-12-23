"""推送门控：一键总开关、屏蔽时段、耗材阈值报告

所有待推送的报告（检测事件、耗材阈值报告）统一经过这里再决定是否发出：
- 总开关关闭：一律丢弃，不排队、不补推；重新开启时清空状态从头记录。
- 屏蔽时段：报告暂存 push_reports，时段结束后同一设备只取最新一条推送。
- 耗材阈值报告：有其他报告时把阈值信息携带在报告中一起推送；
  仅有单独的阈值报告时按界面设定的时间推送一次。
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Optional

from .models import Event

log = logging.getLogger(__name__)

DEFAULT_THRESHOLD_REPORT_TIME = "09:00"
DEFAULT_CONSUMABLE_THRESHOLD = 20


def parse_hhmm(value, default: Optional[time] = None) -> Optional[time]:
    """解析 HH:MM；空值或非法值返回 default"""
    text = str(value or "").strip()
    if not text:
        return default
    try:
        raw_h, raw_m = text.split(":", 1)
        hour, minute = int(raw_h), int(raw_m)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return default
        return time(hour, minute)
    except (ValueError, TypeError):
        return default


def format_hhmm(value) -> str:
    parsed = parse_hhmm(value)
    return parsed.strftime("%H:%M") if parsed else ""


def in_quiet_window(now: datetime, start, end) -> bool:
    """是否处于屏蔽时段；起点或终点缺失/相同时视为未启用。支持跨天（22:00~07:00）。"""
    s, e = parse_hhmm(start), parse_hhmm(end)
    if s is None or e is None or s == e:
        return False
    t = now.time().replace(second=0, microsecond=0)
    if s < e:
        return s <= t < e
    return t >= s or t < e


def consumable_key(item) -> str:
    """耗材的稳定标识：设备 did + 耗材名"""
    return f"{item.did}|{item.name}"


@dataclass
class PushReport:
    """一条可推送的报告（检测事件或耗材阈值报告）"""

    device_key: str
    kind: str
    title: str
    message: str
    detail: dict = field(default_factory=dict)
    report_type: str = "event"  # event | threshold
    event_id: Optional[int] = None
    created_at: Optional[datetime] = None

    @classmethod
    def from_event(cls, event: Event, event_id: Optional[int] = None) -> "PushReport":
        detail = dict(event.detail or {})
        key = detail.get("key") or detail.get("did") or ""
        if not key:
            key = f"system:{event.kind}"
        return cls(
            device_key=str(key), kind=event.kind, title=event.title,
            message=event.message, detail=detail, event_id=event_id,
        )

    def to_event(self) -> Event:
        return Event(kind=self.kind, title=self.title, message=self.message,
                     detail=dict(self.detail), ts=self.created_at or datetime.now())


class PushGate:
    def __init__(self, runtime, storage):
        self.runtime = runtime
        self.storage = storage
        self._lock = threading.Lock()

    def settings(self) -> dict:
        rt = self.runtime.read(
            "notify.push.enabled",
            "notify.push.quiet_start",
            "notify.push.quiet_end",
            "notify.push.threshold_report_time",
        )
        return {
            "enabled": bool(rt.get("notify.push.enabled", True)),
            "quiet_start": format_hhmm(rt.get("notify.push.quiet_start", "")),
            "quiet_end": format_hhmm(rt.get("notify.push.quiet_end", "")),
            "threshold_report_time": format_hhmm(
                rt.get("notify.push.threshold_report_time") or DEFAULT_THRESHOLD_REPORT_TIME
            ),
        }

    @property
    def enabled(self) -> bool:
        return self.settings()["enabled"]

    def in_quiet(self, now: Optional[datetime] = None) -> bool:
        st = self.settings()
        return in_quiet_window(now or datetime.now(), st["quiet_start"], st["quiet_end"])

    def set_enabled(self, enabled: bool) -> None:
        """切换总开关：关闭即丢弃全部待推报告；重新开启回到初始状态，不补推。"""
        enabled = bool(enabled)
        with self._lock:
            old = bool(self.runtime.read("notify.push.enabled").get(
                "notify.push.enabled", True))
            if enabled and not old:
                self.storage.reset_push_state()
                log.info("推送总开关已重新开启：状态已重置，不补推关闭期间的报告")
            elif not enabled and old:
                self.storage.clear_push_reports()
                self.storage.mark_events_discarded()
                log.info("推送总开关已关闭：所有报告一律丢弃")
            self.runtime.set("push_enabled", enabled)

    def submit(self, reports: list[PushReport], *, notifiers=None,
               notify: bool = True, standalone_due: bool = False,
               now: Optional[datetime] = None) -> list[Event]:
        """提交本轮报告，返回实际推送出去的事件列表。"""
        if not notify or not reports:
            return []
        now = now or datetime.now()
        with self._lock:
            st = self.settings()
            if not st["enabled"]:
                for r in reports:
                    if r.event_id:
                        self.storage.mark_event_discarded(int(r.event_id))
                    for cid in r.detail.get("covered_event_ids") or []:
                        self.storage.mark_event_discarded(int(cid))
                return []
            for r in reports:
                self.storage.enqueue_push_report(
                    r.device_key, r.kind, r.title, r.message, r.detail,
                    r.report_type, r.event_id, now,
                )
            return self._flush_locked(st, notifiers, standalone_due, now)

    def flush(self, *, now: Optional[datetime] = None, notifiers=None,
              standalone_due: bool = False) -> list[Event]:
        """主动尝试推送队列（屏蔽时段内不会推送）。"""
        with self._lock:
            return self._flush_locked(self.settings(), notifiers,
                                      standalone_due, now or datetime.now())

    def tick(self, *, now: Optional[datetime] = None, notifiers=None) -> list[Event]:
        """定时任务每分钟调用：屏蔽时段结束后冲刷队列，到点时推独立阈值报告。"""
        now = now or datetime.now()
        with self._lock:
            st = self.settings()
            if not st["enabled"]:
                # 关闭期间不应该残留任何队列
                self.storage.clear_push_reports()
                return []
            if in_quiet_window(now, st["quiet_start"], st["quiet_end"]):
                return []
            due_time = parse_hhmm(st["threshold_report_time"])
            due = due_time is None or now.time().replace(microsecond=0) >= due_time
            return self._flush_locked(st, notifiers, due, now)

    def _flush_locked(self, st: dict, notifiers, standalone_due: bool,
                      now: datetime) -> list[Event]:
        if in_quiet_window(now, st["quiet_start"], st["quiet_end"]):
            return []
        rows = self.storage.pending_push_reports()
        if not rows:
            return []
        if notifiers is None:
            from .notifiers import build_notifiers
            notifiers = build_notifiers(self.runtime.snapshot())
        thresholds = [r for r in rows if r["report_type"] == "threshold"]
        normals = [r for r in rows if r["report_type"] != "threshold"]
        sent: list[Event] = []

        if normals:
            # 屏蔽时段结束后，同一设备多份报告只取最新一条
            latest: dict[str, dict] = {}
            for r in normals:
                key = str(r["device_key"])
                if key not in latest or int(r["id"]) > int(latest[key]["id"]):
                    latest[key] = r
            chosen = sorted(latest.values(), key=lambda r: int(r["id"]))
            threshold_lines = [str(r["message"]) for r in thresholds]
            for idx, r in enumerate(chosen):
                ev = self._row_to_event(r)
                if idx == 0 and threshold_lines:
                    # 有其他报告时，阈值信息携带在报告中一并推送
                    ev.message = ev.message + "；" + "；".join(threshold_lines)
                    ev.detail["consumable_thresholds"] = threshold_lines
                if self._send(ev, notifiers):
                    for eid in self._event_ids(r):
                        self.storage.mark_event_notified(eid)
                    sent.append(ev)
            for r in rows:
                self.storage.delete_push_report(int(r["id"]))
            return sent

        if thresholds and standalone_due:
            # 仅有单独的阈值报告：按设定时间推送一次
            lines = [str(r["message"]) for r in thresholds]
            if len(thresholds) == 1:
                ev = self._row_to_event(thresholds[0])
            else:
                ev = Event(
                    kind="consumable_threshold",
                    title=f"{len(thresholds)} 项耗材达到提醒阈值",
                    message="；".join(lines) + "。可在界面调整各项耗材的阈值。",
                    detail={"consumable_thresholds": lines},
                )
            if self._send(ev, notifiers):
                for r in thresholds:
                    for eid in self._event_ids(r):
                        self.storage.mark_event_notified(eid)
                sent.append(ev)
            for r in thresholds:
                self.storage.delete_push_report(int(r["id"]))
        return sent

    @staticmethod
    def _event_ids(row: dict) -> list[int]:
        ids: list[int] = []
        if row.get("event_id"):
            ids.append(int(row["event_id"]))
        try:
            detail = json.loads(row.get("detail") or "{}")
        except (ValueError, TypeError):
            detail = {}
        if isinstance(detail, dict):
            for cid in detail.get("covered_event_ids") or []:
                try:
                    ids.append(int(cid))
                except (ValueError, TypeError):
                    continue
        return ids

    @staticmethod
    def _row_to_event(row: dict) -> Event:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        try:
            ts = datetime.fromisoformat(str(row["created_at"]))
        except (ValueError, TypeError):
            ts = datetime.now()
        return Event(kind=str(row["kind"]), title=str(row["title"]),
                     message=str(row["message"]), detail=detail, ts=ts)

    @staticmethod
    def _send(event: Event, notifiers) -> bool:
        for notifier in notifiers:
            if notifier.should_send(event) and notifier.send(event):
                return True
        return False
