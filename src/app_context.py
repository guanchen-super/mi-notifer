"""应用上下文：调度器与 Web 层共享的运行时状态"""
from __future__ import annotations

import copy
import hashlib
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import config as cfgmod
from .detector import Detector
from .login_service import LoginService
from .models import CheckResult, Consumable, Event
from .notifiers import build_notifiers
from .profiles import ProfileResolver
from .push_gate import (
    DEFAULT_CONSUMABLE_THRESHOLD,
    DEFAULT_THRESHOLD_REPORT_TIME,
    PushGate,
    PushReport,
    consumable_key,
    format_hhmm,
    parse_hhmm,
)
from .reporter import Reporter
from .runtime_config import RuntimeConfig
from .storage import Storage

log = logging.getLogger(__name__)


class CheckBusy(RuntimeError):
    """已有检测在跑（调度器与手动检测撞车）"""


class CheckThrottled(RuntimeError):
    """手动检测过于频繁"""


class AppContext:
    # 手动检测的最小间隔：米家云有频控，连点会触发限流甚至影响 token
    MANUAL_CHECK_MIN_SECONDS = 30
    # 同一轮达到阈值的离线设备达到该数量时，合并成一条摘要推送
    OFFLINE_DIGEST_MIN = 3

    def __init__(self, config_path: str | None = None, base_cfg: dict | None = None):
        # 支持复用 main 已加载的配置，避免重复读盘；不传则自行加载
        self.base_cfg = base_cfg if base_cfg is not None else cfgmod.load_config(config_path)
        self.storage = Storage(
            self.base_cfg["report"]["db_path"],
            int(self.base_cfg["report"].get("retention_days", 0)),
        )
        self.runtime = RuntimeConfig(self.base_cfg, self.storage)
        self.detector = Detector(self.runtime.snapshot(), self.storage)
        self.detector.set_runtime(self.runtime)
        self.reporter = Reporter(self.runtime.snapshot(), self.storage)
        self.resolver = ProfileResolver(self.storage)
        self.push_gate = PushGate(self.runtime, self.storage)

        self._cfg_path = config_path
        self._lock = threading.Lock()
        self._last_result: Optional[CheckResult] = None
        self._last_events: list[Event] = []
        self._last_report = ""
        self._check_running = False
        self._devices_cache: list = []
        self._devices_cache_at: Optional[datetime] = None
        self._consumables_cache: list = []
        self._consumables_at: Optional[datetime] = None
        self._last_prune_at: Optional[datetime] = None
        self._last_manual_at: Optional[datetime] = None
        self.started_at = datetime.now()
        # 检测周期（秒），由 main.start_scheduler 按 cron 算好后写入；
        # /healthz 用它判断"多久没检测就算调度器卡死"。
        self.expected_period_seconds: Optional[float] = None
        # 人类可读的周期描述（"每 5 分钟"）与原始表达式（"cron */5 * * * *"），概览页展示用
        self.schedule_text: str = ""
        self.schedule_raw: str = ""
        # 调度器实例由 main.start_scheduler 注入，Web 改周期时热替换任务
        self.scheduler: Any = None

        self.login_service = self._make_login_service()

    def _make_login_service(self) -> LoginService:
        return LoginService(str(self.runtime.get("provider.mijia_cloud.auth_file", "/data/auth/mijia.json")))

    def refresh_login_service(self) -> None:
        """仅当认证文件路径变化时才重建。

        原实现每次切数据源都无条件重建，进行中的扫码会话状态直接丢失，
        页面轮询永远停在 idle。
        """
        target = Path(str(self.runtime.get(
            "provider.mijia_cloud.auth_file", "/data/auth/mijia.json"
        ))).expanduser()
        if self.login_service.auth_file != target:
            self.login_service = self._make_login_service()

    def build_provider(self):
        # 每次按当前配置构造，确保数据源切换热生效
        from .providers import build_provider

        return build_provider(self.runtime.snapshot())

    def _precheck_auth(self) -> Optional[CheckResult]:
        """米家云认证缺失/过期时直接给出可操作的错误。

        原实现会先请求云端，失败后只得到"接口不可用"这种模糊错误，
        用户看不出问题出在"要重新扫码"。这里提前拦下，省掉一次必然失败的请求。
        """
        if self.runtime.active_provider() != "mijia_cloud":
            return None
        info = self.login_service.token_info()
        if not info.get("has_token"):
            message = "米家云认证文件无法读取，请到后台「扫码登录」重新扫码"
            if not info.get("error"):
                message = "米家云尚未登录：请到后台「扫码登录」用米家 App 扫码"
            return CheckResult(provider="mijia_cloud", checked_at=datetime.now(), error=message)
        days = info.get("days_left")
        if days is not None and days <= 0:
            return CheckResult(
                provider="mijia_cloud", checked_at=datetime.now(),
                error="米家云认证已过期：请到后台「扫码登录」重新扫码",
            )
        return None

    def _retry_pending(self, notifiers) -> None:
        """重发上一轮没送达的事件（Bark 5xx、手机断网等）。

        原来推送失败就永久丢失：事件只记进库，而库里没有查看入口，
        等于告警丢了用户也无从得知。限定 30 分钟窗口与条数，避免重发旧告警。
        """
        try:
            rows = self.storage.pending_notifications()
        except Exception:
            log.exception("读取待重发事件失败")
            return
        for row in rows:
            event = Event(
                kind=str(row["kind"] or ""),
                title=str(row["title"] or ""),
                message=str(row["message"] or ""),
            )
            for notifier in notifiers:
                if notifier.should_send(event) and notifier.send(event):
                    try:
                        self.storage.mark_event_notified(int(row["id"]))
                    except Exception:
                        log.exception("标记补发成功的事件失败")
                    log.info("已补发此前未送达的事件：%s", event.title)
                    break

    def auto_refresh_token(self) -> None:
        """每日检查米家 token：临期尝试免扫码续期，失败则推送一次提醒。

        米家 token 通常 30 天有效，过期后所有检测都会失败。续期逻辑本身
        已经做了"先校验再落盘"，这里只负责在合适的时候触发它。
        """
        if self.runtime.active_provider() != "mijia_cloud":
            return
        info = self.login_service.token_info()
        days = info.get("days_left")
        if not info.get("has_token") or days is None or days > 7:
            return
        result = self.login_service.refresh_token()
        if result.get("refreshed"):
            log.info("米家 token 自动续期成功，剩余 %s 天", result.get("days_left"))
            return
        log.warning("米家 token 自动续期失败：%s", result.get("message"))
        today = datetime.now().strftime("%Y-%m-%d")
        if self.storage.get_meta("auth_reminded") == today:
            return  # 同一天只提醒一次，避免每次调度都推
        self.storage.set_meta("auth_reminded", today)
        event = Event(
            kind="auth_expiring",
            title="米家登录即将失效",
            message=(
                f"登录凭证剩余 {days} 天，自动续期未成功。"
                "请到后台「扫码登录」页重新扫码，否则到期后所有检测都会失败。"
            ),
        )
        try:
            eid = self.storage.record_event(
                event, notified=0 if self.push_gate.enabled else 2
            )
        except Exception:
            log.exception("认证提醒落库失败")
            eid = None
        self.push_gate.submit(
            [PushReport.from_event(event, eid)],
            notifiers=build_notifiers(self.runtime.snapshot()),
        )

    # 同一天内同一批耗材只提醒一次：meta 里存「日期 + 集合指纹」
    CONSUMABLE_META = "consumable_reminded"

    def check_consumables(self, notify: bool = True, scheduled: bool = False) -> list[Consumable]:
        """低频检查耗材/电池：按每项耗材的阈值生成阈值报告。

        米家这个接口是按家庭遍历的（一个账号几个家庭就是几次请求），
        所以只能低频调用，不能跟着 5 分钟一轮的检测跑。
        scheduled=True 由调度器在界面设定的时间调用；其他报告会携带阈值信息
        一并推送，没有别的报告时只在该时间点推送一次独立阈值报告。
        """
        cfg = self.runtime.snapshot()
        options = ((cfg.get("notify") or {}).get("consumable") or {})
        if not options.get("enabled", True):
            return []
        if self.runtime.active_provider() != "mijia_cloud":
            return []
        default_threshold = int(
            options.get("threshold", DEFAULT_CONSUMABLE_THRESHOLD)
            or DEFAULT_CONSUMABLE_THRESHOLD
        )
        configs = self.consumable_configs()
        try:
            items = self.build_provider().fetch_consumables()
        except Exception:
            # 耗材拉取失败不影响设备离线检测，也不该每天推一条报错
            log.exception("拉取耗材信息失败，本轮跳过")
            return []
        # 已不足/已耗尽的排最前，其余按剩余百分比升序，页面直接照序展示
        items = sorted(
            items,
            key=lambda c: (0 if c.state in (3, 4) else 1,
                           c.percent if c.percent is not None else 999),
        )
        with self._lock:
            self._consumables_cache = list(items)
            self._consumables_at = datetime.now()
        if not items:
            return []

        # 每项耗材单独判断是否达到阈值；state 是米家给的权威判定（3 不足 / 4 耗尽），
        # 百分比只作补充。离线设备的数据可能是很久以前的快照，除已耗尽外不参与告警。
        low: list[Consumable] = []
        lines: list[str] = []
        threshold_reports: list[PushReport] = []
        for c in items:
            key = consumable_key(c)
            conf = configs.get(key)
            enabled = True if conf is None else bool(conf["enabled"])
            threshold = default_threshold if conf is None else int(conf["threshold"])
            in_report = True if conf is None else bool(conf["in_report"])
            if not enabled:
                continue
            if not (c.depleted or (c.online and (
                    c.low or (c.percent is not None and c.percent <= threshold)))):
                continue
            low.append(c)
            line = f"{c.describe()}（提醒阈值 {threshold}%）"
            lines.append(line)
            if in_report:
                threshold_reports.append(PushReport(
                    device_key=f"consumable:{key}", kind="consumable_low",
                    title=line, message=line,
                    detail={"key": key, "did": c.did, "device": c.device,
                            "name": c.name, "percent": c.percent,
                            "threshold": threshold, "in_report": True},
                    report_type="threshold",
                ))
        if not low:
            return []

        signature = hashlib.md5(
            "|".join(sorted(f"{c.did}:{c.name}:{c.percent}" for c in low)).encode()
        ).hexdigest()
        stamp = f"{datetime.now().strftime('%Y-%m-%d')}#{signature}"
        if self.storage.get_meta(self.CONSUMABLE_META) == stamp:
            return low  # 今天已经提醒过同一批，别重复推
        if not notify:
            return low
        self.storage.set_meta(self.CONSUMABLE_META, stamp)

        shown = lines if threshold_reports else [c.describe() for c in low]
        message = "；".join(shown[:8])
        if len(shown) > 8:
            message += f"；另有 {len(shown) - 8} 项"
        event = Event(
            kind="consumable_low",
            title=f"{len(low)} 项耗材需要更换",
            message=message + "。可在米家 App「设备耗材」中查看或重置。",
            detail={"items": [c.describe() for c in low]},
        )
        gate_on = self.push_gate.enabled
        try:
            eid = self.storage.record_event(
                event, notified=0 if (gate_on and threshold_reports) else 2
            )
        except Exception:
            log.exception("耗材提醒落库失败")
            eid = None
        if threshold_reports:
            for r in threshold_reports:
                r.event_id = eid
            due = (not scheduled) or self._threshold_time_due()
            pushed = self.push_gate.submit(
                threshold_reports, notifiers=build_notifiers(cfg),
                notify=notify, standalone_due=due,
            )
            log.info("耗材阈值报告已提交：%d 项，本次推送 %d 条",
                     len(threshold_reports), len(pushed))
        return low

    def _threshold_time_due(self, now: Optional[datetime] = None) -> bool:
        st = self.push_gate.settings()
        due = parse_hhmm(st["threshold_report_time"])
        if due is None:
            return True
        now = now or datetime.now()
        return now.time().replace(microsecond=0) >= due

    def consumables_view(self) -> tuple[list[Consumable], Optional[datetime]]:
        with self._lock:
            return list(self._consumables_cache), self._consumables_at

    def device_room_map(self) -> dict[str, str]:
        """从已缓存的设备列表取 did -> 房间映射，无房间的统一归到「其他」。"""
        with self._lock:
            devices = list(self._devices_cache)
        return {
            d.did: (str(getattr(d, "room", "") or "").strip()
                    or str((d.raw or {}).get("group") or "").strip()
                    or "其他")
            for d in devices
        }

    def consumable_configs(self) -> dict[str, dict]:
        """合并数据库与 config.yaml 中的单项耗材配置（数据库优先）。"""
        cfg = self.runtime.snapshot()
        items = (((cfg.get("notify") or {}).get("consumable") or {}).get("items") or [])
        out: dict[str, dict] = {}
        if isinstance(items, list):
            for row in items:
                if not isinstance(row, dict) or not str(row.get("key") or "").strip():
                    continue
                out[str(row["key"])] = {
                    "key": str(row["key"]),
                    "did": str(row.get("did") or ""),
                    "device": str(row.get("device") or ""),
                    "name": str(row.get("name") or ""),
                    "enabled": 1 if row.get("enabled", True) else 0,
                    "threshold": int(row.get("threshold", 20) or 20),
                    "in_report": 1 if row.get("in_report", True) else 0,
                    "room": str(row.get("room") or ""),
                }
        out.update(self.storage.all_consumable_configs())
        return out

    def sync_config_file(self, keys, *, extra: Optional[dict] = None,
                         consumable_items: Optional[list[dict]] = None) -> str:
        """把 Web 保存的设置同步写回 config.yaml；失败只记日志，不影响数据库生效。"""
        import os

        if os.environ.get("MI_NOTIFIER_NO_CONFIG_WRITEBACK") == "1":
            return ""
        from .config import _set as cfg_set, update_config_file
        from .runtime_config import OVERRIDABLE

        # 密钥类不落明文配置文件，继续只留在数据库 settings 表中
        secrets = {"bark_key", "ha_token"}
        updates: dict[str, Any] = {}
        for key in keys:
            path = OVERRIDABLE.get(key, (None, None))[0]
            if path and key not in secrets:
                updates[path] = self.runtime.get(path)
        for path, value in (extra or {}).items():
            updates[path] = value
        if consumable_items is not None:
            updates["notify.consumable.items"] = consumable_items
        if not updates:
            return ""
        ok, msg = update_config_file(self._cfg_path, updates)
        if ok:
            for path, value in updates.items():
                cfg_set(self.base_cfg, path, value)
        else:
            log.warning("%s；配置仍保存在数据库中，本次生效不受影响", msg)
        return msg

    def run_check(self, notify: bool = True, dry_run: bool = False) -> tuple[CheckResult, list[Event], str]:
        """执行一次检测。

        notify=False 只不推送；dry_run=True 则是纯预览——不推进离线计数、
        不置已通知标记、不写事件与检测历史（手动检测/CLI --once 使用，
        避免预览一次后定时检测因标记已通知而吞掉真实告警）。
        """
        with self._lock:
            if self._check_running:
                raise CheckBusy("已有检测任务运行中")
            self._check_running = True
        try:
            result = self._precheck_auth()
            if result is None:
                try:
                    provider = self.build_provider()
                    result = provider.fetch()
                except Exception as exc:
                    # 数据源构造/拉取本身抛异常（如切到 HA 但未填 token）时，
                    # 原实现只写日志、不产生事件、不推送，等于静默失败。
                    # 这里转成带 error 的 CheckResult，走统一判定链推送。
                    log.exception("构造或拉取数据源失败")
                    result = CheckResult(
                        provider=str(self.runtime.active_provider()),
                        checked_at=datetime.now(),
                        error=f"数据源初始化失败：{type(exc).__name__}: {exc}",
                    )

            # 缓存原始设备列表（档案映射前），供 Web 设备页复用，避免每次开页都请求云端。
            # 只有拉取成功才覆盖：失败时 result.devices 为空，直接覆盖会把设备页清空。
            if result.ok:
                with self._lock:
                    self._devices_cache = copy.deepcopy(result.devices)
                    self._devices_cache_at = datetime.now()

            events = self.detector.evaluate(result, dry_run=dry_run)
            # dry_run 只生成内存报告：不写 latest.md / report-*.md，
            # 否则手动点一次「立即检测」就落一个文件，与预览语义不符。
            # 报告生成失败（磁盘/权限）不能中断后续的事件落库与推送，
            # 否则一次写盘异常就会把整轮告警全部吞掉。
            try:
                report = self.reporter.generate(result, events, write_files=not dry_run)
            except Exception:
                log.exception("生成报告失败，本轮继续推送与落库")
                report = ""

            # 事件统一落库（无论是否推送），拿到 event_id 供推送门控标记送达/丢弃。
            # dry_run 是预览，不落库。
            # notifiers 在循环外只构建一次：snapshot() 每次都全量读 settings 表，
            # 放在循环内会按事件数重复查库。
            notifiers = build_notifiers(self.runtime.snapshot()) if notify else []
            gate_on = self.push_gate.enabled
            in_quiet = self.push_gate.in_quiet()
            # 总开关关闭或屏蔽时段内不补发上一轮未送达的告警
            if notifiers and not dry_run and gate_on and not in_quiet:
                self._retry_pending(notifiers)

            # 同一轮多台设备离线时合并成一条摘要：Bark 连发会被限流，
            # 逐台推送既刷屏又容易丢消息。逐台事件仍照常入库，历史粒度不丢。
            digest: Optional[Event] = None
            covered: set[int] = set()
            if notifiers and not dry_run:
                offline_events = [e for e in events if e.kind == "device_offline"]
                if len(offline_events) >= self.OFFLINE_DIGEST_MIN:
                    digest = self._build_digest(offline_events)
                    covered = {id(e) for e in offline_events}
            records: list[tuple[Event, Optional[int]]] = []
            covered_ids: list[int] = []
            if not dry_run:
                for event in events:
                    try:
                        eid = self.storage.record_event(event, notified=0 if gate_on else 2)
                    except Exception:
                        log.exception("事件落库失败：%s", event.kind)
                        eid = None
                    if id(event) in covered:
                        if eid:
                            covered_ids.append(eid)
                        continue  # 由摘要统一代表，摘要送达时一并标记
                    records.append((event, eid))
                if digest is not None:
                    digest.detail["covered_event_ids"] = covered_ids
                    try:
                        eid = self.storage.record_event(digest, notified=0 if gate_on else 2)
                    except Exception:
                        log.exception("事件落库失败：%s", digest.kind)
                        eid = None
                    records.append((digest, eid))
            if not dry_run and notifiers:
                reports = [PushReport.from_event(ev, eid) for ev, eid in records]
                pushed = self.push_gate.submit(
                    reports, notifiers=notifiers, notify=notify, standalone_due=False
                )
                pushed_titles = {e.title for e in pushed}
                if gate_on and not in_quiet and any(
                        e.kind == "heartbeat" and e.title not in pushed_titles
                        for e, _ in records):
                    # 心跳失败说明"存活证明"没送出去：必须显式报错，
                    # 否则服务静默死掉时用户什么也收不到，却以为一切正常。
                    log.warning("心跳通知未能送达（Bark 未启用或推送失败），请检查通知设置")

            # 历史清理与"是否推送"无关：只要有真实检测（非预览）就该执行。
            # 原条件是 notify and not dry_run，CLI 里 notify=False 的非预览调用
            # 永远不会清理。这里再按小时节流，避免每 5 分钟扫一次历史表。
            if not dry_run:
                now = datetime.now()
                if (self._last_prune_at is None
                        or (now - self._last_prune_at).total_seconds() >= 3600):
                    try:
                        self.storage.prune()
                        self._last_prune_at = now
                    except Exception:
                        log.exception("历史清理失败，不影响本轮检测")
            with self._lock:
                self._last_result = result
                self._last_events = events
                self._last_report = report
            # 外部存活信号：整台 NAS 不在时，只有"收不到 ping 才报警"能发现
            if not dry_run:
                self._ping_deadman(result.ok)
            return result, events, report
        finally:
            with self._lock:
                self._check_running = False

    def _ping_deadman(self, ok: bool) -> None:
        """给外部存活监控发一次 ping（healthchecks.io 这类服务）。

        Bark 和 HA 都依赖这台机器能发请求；机器/容器整个不在时它们也发不出
        告警。dead-man 服务是反向的——收不到 ping 才报警，所以补这个洞。
        失败只记日志：它不能反过来影响检测结果。
        """
        url = str(self.runtime.get("notify.deadman.url", "") or "").strip()
        if not url:
            return
        target = url.rstrip("/") + ("" if ok else "/fail")
        try:
            import requests

            requests.get(target, timeout=5)
        except Exception as exc:
            log.warning("存活信号 ping 失败（%s）：%s", target, exc)

    def reschedule_check(self, det: dict) -> str:
        """按新的 detection 配置热替换检测任务，返回展示文案。

        Web 保存周期后调用：不用重启容器，/healthz 的陈旧阈值与概览页文案
        同步更新。调度器尚未启动（--no-web / 测试）时只更新展示值。
        """
        from .schedule import build_check_trigger, schedule_summary

        trigger, raw = build_check_trigger(det)
        period, text = schedule_summary(trigger, det.get("timezone", "Asia/Shanghai"), raw)
        if self.scheduler is not None:
            try:
                self.scheduler.reschedule_job("check", trigger=trigger)
            except Exception as exc:
                log.error("热更新检测周期失败（重启后生效）：%s", exc)
        self.expected_period_seconds = period
        self.schedule_text = text
        self.schedule_raw = raw
        log.info("检测周期已更新：%s（%s）", text, raw)
        return text

    def reschedule_push_jobs(self) -> str:
        """按界面设定的独立阈值报告推送时间热替换耗材检查任务。"""
        from apscheduler.triggers.cron import CronTrigger

        hhmm = format_hhmm(self.push_gate.settings()["threshold_report_time"]) \
            or DEFAULT_THRESHOLD_REPORT_TIME
        hour, minute = (int(x) for x in hhmm.split(":"))
        if self.scheduler is not None:
            try:
                tz = str(self.runtime.get("detection.timezone", "Asia/Shanghai"))
                self.scheduler.reschedule_job(
                    "check_consumables",
                    trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
                )
                log.info("独立耗材阈值报告推送时间已更新为 %s", hhmm)
            except Exception as exc:
                log.warning("热更新耗材检查时间失败（重启后生效）：%s", exc)
        return hhmm

    def _build_digest(self, events: list[Event]) -> Event:
        """把同一轮的多条离线事件合成一条摘要"""
        names = [e.title.split("：", 1)[-1] for e in events]
        listed = "、".join(names[:8])
        if len(names) > 8:
            listed += f" 等 {len(names)} 台"
        return Event(
            kind="offline_digest",
            title=f"{len(events)} 台设备离线",
            message=(
                f"本轮检测有 {len(events)} 台设备达到离线阈值：{listed}。"
                "逐台详情见后台「事件历史」。"
            ),
            detail={"count": len(events), "devices": names},
        )

    def run_manual_check(self) -> tuple[CheckResult, list[Event], str]:
        """Web「立即检测」：dry_run 预览 + 服务端节流。

        前端只在请求期间禁用按钮，脚本或多标签页仍可连点；米家云有频控，
        连点会触发限流甚至影响 token。节流放在服务端，与 devices_view 一致。
        """
        now = datetime.now()
        with self._lock:
            last = self._last_manual_at
        if last is not None:
            remain = self.MANUAL_CHECK_MIN_SECONDS - (now - last).total_seconds()
            if remain > 0:
                raise CheckThrottled(f"手动检测过于频繁，请 {int(remain) + 1} 秒后再试")
        result = self.run_check(notify=False, dry_run=True)
        with self._lock:
            self._last_manual_at = now
        return result

    def health_view(self) -> dict:
        """容器健康检查与概览页共用：区分"Web 活着"与"调度器还在干活"。

        只探 /login 的话，调度线程卡死时容器依然 healthy，只能等 24 小时
        一次的心跳推送才发现；这里直接看"最近一次检测距今多久"。
        """
        now = datetime.now()
        last = self._last_result.checked_at if self._last_result else None
        period = float(self.expected_period_seconds or 300)
        stale_after = max(period * 2, 600.0)
        if last is None:
            # 刚启动、首次检测还没跑完：给一个宽限期，避免容器启动即 unhealthy
            age = None
            ok = (now - self.started_at).total_seconds() < 300
        else:
            age = (now - last).total_seconds()
            ok = age <= stale_after
        return {
            "ok": ok,
            "last_check": last.isoformat(timespec="seconds") if last else None,
            "age_seconds": None if age is None else int(age),
            "stale_after_seconds": int(stale_after),
            "checking": self._check_running,
            "heartbeat": self.storage.get_meta("last_heartbeat"),
        }

    @property
    def last_result(self) -> Optional[CheckResult]:
        return self._last_result

    @property
    def last_events(self) -> list[Event]:
        return list(self._last_events)

    @property
    def last_report(self) -> str:
        return self._last_report

    @property
    def is_checking(self) -> bool:
        return self._check_running

    def invalidate_devices_cache(self) -> None:
        with self._lock:
            self._devices_cache = []
            self._devices_cache_at = None

    # 手动刷新设备列表的最小间隔：米家云有频控，连续点击会触发限流甚至封 token
    _DEVICES_REFRESH_MIN_SECONDS = 30

    def devices_view(self, force_refresh: bool = False) -> tuple[list, str]:
        """返回 (设备列表, 错误)。优先复用最近一次检测缓存，避免开设备页就打云端 API。"""
        with self._lock:
            cached = list(self._devices_cache)
            cached_at = self._devices_cache_at
        if cached:
            if not force_refresh:
                return cached, ""
            if cached_at and (datetime.now() - cached_at).total_seconds() < self._DEVICES_REFRESH_MIN_SECONDS:
                return cached, f"距离上次刷新不足 {self._DEVICES_REFRESH_MIN_SECONDS} 秒，已返回缓存结果"
        # 无缓存时（例如服务刚启动还没跑过检测）才主动拉一次
        # 拉之前先做认证预检：未登录/认证过期时这次请求必然失败，还要带上
        # 库内部的重试与 sleep，用户开一次设备页就白等几秒。
        # 有旧缓存时照旧返回缓存（页面显示的是上一次的数据 + 这条错误提示）。
        blocked = self._precheck_auth()
        if blocked is not None:
            return cached, blocked.error or "米家云认证不可用，请到后台「扫码登录」重新扫码"
        try:
            provider = self.build_provider()
            result = provider.fetch()
        except Exception as exc:
            log.warning("设备列表拉取失败：%s", exc)
            # 失败保留旧缓存，不把设备页清空
            return cached, f"设备列表拉取失败：{type(exc).__name__}: {exc}"
        if not result.ok:
            return cached, result.error or "设备列表拉取失败"
        with self._lock:
            self._devices_cache = copy.deepcopy(result.devices)
            self._devices_cache_at = datetime.now()
            return list(self._devices_cache), ""

    def settings_view(self) -> dict:
        """给页面显示的当前配置（脱敏）"""
        from .config import public_config

        cfg = self.runtime.snapshot()
        view = public_config(cfg)
        return view
