"""时间工具：快照里的时间都是美东墙钟的无时区字符串，统一在这里转成真实时刻。"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

_FORMATS = ("%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")
_TZ_LABELS = {"Asia/Shanghai": "北京", "Asia/Tokyo": "东京", "UTC": "UTC"}


def parse_et(text: object) -> datetime | None:
    """'2026/12/10 09:33'（美东墙钟）-> 带时区的 UTC datetime；解析不了返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    value = text.strip()
    for fmt in _FORMATS:
        try:
            naive = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=ET).astimezone(UTC)
    return None


def et_short(moment: datetime) -> str:
    """'12/10 09:33'（美东）。"""
    return moment.astimezone(ET).strftime("%m/%d %H:%M")


def fmt_dual(moment: datetime, extra_tz: str) -> str:
    """'美东 12/10 09:33（北京 12/10 22:33）'。夏令时由 zoneinfo 自动处理。"""
    base = f"美东 {et_short(moment)}"
    if not extra_tz:
        return base
    try:
        zone = ZoneInfo(extra_tz)
    except Exception:  # noqa: BLE001 - 时区名写错时退回只显示美东
        return base
    label = _TZ_LABELS.get(extra_tz, extra_tz)
    return f"{base}（{label} {moment.astimezone(zone).strftime('%m/%d %H:%M')}）"
