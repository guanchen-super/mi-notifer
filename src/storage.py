"""SQLite 持久化：设备状态机、检测历史、事件历史、心跳时间"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Optional

from .models import CheckResult, Event

log = logging.getLogger(__name__)

# 批量配置允许写入的列。只认白名单，避免把任意字段名拼进 SQL。
PROFILE_WRITABLE = frozenset({
    "display_name", "group_name", "ignored", "offline_threshold", "muted", "muted_until",
})


def escape_like(text: str) -> str:
    """转义 LIKE 通配符：搜 "%" 要能只匹配真的百分号，而不是匹配全部。

    配合 SQL 里的 ESCAPE '\\' 使用，否则用户搜 `_` 会把所有事件都搜出来。
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Storage:
    def __init__(self, db_path: str, retention_days: int = 0):
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """连接上下文：退出时提交/回滚并**关闭连接**。

        原实现直接返回 Connection，调用方的 `with conn` 只会提交事务、
        不会关闭连接，长时间运行会累积文件句柄。这里改为显式托管。
        """
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        # WAL 允许读写并发（Web 读历史时不阻塞检测线程写入），
        # busy_timeout 兜底锁竞争；journal_mode 对库持久生效，重复设置无副作用。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS device_state (
                    provider TEXT NOT NULL,
                    did TEXT NOT NULL,
                    name TEXT,
                    model TEXT,
                    state TEXT,
                    consecutive_offline INTEGER DEFAULT 0,
                    notified_offline INTEGER DEFAULT 0,
                    recovered_at TEXT,
                    last_online_at TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (provider, did)
                );
                CREATE TABLE IF NOT EXISTS checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    checked_at TEXT NOT NULL,
                    total INTEGER,
                    online INTEGER,
                    offline INTEGER,
                    unknown INTEGER,
                    degraded INTEGER DEFAULT 0,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT,
                    message TEXT,
                    detail TEXT,
                    notified INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS device_profiles (
                    canonical_key TEXT PRIMARY KEY,
                    display_name TEXT,
                    group_name TEXT DEFAULT '',
                    ignored INTEGER DEFAULT 0,
                    offline_threshold INTEGER,
                    muted INTEGER DEFAULT 0,
                    muted_until TEXT,
                    raw_name TEXT DEFAULT '',
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS name_aliases (
                    provider TEXT NOT NULL,
                    did TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    canonical_key TEXT NOT NULL,
                    created_at TEXT,
                    PRIMARY KEY (provider, did)
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS consumable_configs (
                    key TEXT PRIMARY KEY,
                    did TEXT DEFAULT '',
                    device TEXT DEFAULT '',
                    name TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    threshold INTEGER DEFAULT 20,
                    in_report INTEGER DEFAULT 1,
                    room TEXT DEFAULT '',
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS push_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail TEXT,
                    report_type TEXT DEFAULT 'event',
                    event_id INTEGER,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._migrate(conn)

    @staticmethod
    def _migrate(conn) -> None:
        """轻量迁移：老库缺列时补上，不要求用户删库重来。

        device_state.recovered_at 记录上次恢复时间，用于"恢复后冷却期内
        再次离线不重复告警"；last_online_at 用于在离线通知里说明"最后在线于"；
        device_profiles.muted_until 支持临时静音（维护窗口）。
        老库缺列时补上，历史行留 NULL。
        """
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(device_state)")}
        if "recovered_at" not in cols:
            conn.execute("ALTER TABLE device_state ADD COLUMN recovered_at TEXT")
        if "last_online_at" not in cols:
            conn.execute("ALTER TABLE device_state ADD COLUMN last_online_at TEXT")
        pcols = {row["name"] for row in conn.execute("PRAGMA table_info(device_profiles)")}
        if "muted_until" not in pcols:
            conn.execute("ALTER TABLE device_profiles ADD COLUMN muted_until TEXT")
        ccols = {row["name"] for row in conn.execute("PRAGMA table_info(consumable_configs)")}
        if "room" not in ccols:
            conn.execute("ALTER TABLE consumable_configs ADD COLUMN room TEXT DEFAULT ''")

    # ---------- 设备状态机 ----------
    def get_device_state(self, provider: str, did: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM device_state WHERE provider=? AND did=?", (provider, did)
            ).fetchone()
            return dict(row) if row else None

    def all_device_states(self, provider: str) -> dict[str, dict]:
        """一次取出某 provider 下的全部设备状态，避免逐台设备开连接（N+1）"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM device_state WHERE provider=?", (provider,)
            ).fetchall()
            return {r["did"]: dict(r) for r in rows}

    def bulk_upsert_device_states(self, rows: list[tuple]) -> None:
        """批量写设备状态，单连接 executemany。

        行格式：(provider, did, name, model, state, consecutive_offline,
                 notified_offline, recovered_at, last_online_at)
        末项可省略（老调用方/测试），省略时视为 NULL。
        """
        if not rows:
            return
        now = datetime.now().isoformat(timespec="seconds")
        values = []
        for row in rows:
            p, d, n, m, s, c, nf, ra = row[:8]
            lo = row[8] if len(row) > 8 else None
            values.append((p, d, n, m, s, int(c), 1 if nf else 0, ra, lo, now))
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO device_state
                    (provider, did, name, model, state, consecutive_offline,
                     notified_offline, recovered_at, last_online_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, did) DO UPDATE SET
                    name=excluded.name, model=excluded.model, state=excluded.state,
                    consecutive_offline=excluded.consecutive_offline,
                    notified_offline=excluded.notified_offline,
                    recovered_at=excluded.recovered_at,
                    last_online_at=excluded.last_online_at,
                    updated_at=excluded.updated_at
                """,
                values,
            )

    # ---------- 检测历史 ----------
    def record_check(self, result: CheckResult, degraded: bool) -> None:
        unknown = result.total - result.online_count - len(result.offline_devices)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO checks (provider, checked_at, total, online, offline, unknown, degraded, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.provider,
                    result.checked_at.isoformat(timespec="seconds"),
                    result.total,
                    result.online_count,
                    len(result.offline_devices),
                    unknown,
                    1 if degraded else 0,
                    result.error,
                ),
            )

    def recent_checks(self, provider: str, limit: int = 12) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM checks WHERE provider=? ORDER BY id DESC LIMIT ?", (provider, limit)
            ).fetchall()
            return [dict(r) for r in rows]

    def check_series(self, provider: str, hours: int = 24, points: int = 48) -> list[dict]:
        """按时间分桶的检测历史，供趋势折线使用（每桶取最后一次检测）

        5 分钟一次 × 7 天 = 2000+ 条记录，直接画会糊成噪声，也会让页面传输
        体积失控，所以先按时间归到固定数量的桶里。
        """
        hours = max(1, int(hours))
        points = max(2, min(120, int(points)))
        # 桶的时间基准必须是窗口起点，而不是"区间内第一条记录"：服务停过几天再
        # 启动时，24 小时窗口里可能只有两三条稀疏记录，按首条记录铺开会把整段
        # 拉伸成"这几天一直是这样"，趋势图直接骗人。
        start = datetime.now() - timedelta(hours=hours)
        since = start.isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT checked_at, total, online, offline, degraded, error FROM checks "
                "WHERE provider=? AND checked_at >= ? ORDER BY checked_at ASC",
                (provider, since),
            ).fetchall()
        if not rows:
            return []
        try:
            end = datetime.fromisoformat(rows[-1]["checked_at"])
        except (ValueError, TypeError):
            end = start
        if end <= start:  # 只有一条记录时也要有一个有效宽度
            end = start + timedelta(seconds=1)
        width = (end - start).total_seconds() / points
        buckets: dict[int, dict] = {}
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["checked_at"])
            except (ValueError, TypeError):
                continue
            # since 截断到秒，首条记录可能比 start 早不到 1 秒，夹到 [0, points-1]
            # 免得负下标把这条并进最后一个桶
            idx = max(0, min(int((ts - start).total_seconds() / width), points - 1))
            total = int(row["total"] or 0)
            online = int(row["online"] or 0)
            buckets[idx] = {
                "at": row["checked_at"],
                "total": total,
                "online": online,
                "offline": int(row["offline"] or 0),
                "ratio": (online / total) if total else 0.0,
                "degraded": bool(row["degraded"]),
                "error": bool(row["error"]),
            }
        return [buckets[k] for k in sorted(buckets)]

    # ---------- 事件 ----------
    def record_event(self, event: Event, notified: bool) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO events (ts, kind, title, message, detail, notified) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    event.ts.isoformat(timespec="seconds"),
                    event.kind,
                    event.title,
                    event.message,
                    json.dumps(event.detail, ensure_ascii=False),
                    1 if notified else 0,
                ),
            )
            return int(cur.lastrowid)

    def recent_events(self, limit: int = 30) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def query_events(self, kind: str = "", keyword: str = "", days: int = 7,
                     page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
        """事件历史分页查询，返回 (当前页数据, 符合条件的总数)

        WHERE 子句只由本函数拼装固定片段，用户输入一律走参数绑定。
        """
        where: list[str] = []
        args: list = []
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if keyword:
            where.append("(title LIKE ? ESCAPE '\\' OR message LIKE ? ESCAPE '\\')")
            like = f"%{escape_like(keyword)}%"
            args.extend([like, like])
        if days > 0:
            since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
            where.append("ts >= ?")
            args.append(since)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM events{clause}", args
            ).fetchone()["c"]
            rows = conn.execute(
                f"SELECT * FROM events{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*args, page_size, (page - 1) * page_size],
            ).fetchall()
        return [dict(r) for r in rows], int(total)

    def event_kinds(self, days: int = 0) -> list[dict]:
        """按类型统计事件条数，用于历史页的筛选下拉（顺带显示各类型有多少条）"""
        sql = "SELECT kind, COUNT(*) AS c FROM events"
        args: list = []
        if days > 0:
            sql += " WHERE ts >= ?"
            args.append((datetime.now() - timedelta(days=days)).isoformat(timespec="seconds"))
        sql += " GROUP BY kind ORDER BY c DESC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def pending_notifications(self, within_minutes: int = 30, limit: int = 20) -> list[dict]:
        """最近一段时间内未成功送达的事件，供下一轮检测重发。

        推送失败（Bark 5xx、手机断网）原来就永久丢失——事件只留在库里，
        而库里没有页面看。限定时间窗与条数，避免把几天前的旧告警重发一遍。
        """
        cutoff = (datetime.now() - timedelta(minutes=within_minutes)).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE notified=0 AND ts >= ? ORDER BY id ASC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_event_notified(self, event_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE events SET notified=1 WHERE id=?", (int(event_id),))

    def mark_event_discarded(self, event_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE events SET notified=2 WHERE id=?", (int(event_id),))

    def mark_events_discarded(self) -> None:
        """把未送达事件标为「已丢弃」，防止总开关重新开启后补推关闭期间的事件。

        notified: 0=未送达/待推送，1=已送达，2=已丢弃（不参与补发）。
        """
        with self._connect() as conn:
            conn.execute("UPDATE events SET notified=2 WHERE notified=0")

    # ---------- 单项耗材配置 ----------
    def all_consumable_configs(self) -> dict[str, dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM consumable_configs ORDER BY device, name").fetchall()
            return {r["key"]: dict(r) for r in rows}

    def save_consumable_config(self, key: str, did: str, device: str, name: str,
                               enabled: bool, threshold: int, in_report: bool,
                               room: str = "") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO consumable_configs
                    (key, did, device, name, enabled, threshold, in_report, room, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    did=excluded.did, device=excluded.device, name=excluded.name,
                    enabled=excluded.enabled, threshold=excluded.threshold,
                    in_report=excluded.in_report, room=excluded.room,
                    updated_at=excluded.updated_at
                """,
                (key, did, device, name, 1 if enabled else 0, int(threshold),
                 1 if in_report else 0, str(room or ""), now),
            )

    def delete_consumable_config(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM consumable_configs WHERE key=?", (key,))

    # ---------- 推送队列（屏蔽时段 / 独立阈值报告） ----------
    def enqueue_push_report(self, device_key: str, kind: str, title: str, message: str,
                            detail: Optional[dict] = None,
                            report_type: str = "event",
                            event_id: Optional[int] = None,
                            now: Optional[datetime] = None) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO push_reports
                    (device_key, kind, title, message, detail, report_type, event_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (device_key, kind, title, message,
                 json.dumps(detail or {}, ensure_ascii=False),
                 report_type, event_id,
                 (now or datetime.now()).isoformat(timespec="seconds")),
            )
            return int(cur.lastrowid)

    def pending_push_reports(self, report_type: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM push_reports"
        args: list = []
        if report_type:
            sql += " WHERE report_type=?"
            args.append(report_type)
        sql += " ORDER BY id ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def pending_threshold_reports(self) -> list[dict]:
        """尚未推送的耗材阈值信息，供报告生成时写入「耗材阈值提醒」章节。"""
        return self.pending_push_reports(report_type="threshold")

    def delete_push_report(self, report_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM push_reports WHERE id=?", (int(report_id),))

    def clear_push_reports(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM push_reports")

    def reset_push_state(self) -> None:
        """总开关重新开启时回到初始记录状态（不补推关闭期间的任何报告）。"""
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute("DELETE FROM push_reports")
            conn.execute("UPDATE events SET notified=2 WHERE notified=0")
            # 离线计数与已通知标记清零，从初始状态重新开始记录
            conn.execute(
                "UPDATE device_state SET consecutive_offline=0, notified_offline=0, "
                "recovered_at=NULL, updated_at=?", (now,)
            )
            conn.execute(
                "DELETE FROM meta WHERE key IN ('consumable_reminded', 'last_heartbeat', "
                "'push_quiet_cleared')"
            )

    # ---------- meta（心跳等） ----------
    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---------- 清理 ----------
    def prune(self) -> None:
        if self.retention_days <= 0:
            return
        cutoff = (datetime.now() - timedelta(days=self.retention_days)).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute("DELETE FROM checks WHERE checked_at < ?", (cutoff,))
            conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            # 设备状态同样会随设备删除/改名变成永久残留（档案级与 |src: 来源级行）。
            # 活跃设备每轮检测都会刷新 updated_at，不受影响。
            conn.execute(
                "DELETE FROM device_state WHERE updated_at IS NULL OR updated_at < ?", (cutoff,)
            )
            conn.execute("DELETE FROM push_reports WHERE created_at < ?", (cutoff,))
        log.debug("已清理 %s 天前的历史记录", self.retention_days)

    # ---------- 设备档案 ----------
    def all_profiles(self) -> list:
        from .profiles import DeviceProfile

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM device_profiles ORDER BY group_name, display_name").fetchall()
            return [DeviceProfile.from_row(r) for r in rows]

    def save_profile(self, key: str, display_name: str, group: str, ignored: bool,
                     offline_threshold: Optional[int], muted: bool, raw_name: str = "",
                     muted_until: Optional[str] = None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO device_profiles
                    (canonical_key, display_name, group_name, ignored, offline_threshold,
                     muted, muted_until, raw_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    display_name=excluded.display_name, group_name=excluded.group_name,
                    ignored=excluded.ignored, offline_threshold=excluded.offline_threshold,
                    muted=excluded.muted, muted_until=excluded.muted_until,
                    raw_name=excluded.raw_name,
                    updated_at=excluded.updated_at
                """,
                (key, display_name, group, 1 if ignored else 0, offline_threshold,
                 1 if muted else 0, muted_until, raw_name, now, now),
            )

    def update_profiles(self, keys: list[str], changes: dict) -> int:
        """按档案主键批量更新指定列，返回受影响行数。

        只写 changes 里出现的列：批量配置必须做到"没填的项保持原值"，
        逐条调用 save_profile 会把未填字段一起覆盖回默认值。
        列名走白名单，值全部参数绑定，keys 去重由调用方负责。
        """
        cols = [c for c in changes if c in PROFILE_WRITABLE]
        keys = list(dict.fromkeys(k for k in keys if k))
        if not keys or not cols:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        assignments = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
        params = [changes[c] for c in cols] + [now, *keys]
        placeholders = ",".join("?" for _ in keys)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE device_profiles SET {assignments} "
                f"WHERE canonical_key IN ({placeholders})",
                params,
            )
            return int(cur.rowcount or 0)

    def set_profile_groups(self, groups: dict[str, str]) -> int:
        """按云端房间同步档案分组（只改 group_name）。

        每次检测/打开设备页都会调用，但只在值真的变化时才写，避免无意义的
        WAL 写入。分组是只读镜像：手改会在下一轮被云端值覆盖。
        """
        if not groups:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.executemany(
                "UPDATE device_profiles SET group_name=?, updated_at=? "
                "WHERE canonical_key=?",
                [(group, now, key) for key, group in groups.items()],
            )
            return int(cur.rowcount or 0)

    def delete_profile(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM device_profiles WHERE canonical_key=?", (key,))
            conn.execute("DELETE FROM name_aliases WHERE canonical_key=?", (key,))

    def save_name_alias(self, provider: str, did: str, source_name: str, canonical_key: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO name_aliases (provider, did, source_name, canonical_key, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, did) DO UPDATE SET
                    source_name=excluded.source_name,
                    canonical_key=excluded.canonical_key
                """,
                (provider, did, source_name, canonical_key, datetime.now().isoformat(timespec="seconds")),
            )

    def all_name_aliases(self, provider: Optional[str] = None) -> list[dict]:
        with self._connect() as conn:
            if provider:
                rows = conn.execute(
                    "SELECT * FROM name_aliases WHERE provider=?", (provider,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM name_aliases").fetchall()
            return [dict(r) for r in rows]

    # ---------- 运行时设置（Web 配置，热生效） ----------
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def delete_setting(self, key: str) -> None:
        """删除 Web 覆盖值，回到 config.yaml / 环境变量的值"""
        with self._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))

    def all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    # ---------- 用户 ----------
    def get_user(self, username: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            return dict(row) if row else None

    def has_any_user(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            return row is not None

    def save_user(self, username: str, password_hash: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash",
                (username, password_hash, datetime.now().isoformat(timespec="seconds")),
            )

    def delete_all_users(self) -> None:
        """清空账号表：忘记密码时的唯一恢复手段（后台无找回入口）。

        清空后 has_any_user() 为 False，首次访问会重新走初始化流程并打印新令牌。
        """
        with self._connect() as conn:
            conn.execute("DELETE FROM users")
