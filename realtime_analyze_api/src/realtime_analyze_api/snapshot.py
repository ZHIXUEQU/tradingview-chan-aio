"""把 realtime_api 推来的完整结果裁剪成规则需要的最小快照。

输入是和浏览器收到的同一份 JSON（RealtimeResult）：
  symbol / resolution / version / summary / raw_kline_list / bi_list / zs_list / bsp_list
有些字段在 Rust 里是可空的（买卖点 is_sure、各种 time / price），这里统一容错。

裁剪时顺手把买卖点所属的笔（起点、方向、是否确认）“内联”进买卖点里：
买卖点的稳定标识要靠它所属笔的起点时间，而那一笔可能不在最近 N 笔里。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .timeutil import UTC, parse_et


class SnapshotError(ValueError):
    """快照缺少必要字段或格式不对。"""


def norm_dir(value: object) -> str | None:
    """'Up' / 'DOWN' / 'up' ... -> 'up' / 'down'；认不出来返回 None。"""
    text = str(value or "").strip().lower()
    if text.startswith("up") or text in ("1", "long", "rise"):
        return "up"
    if text.startswith("down") or text in ("-1", "short", "fall"):
        return "down"
    return None


def _float(value: object) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: object) -> bool | None:
    return None if value is None else bool(value)


def _norm_bi(raw: dict[str, Any], position: int) -> dict[str, Any]:
    return {
        "idx": int(raw.get("idx", position)),
        "dir": norm_dir(raw.get("dir")),
        "is_sure": bool(raw.get("is_sure")),
        "begin_time": raw.get("begin_time"),
        "end_time": raw.get("end_time"),
        "begin_price": _float(raw.get("begin_price")),
        "end_price": _float(raw.get("end_price")),
    }


def trim_snapshot(
    raw: dict[str, Any], *, tail_bars: int = 5, tail_bi: int = 30, tail_bsp: int = 10
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SnapshotError("快照不是 JSON 对象")
    symbol = str(raw.get("symbol") or "").strip()
    level = str(raw.get("resolution") or raw.get("level") or "").strip().lower()
    if not symbol or not level:
        raise SnapshotError("缺少 symbol 或 resolution")

    klines = raw.get("raw_kline_list")
    if not isinstance(klines, list) or not klines:
        raise SnapshotError("raw_kline_list 为空")
    last = klines[-1]
    last_bar_et = last.get("time") if isinstance(last, dict) else None
    last_bar_at = parse_et(last_bar_et)
    if last_bar_at is None:
        raise SnapshotError(f"最后一根 K 线的时间无法解析：{last_bar_et!r}")

    bars = [
        {
            "time": bar.get("time"),
            "open": _float(bar.get("open")),
            "high": _float(bar.get("high")),
            "low": _float(bar.get("low")),
            "close": _float(bar.get("close")),
            "volume": _float(bar.get("volume")),
        }
        for bar in klines[-tail_bars:]
        if isinstance(bar, dict)
    ]

    bi_all = [_norm_bi(b, pos) for pos, b in enumerate(raw.get("bi_list") or []) if isinstance(b, dict)]
    bi_by_idx = {b["idx"]: b for b in bi_all}

    bsp_entries: list[dict[str, Any]] = []
    for b in (raw.get("bsp_list") or [])[-tail_bsp:]:
        if not isinstance(b, dict):
            continue
        bi = bi_by_idx.get(b.get("bi_idx"))
        if bi is None:
            continue  # 找不到所属的笔，没法生成稳定标识，跳过
        bsp_entries.append(
            {
                "idx": b.get("idx"),
                "bi_idx": b.get("bi_idx"),
                "time": b.get("time"),
                "price": _float(b.get("price")),
                "is_buy": bool(b.get("is_buy")),
                "types": [str(t) for t in (b.get("types") or [])],
                "is_sure": _bool_or_none(b.get("is_sure")),
                "bi_dir": bi["dir"],
                "bi_begin_time": bi["begin_time"],
                "bi_end_time": bi["end_time"],
                "bi_is_sure": bi["is_sure"],
            }
        )

    version = raw.get("version")
    return {
        "symbol": symbol,
        "level": level,
        "version": int(version) if isinstance(version, (int, float)) else None,
        "last_bar_et": last_bar_et,
        "last_bar_at": last_bar_at.astimezone(UTC).isoformat(),
        "last_close": _float(last.get("close")),
        "summary": raw.get("summary") if isinstance(raw.get("summary"), dict) else {},
        "bars": bars,
        "bi": bi_all[-tail_bi:],
        "bsp": bsp_entries,
    }


def last_bar_at(snap: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(snap["last_bar_at"])
