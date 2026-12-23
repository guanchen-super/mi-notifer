"""报告生成：Markdown 文件 + 历史趋势"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

from .models import CheckResult, DeviceState, Event
from .storage import Storage

log = logging.getLogger(__name__)


def _fw_version(device) -> str:
    """固件版本：米家放在 extra.fw_version，个别版本放在顶层。"""
    extra = device.raw.get("extra")
    if isinstance(extra, dict):
        value = extra.get("fw_version") or extra.get("fwVersion")
        if value:
            return str(value)
    value = device.raw.get("fw_version")
    return str(value) if value else ""


def _rssi(device) -> str:
    value = device.raw.get("rssi")
    if value is None or value == "":
        return ""
    return f"{value} dBm"


class Reporter:
    def __init__(self, cfg: dict, storage: Storage):
        rep = cfg.get("report", {})
        self.dir = Path(rep.get("dir", "/data/reports")).expanduser()
        self.enabled = bool(rep.get("generate_markdown", True))
        self.retention_days = int(rep.get("retention_days", 90) or 0)
        self.storage = storage
        if self.enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        """先写临时文件再原子替换，避免进程中断留下半截报告"""
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def prune_files(self) -> None:
        """按保留天数清理旧报告文件（latest.md 保留），避免文件无限累积。"""
        if not self.enabled or self.retention_days <= 0 or not self.dir.exists():
            return
        cutoff = (datetime.now() - timedelta(days=self.retention_days)).timestamp()
        removed = 0
        for path in self.dir.glob("report-*.md"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                log.warning("清理报告文件失败：%s", path)
        if removed:
            log.info("已清理 %d 个过期报告文件", removed)

    def generate(self, result: CheckResult, events: list[Event],
                 write_files: bool = True) -> str:
        """返回报告 Markdown 文本。write_files=False 时只生成内存文本（dry_run 预览用）"""
        lines: list[str] = []
        ts = result.checked_at.strftime("%Y-%m-%d %H:%M:%S")
        lines.append("# 米家设备在线检测报告")
        lines.append("")
        lines.append(f"- 检测时间：{ts}")
        lines.append(f"- 数据源：{result.provider}")
        lines.append(f"- 设备总数：{result.total}")
        lines.append(f"- 在线：{result.online_count}　离线：{len(result.offline_devices)}"
                     f"　未知：{result.total - result.online_count - len(result.offline_devices)}")

        if not result.ok:
            lines.append("")
            lines.append(f"> **检测失败**：{result.error}")
        elif result.raw.get("degraded"):
            # 直接读 detector 的实际判定结果，避免报告层硬编码阈值与配置不一致
            lines.append("")
            lines.append("> **注意**：离线比例过高，已判定为疑似云端异常，本次未逐台确认离线。")

        lines.append("")
        lines.append("## 离线设备")
        suppressed = result.raw.get("suppressed_children") or {}
        if result.offline_devices:
            by_did = {d.did: d for d in result.devices}
            # 固件/信号不是所有数据源都有：有值才加列，避免整张表出现一堆"-"
            has_fw = any(_fw_version(d) for d in result.offline_devices)
            has_rssi = any(_rssi(d) for d in result.offline_devices)
            header = ["设备", "分组", "型号", "DID", "归属网关"]
            if has_fw:
                header.append("固件")
            if has_rssi:
                header.append("信号")
            lines.append("")
            lines.append("| " + " | ".join(header) + " |")
            lines.append("| " + " | ".join("---" for _ in header) + " |")
            for d in result.offline_devices:
                display = d.raw.get("display_name") or d.name
                group = d.raw.get("group") or "-"
                mark = "（网关离线）" if display in suppressed else ""
                # 归属网关优先显示网关的设备名，其次型号，最后才是 did
                owner = "-"
                parent = by_did.get(d.parent_did) if d.parent_did else None
                if parent is not None:
                    owner = str(parent.raw.get("display_name") or parent.name)
                elif d.raw.get("parent_model"):
                    owner = str(d.raw["parent_model"])
                elif d.parent_did:
                    owner = d.parent_did
                cells = [display + mark, group, d.model or "-", f"`{d.did}`", owner]
                if has_fw:
                    cells.append(_fw_version(d) or "-")
                if has_rssi:
                    cells.append(_rssi(d) or "-")
                lines.append("| " + " | ".join(cells) + " |")
            if suppressed:
                # 网关离线时其下子设备必然一起离线，这些已被合并进网关的告警里，
                # 报告里要说明，否则看起来像是"检测到了却没推送"。
                lines.append("")
                lines.append(
                    f"> 其中 {len(suppressed)} 台子设备因其网关离线一并显示离线，"
                    "已合并到网关的告警中，不单独通知。"
                )
        else:
            lines.append("")
            lines.append("无")

        unknown = [d for d in result.devices if d.state == DeviceState.UNKNOWN]
        if unknown:
            lines.append("")
            lines.append("## 状态未知（接口未返回在线字段，不计入离线）")
            lines.append("")
            lines.append("、".join((d.raw.get("display_name") or d.name) for d in unknown))

        match_report = result.raw.get("match_report") or []
        ignored = [m for m in match_report if m.get("ignored")]
        unmatched = [m for m in match_report if m.get("match") == "unmatched"]
        if ignored:
            lines.append("")
            lines.append(f"## 已忽略设备（{len(ignored)} 台，不参与检测）")
            lines.append("")
            lines.append("、".join(m["name"] for m in ignored))
        if unmatched:
            lines.append("")
            lines.append(f"## 待关联设备（{len(unmatched)} 台，未匹配到档案）")
            lines.append("")
            lines.append(
                "、".join(m["name"] for m in unmatched)
                + "　——可在后台「设备配置」中手动关联或新建档案。"
            )

        lines.append("")
        lines.append("## 本次事件")
        if events:
            for ev in events:
                lines.append(f"- [{ev.kind}] {ev.title}：{ev.message}")
        else:
            lines.append("- 无异常")

        # 触发阈值的耗材信息写入报告，随其他报告一起推送或按设定时间单独推送
        threshold_rows = self.storage.pending_threshold_reports()
        if threshold_rows:
            lines.append("")
            lines.append("## 耗材阈值提醒")
            lines.append("")
            for row in threshold_rows:
                lines.append(f"- {row['message']}")

        lines.append("")
        lines.append("## 最近检测趋势")
        lines.append("")
        lines.append("| 时间 | 总数 | 在线 | 离线 | 未知 | 状态 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in self.storage.recent_checks(result.provider, limit=12):
            t = row["checked_at"].replace("T", " ")[:19]
            unknown_n = row["total"] - row["online"] - row["offline"]
            status = "云端异常" if row["degraded"] else ("检测失败" if row["error"] else "正常")
            lines.append(
                f"| {t} | {row['total']} | {row['online']} | {row['offline']} | {unknown_n} | {status} |"
            )

        text = "\n".join(lines) + "\n"

        if self.enabled and write_files:
            # 落盘失败（磁盘满、目录只读、挂载丢失）不能让整轮检测失败：
            # 报告只是产物，告警推送与事件落库必须照常完成。
            try:
                filename = result.checked_at.strftime("report-%Y%m%d-%H%M%S.md")
                path = self.dir / filename
                self._atomic_write(path, text)
                self._atomic_write(self.dir / "latest.md", text)
                # 低频清理：每 6 小时最多一次，避免每次检测都扫描目录
                now_ts = time.time()
                if now_ts - getattr(self, "_last_prune", 0) > 6 * 3600:
                    self.prune_files()
                    self._last_prune = now_ts
                log.info("报告已写入 %s", path)
            except OSError as exc:
                log.error("报告写入失败（不影响检测与推送）：%s", exc)
        return text
