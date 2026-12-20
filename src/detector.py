"""检测判定：连续 N 次离线、恢复通知、云端故障抑制、心跳

设备状态以"档案 key"为稳定标识存储，因此切换数据源后同一台设备的
离线计数与通知去重状态可以延续，不会重复告警或从零开始。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from . import config as cfgmod
from .models import CheckResult, Device, DeviceState, Event
from .storage import Storage
from .profiles import ProfileResolver, STATE_PROVIDER

log = logging.getLogger(__name__)

META_CLOUD_DEGRADED = "cloud_degraded"
META_PROVIDER_ERROR = "provider_error"
META_LAST_HEARTBEAT = "last_heartbeat"


class Detector:
    # 设备连续多久没出现在检测结果里，才认为它真的消失了（被删除/改名）。
    # 必须留一个窗口：切换数据源时另一侧的设备会暂时缺席，立刻清零会让
    # 切回来的设备重新计数、重复推送一次告警。
    STALE_RESET_HOURS = 24

    def __init__(self, cfg: dict, storage: Storage):
        det = cfg.get("detection", {})
        self.threshold = max(1, int(det.get("offline_threshold", 2)))
        self.ratio = float(det.get("cloud_failure_ratio", 0.8))
        self.min_devices = int(det.get("cloud_failure_min_devices", 3))
        self.notify_cloud_recovery = bool(det.get("notify_cloud_recovery", True))
        # 同一档案下多个来源（HA 一个设备的多个实体、按名称包含关系匹配上的多台设备）
        # 如何折叠成一个"设备"：all=全部来源都离线才算离线，any=任一来源离线即算。
        # 该判定只有在这一层才能做——provider 拿不到"哪些实体属于同一台设备"的信息
        # （HA /api/states 不返回 device_id），所以配置项必须在这里生效。
        self.aggregation = cfgmod.normalize_aggregation(
            cfg.get("provider", {}).get("home_assistant", {}).get("aggregation")
        )
        hb = cfg.get("heartbeat", {})
        self.heartbeat_enabled = bool(hb.get("enabled", True))
        self.heartbeat_hours = float(hb.get("interval_hours", 24) or 0)
        # 恢复后冷却：设备抖动（Wi-Fi 不稳）会"离线→恢复→离线"循环，
        # 每次恢复都把计数清零，下一次达到阈值又推一遍。冷却期内不重复告警，
        # 但计数照常累计——真离线在冷却结束后仍会正常推送。0 表示不启用。
        self.cooldown_minutes = float(det.get("recovery_cooldown_minutes", 30) or 0)
        # 网关离线时其下子设备一并离线，合并成一条通知而不是逐台推。
        # 留开关是因为各数据源的 parent_id 语义不完全一致，异常时可一键关掉。
        self.suppress_children = bool(det.get("suppress_gateway_children", True))
        self.storage = storage
        self.resolver = ProfileResolver(storage)
        self._runtime = None

    def set_runtime(self, runtime) -> None:
        self._runtime = runtime

    def _refresh_from_runtime(self) -> None:
        if self._runtime is None:
            return
        # 一次 snapshot 读全部：get() 每次都要读整张 settings 表 + deepcopy 基础配置，
        # 一轮 8 次就是 8 次全表读，这里合并成 1 次。
        rt = self._runtime.read(
            "detection.offline_threshold",
            "detection.cloud_failure_ratio",
            "detection.cloud_failure_min_devices",
            "heartbeat.enabled",
            "heartbeat.interval_hours",
            "provider.home_assistant.aggregation",
            "detection.recovery_cooldown_minutes",
            "detection.suppress_gateway_children",
        )
        self.threshold = max(1, int(rt.get("detection.offline_threshold", self.threshold)))
        self.ratio = float(rt.get("detection.cloud_failure_ratio", self.ratio))
        self.min_devices = int(rt.get("detection.cloud_failure_min_devices", self.min_devices))
        self.heartbeat_enabled = bool(rt.get("heartbeat.enabled", self.heartbeat_enabled))
        self.heartbeat_hours = float(rt.get("heartbeat.interval_hours", self.heartbeat_hours) or 0)
        self.aggregation = cfgmod.normalize_aggregation(
            rt.get("provider.home_assistant.aggregation", self.aggregation)
        )
        self.cooldown_minutes = float(
            rt.get("detection.recovery_cooldown_minutes", self.cooldown_minutes) or 0
        )
        self.suppress_children = bool(
            rt.get("detection.suppress_gateway_children", self.suppress_children)
        )

    def _aggregation_mode(self) -> str:
        """归一化为 all / any；无法识别的配置一律走保守的 all"""
        return "all" if cfgmod.normalize_aggregation(self.aggregation) == cfgmod.AGGREGATION_ALL else "any"

    def _group_offline(self, devs: list[Device]) -> bool:
        """一个档案（= 一台物理设备）本轮是否算离线

        all：组内所有来源都离线才算；any：任一来源离线即算。
        网关抑制、事件生成、状态落库都用这一个结论，避免三处口径不一致。
        """
        offline = [d for d in devs if d.state == DeviceState.OFFLINE]
        if self._aggregation_mode() == "all":
            return bool(devs) and len(offline) == len(devs)
        return bool(offline)

    @staticmethod
    def _group_key(dev: Device) -> str:
        """告警分组键：有档案用档案 key（跨数据源延续），否则回退到来源 did。

        同一 key 下的所有设备必须合并成**一次**判定：原实现逐台设备读写同一行
        状态，多来源时会互相覆盖，并在同一轮里既报"离线"又报"恢复"。
        """
        return str(dev.raw.get("profile_key") or f"did:{dev.did}")

    @staticmethod
    def _display(dev: Device) -> str:
        return str(dev.raw.get("display_name") or dev.name)

    @staticmethod
    def _cyclic_dids(by_did: dict[str, Device]) -> set[str]:
        """找出父链成环的设备 did。

        parent_id 是外部数据（米家返回、HA 的 parent 关系、用户手填档案），
        出现 A.parent=B、B.parent=A 时，两者都会认为「父设备离线」而互相抑制，
        结果是整组一台都不告警——静默漏报比多推一条严重得多。成环的设备
        一律不参与抑制，各报各的。
        """
        cyclic: set[str] = set()
        for start in by_did:
            path: list[str] = []
            cur = start
            while cur in by_did:
                if cur in path:
                    cyclic.update(path[path.index(cur):])  # 环上所有节点
                    break
                path.append(cur)
                nxt = str(by_did[cur].parent_did or "")
                if not nxt or nxt == cur:
                    break  # 无父设备，或自环（自环在下面单独跳过）
                cur = nxt
        return cyclic

    @staticmethod
    def _offline_parents(devices: list[Device],
                         group_offline: dict[str, bool]) -> dict[str, Device]:
        """找出「父设备（网关）本轮离线」的子设备：{子设备 did: 父设备}

        网关一掉线，其下子设备必然全部显示离线。原来每台子设备各自判定、
        各自推送，一个网关挂了就是 N 条通知连发（Bark 还可能因为连发被限流）。
        cloud_degraded 的"大面积离线"比例只能兜住整网掉线的情况：挂 1 个网关
        + 20 台 Wi-Fi 设备时 4/24=17%，远达不到 80% 阈值。

        group_offline 是**档案级**的离线结论（由 evaluate 先算好）。不能直接看
        单台来源的 state：HA 下一个设备常对应多个实体，all_unavailable 模式下
        只有部分实体不可用时该设备并不算离线；此时若仍按单台来源抑制其子设备，
        父设备不告警、子设备也不告警，整组静默漏报。
        """
        by_did = {d.did: d for d in devices}
        cyclic = Detector._cyclic_dids(by_did)
        if cyclic:
            log.warning("检测到 %d 台设备的父链成环，已跳过网关抑制以免互相抵消：%s",
                        len(cyclic), "、".join(sorted(cyclic)))
        out: dict[str, Device] = {}
        for dev in devices:
            parent_did = str(dev.parent_did or "")
            if not parent_did or parent_did == dev.did:
                continue
            if dev.did in cyclic:
                continue
            parent = by_did.get(parent_did)
            # 父设备本身不在本次结果里（被档案忽略/已删除）时不做推断，
            # 宁可多推一条，也不要因为父设备不可见就漏报真实离线。
            if parent is None:
                continue
            if group_offline.get(Detector._group_key(parent), False):
                out[dev.did] = parent
        return out

    def _finish(self, result: CheckResult, events: list[Event], degraded: bool,
                dry_run: bool = False) -> list[Event]:
        """统一收尾：记录检测历史，并保证每条路径都能发出心跳。

        原实现只有"逐台判定"这一条路径会调用心跳，上游异常/云端抑制期间
        服务虽然仍在运行，却永远不心跳，无法与进程卡死区分。
        dry_run（手动预览）不写历史、不心跳。
        """
        if not dry_run:
            self.storage.record_check(result, degraded=degraded)
            events.extend(self.maybe_heartbeat(now=result.checked_at))
        return events

    def evaluate(self, result: CheckResult, dry_run: bool = False) -> list[Event]:
        """对一次检测结果判定，返回需要通知的事件列表

        dry_run=True 时只按当前已存状态"预演"判定结果，不写任何状态：
        不推进连续离线计数、不置已通知标记、不改 meta、不写历史。
        用于 Web 手动检测与 CLI --once，避免预览一次就把告警吞掉。
        """
        events: list[Event] = []
        self._refresh_from_runtime()

        # 0) 应用设备档案：忽略过滤、展示回写、单设备阈值/静音
        result.devices, match_report = self.resolver.apply(result.devices)
        result.raw["match_report"] = match_report
        result.raw["degraded"] = False  # 供报告读取，避免报告层重复硬编码阈值

        # 1) 上游整体异常：不可根据本次数据判断设备，抑制逐台告警
        if not result.ok:
            if self.storage.get_meta(META_PROVIDER_ERROR) != "1":
                if not dry_run:
                    self.storage.set_meta(META_PROVIDER_ERROR, "1")
                events.append(
                    Event(
                        kind="provider_error",
                        title=f"[{result.provider}] 检测失败",
                        message=result.error or "数据源不可用",
                        detail={"provider": result.provider},
                    )
                )
            return self._finish(result, events, degraded=False, dry_run=dry_run)

        # 上游异常恢复：只推一次，避免长时间故障时每隔一个周期刷屏
        if self.storage.get_meta(META_PROVIDER_ERROR) == "1":
            if not dry_run:
                self.storage.set_meta(META_PROVIDER_ERROR, "0")
            if self.notify_cloud_recovery:
                events.append(
                    Event(
                        kind="provider_recovered",
                        title=f"[{result.provider}] 数据源已恢复",
                        message="上游接口恢复正常，设备状态检测已恢复。",
                        detail={"provider": result.provider},
                    )
                )

        # 2) 云端故障抑制：大面积离线时判为上游异常，不逐台刷屏
        degraded = result.total >= self.min_devices and result.offline_ratio >= self.ratio
        result.raw["degraded"] = degraded
        was_degraded = self.storage.get_meta(META_CLOUD_DEGRADED) == "1"

        if degraded:
            if not dry_run:
                self.storage.set_meta(META_CLOUD_DEGRADED, "1")
            if not was_degraded:
                events.append(
                    Event(
                        kind="cloud_degraded",
                        title=f"[{result.provider}] 疑似云端异常，已抑制逐台告警",
                        message=(
                            f"{len(result.offline_devices)}/{result.total} 台设备显示离线"
                            f"（{result.offline_ratio:.0%}），超过阈值 {self.ratio:.0%}，"
                            "判定为数据源整体异常而非设备真实离线。"
                        ),
                        detail={"ratio": result.offline_ratio, "total": result.total},
                    )
                )
            # 抑制期间**不改动**任何设备的连续计数与通知标记：
            # 原实现把两者清零，云端抖动一次就会让真实离线设备从零重新计数，
            # 可能在震荡中永远达不到阈值，也会在恢复后重复推送。
            return self._finish(result, events, degraded=True, dry_run=dry_run)

        if was_degraded:
            if not dry_run:
                self.storage.set_meta(META_CLOUD_DEGRADED, "0")
            if self.notify_cloud_recovery:
                still_offline = [self._display(d) for d in result.offline_devices]
                events.append(
                    Event(
                        kind="cloud_recovered",
                        title=f"[{result.provider}] 云端状态已恢复",
                        message=(
                            "设备在线状态恢复正常。"
                            + (f"仍离线：{', '.join(still_offline)}" if still_offline else "当前无离线设备。")
                        ),
                        detail={"still_offline": still_offline},
                    )
                )

        # 3) 先按档案分组并算出每组的离线结论，再做网关抑制。
        #    一次检测内所有来源合并成一组（同一档案 = 同一台设备），
        #    这样多来源不会互相覆盖计数，也不会一轮里既报离线又报恢复。
        #    抑制必须在"档案级结论"之上做：HA 下一个设备对应多个实体，
        #    all_unavailable 下部分实体不可用时它并不算离线。
        by_group: dict[str, list[Device]] = {}
        for dev in result.devices:
            by_group.setdefault(self._group_key(dev), []).append(dev)
        group_offline = {key: self._group_offline(devs) for key, devs in by_group.items()}

        offline_parents = (
            self._offline_parents(result.devices, group_offline)
            if self.suppress_children else {}
        )
        groups: dict[str, list[Device]] = {}
        suppressed: list[Device] = []
        for dev in result.devices:
            if dev.did in offline_parents:
                suppressed.append(dev)
                continue
            groups.setdefault(self._group_key(dev), []).append(dev)
        # 供报告层标注"这些设备是被网关拖下水的"
        result.raw["suppressed_children"] = {
            self._display(d): self._display(offline_parents[d.did]) for d in suppressed
        }
        if suppressed:
            log.info("%d 台子设备因父设备离线被合并告警（父设备：%s）", len(suppressed),
                     "、".join(sorted({self._display(p) for p in offline_parents.values()})))
        # 子设备数量按父设备所属**档案**统计：一个档案可能对应多个来源设备，
        # 按 did 统计会把同一台网关的子设备拆到不同分组里。
        children_count: dict[str, int] = {}
        for parent in offline_parents.values():
            pkey = self._group_key(parent)
            children_count[pkey] = children_count.get(pkey, 0) + 1

        prev_states = self.storage.all_device_states(STATE_PROVIDER)
        pending: dict[str, tuple] = {}
        for key, devs in groups.items():
            events.extend(
                self._evaluate_group(key, devs, result.provider, prev_states, pending,
                                     dry_run, children_count.get(key, 0),
                                     now=result.checked_at)
            )
        # 被抑制的子设备只刷新在线状态，不动计数与已通知标记：
        # 网关离线不是子设备自身的故障。网关恢复后若子设备仍离线，
        # 下一轮就会重新正常计数并告警，不会被这次抑制永久吞掉。
        if not dry_run:
            for dev in suppressed:
                key = self._group_key(dev)
                if key in pending:
                    continue  # 同一档案另有未被抑制的来源，以它的判定为准
                prev = prev_states.get(key) or {}
                pending[key] = (
                    STATE_PROVIDER, key, self._display(dev), dev.model, dev.state.value,
                    int(prev.get("consecutive_offline") or 0),
                    bool(prev.get("notified_offline")),
                    prev.get("recovered_at"),
                    prev.get("last_online_at"),
                )
            # 长期没出现的档案清零：设备被删除后状态行还在、notified_offline 也还是 1，
            # 以后重新添加同名设备会命中同一个档案 key，于是要等它"恢复一次"才会告警。
            # 超过窗口仍缺席就按新设备处理；窗口内不动，避免切数据源时另一侧
            # 设备暂时缺席就被清零、切回来又重复推送一次。
            stale_before = result.checked_at - timedelta(hours=self.STALE_RESET_HOURS)
            for key, prev in prev_states.items():
                if key in by_group or "|src:" in key:
                    continue
                seen = None
                raw_seen = prev.get("updated_at")
                if raw_seen:
                    try:
                        seen = datetime.fromisoformat(str(raw_seen))
                    except ValueError:
                        seen = None
                if seen is not None and seen > stale_before:
                    continue
                pending[key] = (
                    STATE_PROVIDER, key, prev.get("name") or key,
                    prev.get("model") or "", "unknown", 0, False, None,
                    prev.get("last_online_at"),
                )
        if not dry_run and pending:
            self.storage.bulk_upsert_device_states(list(pending.values()))

        return self._finish(result, events, degraded=False, dry_run=dry_run)

    def _evaluate_group(self, key: str, devs: list[Device], provider: str,
                        prev_states: dict, pending: dict,
                        dry_run: bool = False, child_offline: int = 0,
                        now: Optional[datetime] = None) -> list[Event]:
        """对"一台设备"（一个档案下的全部来源）做一次判定

        状态行分两级：
          key                档案级：连续离线次数 + 已通知标记（判定与去重都在这里）
          key|src:{did}      来源级：各来源自己的连续离线次数（仅供诊断，多来源时才写）
        单来源时两级合一，仍沿用旧的 key，历史数据无需迁移。

        child_offline：本设备作为网关时，其下有多少台子设备因它离线被抑制，
        合并进同一条通知里说明，避免用户以为子设备漏报了。
        now：本次检测的时间（result.checked_at）。冷却期与 recovered_at 都以它为
        基准，不能用 datetime.now()——拉取耗时会让两者偏移，dry_run 预览与真实
        检测的口径也会不一致。
        """
        events: list[Event] = []
        now = now or datetime.now()
        prev = prev_states.get(key)
        consecutive = int(prev["consecutive_offline"]) if prev else 0
        notified = bool(prev and prev["notified_offline"])
        # 上次恢复时间：只有"报过离线→恢复→又离线"的循环才进入冷却判断，
        # 从未恢复过的首次离线不受影响（recovered_at 为空）。
        recovered_at = prev.get("recovered_at") if prev else None
        last_online = prev.get("last_online_at") if prev else None

        muted = any(bool(d.raw.get("muted", False)) for d in devs)
        # 单设备阈值优先于全局；同组内取最敏感的那个
        thresholds = [int(d.raw.get("offline_threshold") or 0) for d in devs]
        thresholds = [t for t in thresholds if t > 0]
        threshold = min(thresholds) if thresholds else self.threshold
        display = self._display(devs[0])

        offline = [d for d in devs if d.state == DeviceState.OFFLINE]
        offline_now = self._group_offline(devs)
        all_online = all(d.state == DeviceState.ONLINE for d in devs)
        # 只要还有任一来源在线就刷新"最后在线时间"：HA 下一个设备常对应多个实体，
        # 部分实体不可用时设备并未真正离线，不该把时间停在旧值上。
        if any(d.state == DeviceState.ONLINE for d in devs):
            last_online = now.isoformat(timespec="seconds")

        if offline_now:
            consecutive += 1
            cooling = self._in_cooldown(recovered_at, now)
            if consecutive >= threshold and not notified and not cooling:
                if not muted:
                    partial = "" if len(offline) == len(devs) else (
                        f"，其中 {len(offline)}/{len(devs)} 个来源不可用"
                    )
                    # 网关离线时把子设备数量并进来：它们已被抑制、不会单独推送，
                    # 不说明的话用户会以为那几台设备没被检测到。
                    children = (
                        f"，其下 {child_offline} 台子设备一并离线（已合并，不单独通知）"
                        if child_offline else ""
                    )
                    # 最后在线时间能直接区分"刚断网"和"早就没上线"，
                    # 排障时比"连续 N 次离线"有用得多。
                    last_seen = ""
                    if last_online:
                        try:
                            last_seen = "最后在线于 " + datetime.fromisoformat(
                                str(last_online)).strftime("%m-%d %H:%M") + "。"
                        except ValueError:
                            last_seen = ""
                    events.append(
                        Event(
                            kind="device_offline",
                            title=f"设备离线：{display}",
                            message=(
                                f"{display}（{devs[0].model or devs[0].name}）连续 {consecutive} 次检测"
                                f"显示离线（阈值 {threshold} 次{partial}）{children}。{last_seen}"
                            ),
                            detail={
                                "did": devs[0].did, "key": key, "provider": provider,
                                "count": consecutive, "sources": [d.did for d in devs],
                                "children_offline": child_offline,
                            },
                        )
                    )
                # 静音设备也标记已通知，避免取消静音后补发历史积压
                notified = True
            elif cooling and consecutive >= threshold and not notified:
                # 刚恢复又离线：视为抖动，计数继续累计但不推送。
                # notified 保持 False，冷却结束后若仍离线会正常告警。
                log.info("设备 %s 处于恢复后冷却期（%d 分钟），本次不重复告警",
                         display, int(self.cooldown_minutes))
        elif all_online:
            if notified and not muted:
                events.append(
                    Event(
                        kind="device_recovered",
                        title=f"设备恢复在线：{display}",
                        message=f"{display}（{devs[0].model or devs[0].name}）已恢复在线。",
                        detail={"did": devs[0].did, "key": key, "provider": provider},
                    )
                )
            consecutive = 0
            notified = False
            recovered_at = now.isoformat(timespec="seconds")
        # 含 UNKNOWN 的混合状态：不推进计数，也不重置

        if not dry_run:
            state_text = (
                "offline" if offline_now else ("online" if all_online else "unknown")
            )
            pending[key] = (STATE_PROVIDER, key, display, devs[0].model, state_text,
                            consecutive, notified, recovered_at, last_online)
            if len(devs) > 1:
                for d in devs:
                    skey = f"{key}|src:{d.did}"
                    sprev = prev_states.get(skey)
                    sc = int(sprev["consecutive_offline"]) if sprev else 0
                    slast = sprev.get("last_online_at") if sprev else None
                    if d.state == DeviceState.OFFLINE:
                        sc += 1
                    elif d.state == DeviceState.ONLINE:
                        sc = 0
                        slast = now.isoformat(timespec="seconds")
                    pending[skey] = (STATE_PROVIDER, skey, self._display(d), d.model,
                                     d.state.value, sc, False, None, slast)
        return events

    def _in_cooldown(self, recovered_at, now: Optional[datetime] = None) -> bool:
        """是否处于「刚恢复」的冷却期内（以本次检测时间为基准）"""
        if self.cooldown_minutes <= 0 or not recovered_at:
            return False
        try:
            last = datetime.fromisoformat(str(recovered_at))
        except ValueError:
            return False
        return ((now or datetime.now()) - last).total_seconds() < self.cooldown_minutes * 60

    def maybe_heartbeat(self, now: Optional[datetime] = None) -> list[Event]:
        if not self.heartbeat_enabled or self.heartbeat_hours <= 0:
            return []
        now = now or datetime.now()
        raw = self.storage.get_meta(META_LAST_HEARTBEAT)
        if raw:
            try:
                last = datetime.fromisoformat(raw)
                if (now - last).total_seconds() < self.heartbeat_hours * 3600:
                    return []
            except ValueError:
                pass
        self.storage.set_meta(META_LAST_HEARTBEAT, now.isoformat(timespec="seconds"))
        return [
            Event(
                kind="heartbeat",
                title="mi-notifier 心跳",
                message=f"服务正常运行，最近检测时间 {now.strftime('%Y-%m-%d %H:%M:%S')}。",
            )
        ]
