# -*- coding: utf-8 -*-
"""质量层 v6：中枢位置 A/B/C/否决 + 盈亏比约束（方案v2第4节）。"""
from __future__ import annotations
from typing import Optional
from .events import StructureEvent

def active_zs(events: list[StructureEvent], idx: int) -> Optional[StructureEvent]:
    cands = [e for e in events if e.kind == "zs" and e.candidate_idx is not None and e.candidate_idx <= idx]
    return max(cands, key=lambda e: e.candidate_idx) if cands else None

def recent_bsp(events, idx, side, within=30):
    return [e for e in events if e.kind == "bsp" and e.extra.get("bsp_side") == side
            and e.confirm_idx is not None and idx - within <= e.confirm_idx <= idx]

def grade_quality(events, idx, price, structure_stop, env_grade,
                  rr_enabled=True, rr_min=1.5):
    """返回 (grade, reason, zg, zd, rr)。grade: A/B/C/veto。"""
    zs = active_zs(events, idx)
    if zs is None:
        return "B", "no_zs_yet", None, None, None
    zg, zd = float(zs.extra.get("zg", zs.end_price)), float(zs.extra.get("zd", zs.anchor_price))
    if zg <= zd:
        return "B", "zs_invalid_range", zg, zd, None
    pos = (price - zd) / (zg - zd)  # 0=下沿 1=上沿
    buy_bsp = recent_bsp(events, idx, "buy")
    types = " ".join(str(e.extra.get("bsp_types", "")) for e in buy_bsp)
    # 盈亏比：到中枢上沿空间 vs 止损距离（价格已在上沿上方时空间按突破后不设限）
    rr = None
    if structure_stop and price > structure_stop and price < zg:
        rr = (zg - price) / (price - structure_stop)
    if env_grade == "bear" and buy_bsp:
        return "veto", "buy_bsp_in_bear_env", zg, zd, rr
    if 0.85 <= pos <= 1.0:
        return "veto", "near_zg_pressure_unconfirmed_breakout", zg, zd, rr
    if rr_enabled and rr is not None and rr < rr_min and pos > 0.3:
        return "veto", f"rr_below_{rr_min}", zg, zd, rr
    if pos > 1.0:
        # 突破上沿：有三买/二买确认 A，否则 B
        return ("A" if buy_bsp else "B"), "above_zg_breakout", zg, zd, rr
    if pos <= 0.3:
        return ("A" if buy_bsp else "B"), "near_zd", zg, zd, rr
    return "C", "zs_middle", zg, zd, rr
