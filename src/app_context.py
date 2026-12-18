"""应用上下文：调度器与 Web 层共享的运行时状态"""
from __future__ import annotations

import copy
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import config as cfgmod
from .detector import Detector
from .login_service import LoginService
from .models import CheckResult, Event
from .notifiers import build_notifiers
from .profiles import ProfileResolver
from .reporter import Reporter
from .runtime_config import RuntimeConfig
from .storage import Storage

log = logging.getLogger(__name__)


class AppContext:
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

        self._cfg_path = config_path
        self._lock = threading.Lock()
        self._last_result: Optional[CheckResult] = None
        self._last_events: list[Event] = []
        self._last_report = ""
        self._check_running = False
        self._devices_cache: list = []
        self._devices_cache_at: Optional[datetime] = None
        self._last_prune_at: Optional[datetime] = None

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

    def run_check(self, notify: bool = True, dry_run: bool = False) -> tuple[CheckResult, list[Event], str]:
        """执行一次检测。

        notify=False 只不推送；dry_run=True 则是纯预览——不推进离线计数、
        不置已通知标记、不写事件与检测历史（手动检测/CLI --once 使用，
        避免预览一次后定时检测因标记已通知而吞掉真实告警）。
        """
        with self._lock:
            if self._check_running:
                raise RuntimeError("已有检测任务运行中")
            self._check_running = True
        try:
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

            # 事件统一落库（无论是否推送），否则历史/事件页永远为空。
            # dry_run 是预览，不落库。
            # notifiers 在循环外只构建一次：snapshot() 每次都全量读 settings 表，
            # 放在循环内会按事件数重复查库。
            notifiers = build_notifiers(self.runtime.snapshot()) if notify else []
            for event in events:
                sent = False
                for notifier in notifiers:
                    if notifier.should_send(event) and notifier.send(event):
                        sent = True
                        break
                if not dry_run:
                    try:
                        self.storage.record_event(event, notified=sent)
                    except Exception:
                        log.exception("事件落库失败：%s", event.kind)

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
            return result, events, report
        finally:
            with self._lock:
                self._check_running = False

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
