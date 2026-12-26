"""消息正文（纯文本，发 Telegram 用）。所有函数都是纯函数，方便测试和回放。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .timeutil import et_short, fmt_dual, parse_et

# 买卖点类型 -> 一/二/三类。T3A、T3B 都显示为“三”；没见过的类型（如 T1P、T2S）原样显示。
TYPE_NAMES = {"T1": "一", "T2": "二", "T3A": "三", "T3B": "三"}


def dir_cn(direction: str | None) -> str:
    return {"up": "向上", "down": "向下"}.get(direction or "", "未知方向")


def arrow(direction: str | None) -> str:
    return {"up": "▲", "down": "▼"}.get(direction or "", "•")


def price(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def bsp_label(types: list[str], is_buy: bool) -> str:
    """['T2','T3B'] + 买 -> '二买+三买 (T2,T3B)'；['T1'] + 卖 -> '一卖 (T1)'。"""
    side = "买" if is_buy else "卖"
    names: list[str] = []
    for item in types:
        name = f"{TYPE_NAMES.get(item.upper(), item)}{side}"
        if name not in names:
            names.append(name)
    label = "+".join(names) if names else f"买卖点{side}"
    return f"{label} ({','.join(types)})" if types else label


def _head(prefix: str, snap: dict[str, Any]) -> str:
    return f"{prefix}{snap['symbol']} {snap['level']}"


def _now_line(snap: dict[str, Any], extra_tz: str) -> str:
    moment = datetime.fromisoformat(snap["last_bar_at"])
    return f"当前价 {price(snap.get('last_close'))}，{fmt_dual(moment, extra_tz)}"


def bi_message(
    prefix: str, extra_tz: str, snap: dict[str, Any], items: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> str:
    """一笔（或补数据后同时确认的几笔）已确认，并合并“下一笔开始”。"""
    lines = [_head(prefix, snap)]
    for bi, _next in items:
        begin, end = parse_et(bi.get("begin_time")), parse_et(bi.get("end_time"))
        span = f"{et_short(begin)} → {et_short(end)}" if begin and end else "时间未知"
        lines.append(
            f"{arrow(bi['dir'])} {dir_cn(bi['dir'])}笔确认（美东 {span}），"
            f"{price(bi.get('begin_price'))} → {price(bi.get('end_price'))}"
        )
    nxt = items[-1][1]
    if nxt:
        lines.append(
            f"{arrow(nxt.get('dir'))} {dir_cn(nxt.get('dir'))}笔开始（未确认），自 {price(nxt.get('begin_price'))}"
        )
    lines.append(_now_line(snap, extra_tz))
    return "\n".join(lines)


def bsp_message(
    prefix: str,
    extra_tz: str,
    snap: dict[str, Any],
    ntype: str,
    bsp: dict[str, Any],
    *,
    warned: bool = False,
) -> str:
    """买卖点：warning=预警(未确认)，confirmed=已确认，cancelled=撤销。bsp 是事件 payload。"""
    label = bsp_label(bsp.get("types") or [], bool(bsp.get("is_buy")))
    formed = parse_et(bsp.get("time"))
    last = datetime.fromisoformat(snap["last_bar_at"])
    lines = [_head(prefix, snap)]
    if ntype == "warning":
        lines.append(f"⚠️ 预警（未确认）{label}")
    elif ntype == "confirmed":
        lines.append(f"✅ 已确认 {label}" + ("（此前已预警）" if warned else ""))
    else:
        lines.append(f"❌ 撤销 {label}：此前预警的买卖点已经消失")
    if formed:
        lines.append(f"形成：{fmt_dual(formed, extra_tz)}，价格 {price(bsp.get('price'))}")
    lines.append(_now_line(snap, extra_tz))
    if formed and ntype != "cancelled":
        minutes = max(0, int((last - formed).total_seconds() // 60))
        lines[-1] += f"，距形成 {minutes} 分钟"
    return "\n".join(lines)


def bi_warn_message(prefix: str, extra_tz: str, snap: dict[str, Any], bi: dict[str, Any]) -> str:
    """虚笔预警：未确认笔的起点分型开始形成时推一次，标注未确认，与笔确认明确区分。"""
    fractal = "底分型" if bi.get("dir") == "up" else "顶分型"
    begin = parse_et(bi.get("begin_time"))
    when = f"美东 {et_short(begin)}" if begin else "时间未知"
    lines = [
        _head(prefix, snap),
        f"⚠️ 虚笔预警（未确认）{arrow(bi.get('dir'))} {dir_cn(bi.get('dir'))}笔形成中，"
        f"{fractal}自 {when}，{price(bi.get('begin_price'))}",
        _now_line(snap, extra_tz),
    ]
    return "\n".join(lines)
