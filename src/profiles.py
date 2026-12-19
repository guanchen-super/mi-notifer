"""设备档案：跨数据源的配置归属

配置（忽略/别名/分组/阈值/静音）存在"设备档案"上，以规范化名称为主键，
与数据源的 did / device_id 无关。切换数据源时按名称自动匹配档案，
匹配不上的设备可手动关联一次，之后永久生效。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from .models import Device

log = logging.getLogger(__name__)

# 设备状态统一存到这个虚拟 provider 名下，使状态跨真实数据源延续
STATE_PROVIDER = "__profile__"

# 名称里用于展示但不属于设备身份的噪声后缀
NOISE_WORDS = [
    "亮度", "功率", "开关", "温度", "湿度", "电量", "电流", "电压",
    "brightness", "power", "temperature", "humidity", "battery",
]

_PAREN_RE = re.compile(r"[（(\[【][^)）\]】]*[)）\]】]")
_SPACE_RE = re.compile(r"[\s_\-—·]+")
_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]")


def canonical_name(name: str) -> str:
    """规范化设备名，作为跨数据源匹配的主键"""
    text = unicodedata.normalize("NFKC", name or "")
    text = _PAREN_RE.sub("", text)
    text = _SPACE_RE.sub("", text)
    text = _PUNCT_RE.sub("", text)
    return text.lower()


def strip_noise(name: str) -> str:
    """去掉常见属性后缀，得到设备主名。

    只有当原始名称里存在明确分隔符（空格/括号/连字符）时才剥离后缀——
    否则"客厅开关""卧室温度"这类完整设备名会被剥成"客厅""卧室"，
    在存在同名档案时造成误匹配。
    """
    key = canonical_name(name)
    normalized = unicodedata.normalize("NFKC", name or "")
    if not re.search(r"[\s_\-—·（(\[【]", normalized):
        return key
    for word in NOISE_WORDS:
        w = canonical_name(word)
        if key.endswith(w) and len(key) > len(w):
            return key[: -len(w)]
    return key


def muted_until_active(value: Optional[str], now: Optional[datetime] = None) -> bool:
    """临时静音是否仍在生效。

    解析失败按"未静音"处理：宁可多推一条，也不要因为脏数据把告警静默掉。
    """
    if not value:
        return False
    try:
        until = datetime.fromisoformat(str(value))
    except ValueError:
        return False
    return (now or datetime.now()) < until


@dataclass
class DeviceProfile:
    canonical_key: str
    display_name: str
    group: str = ""
    ignored: bool = False
    offline_threshold: Optional[int] = None
    muted: bool = False
    raw_name: str = ""
    # 临时静音截止时间（ISO 字符串）。与 muted 的区别：muted 是永久开关，
    # muted_until 用于"换路由/断电测试，先别吵我两小时"这类维护窗口。
    muted_until: Optional[str] = None

    @classmethod
    def from_row(cls, row) -> "DeviceProfile":
        return cls(
            canonical_key=row["canonical_key"],
            display_name=row["display_name"] or row["canonical_key"],
            group=row["group_name"] or "",
            ignored=bool(row["ignored"]),
            offline_threshold=row["offline_threshold"],
            muted=bool(row["muted"]),
            raw_name=row["raw_name"] or "",
            muted_until=row["muted_until"] if "muted_until" in row.keys() else None,
        )


class ProfileResolver:
    """设备 -> 档案的解析器"""

    def __init__(self, storage):
        self.storage = storage

    def _build_index(self) -> tuple[dict, dict, dict]:
        """一次性加载档案与手动关联，避免逐设备查库（N+1）。

        原实现每台设备最多 3 次独立查询（各开一条 SQLite 连接），
        设备多时一次检测就是数百次连接开关。
        """
        profiles = {p.canonical_key: p for p in self.storage.all_profiles()}
        aliases = self.storage.all_name_aliases()
        by_did = {a["did"]: a["canonical_key"] for a in aliases}
        by_name: dict[str, str] = {}
        for a in aliases:
            name = a.get("source_name")
            if name:
                by_name.setdefault(name, a["canonical_key"])
        return profiles, by_did, by_name

    @staticmethod
    def _resolve_indexed(device: Device, profiles: dict, by_did: dict,
                         by_name: dict) -> tuple[Optional[DeviceProfile], str]:
        """返回 (匹配的档案, 匹配方式)

        匹配方式：exact / normalized / noise / alias / manual / unmatched
        """
        # 1) 手动关联优先（用户显式指定，最高可信）
        manual_key = by_did.get(device.did) or by_name.get(device.name)
        if manual_key:
            profile = profiles.get(manual_key)
            if profile:
                return profile, "manual"

        # 2) 规范化名称精确匹配
        key = canonical_name(device.name)
        profile = profiles.get(key)
        if profile:
            return profile, "normalized" if key != device.name else "exact"

        # 3) 去属性后缀匹配
        main = strip_noise(device.name)
        if main != key:
            profile = profiles.get(main)
            if profile:
                return profile, "noise"

        # 4) 名称包含关系（仅在唯一命中时采用，避免误套）
        candidates = [
            p for k, p in profiles.items()
            if k and (k in key or key in k)
        ]
        if len(candidates) == 1:
            return candidates[0], "alias"

        return None, "unmatched"

    def resolve(self, device: Device) -> tuple[Optional[DeviceProfile], str]:
        """单设备解析（兼容入口），内部同样走批量索引"""
        profiles, by_did, by_name = self._build_index()
        return self._resolve_indexed(device, profiles, by_did, by_name)

    def apply(self, devices: list[Device]) -> tuple[list[Device], list[dict]]:
        """把档案应用到设备列表，返回 (过滤后的设备, 匹配报告)"""
        profiles, by_did, by_name = self._build_index()
        kept: list[Device] = []
        report: list[dict] = []
        # 云端房间优先：数据源返回 room_name 时分组以它为准，不再用手填值。
        # 没有房间信息的数据源（如 HA）沿用档案分组，避免整列变空。
        has_room = any(str(getattr(dev, "room", "") or "").strip() for dev in devices)
        group_updates: dict[str, str] = {}
        for dev in devices:
            profile, how = self._resolve_indexed(dev, profiles, by_did, by_name)
            if profile is None:
                # 没有档案也要显示房间：分组是设备属性，不依赖是否已关联
                if has_room:
                    dev.raw["group"] = str(dev.room or "").strip()
                report.append({
                    "did": dev.did, "name": dev.name, "match": how,
                    "profile_key": None, "ignored": False,
                })
                kept.append(dev)
                continue

            if profile.ignored:
                report.append({
                    "did": dev.did, "name": dev.name, "match": how,
                    "profile_key": profile.canonical_key, "ignored": True,
                })
                continue

            # 把档案里的展示信息回写到设备，供报告/通知使用
            dev.raw["profile_key"] = profile.canonical_key
            dev.raw["display_name"] = profile.display_name
            room = str(dev.room or "").strip()
            if has_room and room:
                dev.raw["group"] = room
                if profile.group != room:
                    group_updates[profile.canonical_key] = room
            else:
                dev.raw["group"] = profile.group
            # 永久静音与临时静音合并成一个"当前是否静音"的结论：
            # detector 只认 raw["muted"]，不必知道两种静音的区别。
            dev.raw["muted"] = profile.muted or muted_until_active(profile.muted_until)
            dev.raw["muted_until"] = profile.muted_until
            dev.raw["offline_threshold"] = profile.offline_threshold
            dev.raw["match"] = how
            kept.append(dev)
            report.append({
                "did": dev.did, "name": dev.name, "match": how,
                "profile_key": profile.canonical_key, "ignored": False,
            })
        if group_updates:
            # 只同步非空房间：云端没给房间的设备保留原分组，不主动清空用户数据
            self.storage.set_profile_groups(group_updates)
        return kept, report
