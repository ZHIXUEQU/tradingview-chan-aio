# -*- coding: utf-8 -*-
"""综合决策流水线（C/D/E 共用）：环境→质量→触发，感知持仓。

- C: 环境多头过滤 + v7 笔触发，离场同 A（顶分型/止损 broker）。
- D: C + 质量分级/否决/盈亏比（C级允许单独统计）。
- E: D + 分档离场（环境转空 / 结构卖点+跌破蓝下沿 / 否决位置向下笔），
  硬止损仍由 broker 执行；每档 reason 前缀 exit_tier* 分别统计。
被过滤买入信号记影子记录，假设成绩按 A 组式离场（下一卖出触发次日开盘，
不含止损）估算，用于验证过滤是否误杀。
"""
from __future__ import annotations
import pandas as pd
from .broker import Broker, BrokerResult, next_day_open_idx, normalize_bars
from .config import BacktestConfig
from .environment import classify_environment
from .events import Signal, StructureEvent
from .quality import grade_quality, recent_bsp
from .replay import replay_bars
from .strategy_a_v7 import signals_from_events


def _shadow(code, tf, group, sig, df, sell_triggers, cfg, filter_reason, quality=""):
    entry_idx = next_day_open_idx(df, sig.confirm_idx)
    if entry_idx is None:
        return None
    slip = cfg.slippage_for(code)
    entry = float(df.loc[entry_idx, "open"]) * (1 + slip)
    exit_idx = None
    for s in sell_triggers:
        if s.confirm_idx > sig.confirm_idx:
            exit_idx = next_day_open_idx(df, s.confirm_idx)
            break
    if exit_idx is None:
        exit_price = float(df.loc[len(df)-1, "close"])
        exit_time = str(df.loc[len(df)-1, "time"])
    else:
        exit_price = float(df.loc[exit_idx, "open"]) * (1 - slip)
        exit_time = str(df.loc[exit_idx, "time"])
    fees = (entry + exit_price) * cfg.fee_rate
    pnl_pct = (exit_price - entry - fees) / entry * 100
    return {"code": code, "timeframe": tf, "group": group,
            "filter_reason": filter_reason, "quality_grade": quality,
            "confirm_idx": sig.confirm_idx, "confirm_time": sig.confirm_time,
            "anchor_time": sig.anchor_time, "anchor_price": sig.anchor_price,
            "entry_time": str(df.loc[entry_idx, "time"]), "entry_price": entry,
            "exit_time": exit_time, "exit_price": exit_price,
            "hypo_pnl_pct": pnl_pct}


def run_pipeline(code, timeframe, df, group, config=None, events=None):
    cfg = config or BacktestConfig()
    df = normalize_bars(df)
    tf = timeframe.upper()
    if events is None:
        events = replay_bars(code, tf, df)
    env = classify_environment(df, chase_pct=cfg.chase_pct)
    triggers = signals_from_events(code, tf, events)
    for s in triggers:
        if 0 <= s.confirm_idx < len(df):
            s.confirm_time = str(df.loc[s.confirm_idx, "time"])
    sells = [s for s in triggers if s.action == "sell"]
    signals: list[Signal] = []
    shadow: list[dict] = []
    conflicts: list[dict] = []
    in_position = False
    seen_keys: set[str] = set()

    # E 组离场候选事件（确认根 -> reason），持仓时最早者触发
    exit_candidates: dict[int, str] = {}
    if group == "E":
        for i in range(1, len(env)):
            if env.loc[i, "env_grade"] == "bear" and env.loc[i-1, "env_grade"] != "bear" \
               and float(env.loc[i, "close"]) < float(env.loc[i, "yellow_lower"]):
                exit_candidates.setdefault(i, "exit_tier2_env_bear")
            if float(env.loc[i, "close"]) < float(env.loc[i, "blue_lower"]) and \
               recent_bsp(events, i, "sell", within=5):
                exit_candidates.setdefault(i, "exit_tier3_bsp_sell_below_blue")

    timeline = sorted([(s.confirm_idx, "trigger", s) for s in triggers] +
                      [(i, "exit", r) for i, r in exit_candidates.items()])
    for idx, kind, obj in timeline:
        if kind == "exit":
            if in_position:
                signals.append(Signal(code=code, timeframe=tf, group=group, action="sell",
                    confirm_idx=idx, confirm_time=str(df.loc[idx, "time"]),
                    anchor_idx=idx, anchor_time=str(df.loc[idx, "time"]),
                    anchor_price=float(df.loc[idx, "close"]), reason=obj,
                    event_key=f"{group}|{obj}|{df.loc[idx,'time']}"))
                in_position = False
            continue
        sig = obj
        if sig.action == "sell":
            if in_position:
                reason = sig.reason
                if group == "E":
                    price = float(df.loc[idx, "close"]) if idx < len(df) else 0
                    q, qr, *_ = grade_quality(events, idx, price, sig.anchor_price,
                                              str(env.loc[idx, "env_grade"]) if idx < len(env) else "")
                    if q == "veto":
                        reason = "exit_tier4_veto_down_bi"
                signals.append(Signal(**{**sig.__dict__, "group": group, "reason": reason}))
                in_position = False
            continue
        # buy trigger
        key = f"{code}|buy|{sig.anchor_time}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        if in_position:
            conflicts.append({"code": code, "timeframe": tf, "group": group,
                              "confirm_idx": idx, "reason": "already_in_position"})
            continue
        env_grade = str(env.loc[idx, "env_grade"]) if idx < len(env) else "neutral"
        chase = bool(env.loc[idx, "chase_far"]) if idx < len(env) else False
        price = float(df.loc[idx, "close"]) if idx < len(df) else (sig.anchor_price or 0)
        quality, qreason, zg, zd, rr = grade_quality(
            events, idx, price, sig.structure_stop, env_grade,
            rr_enabled=cfg.rr_enabled, rr_min=cfg.rr_min)
        filt = None
        if env_grade != "bull":
            filt = f"env_{env_grade}"
        elif chase:
            filt = "chase_far_above_blue"
        elif group in ("D", "E") and quality == "veto":
            filt = f"quality_veto:{qreason}"
        if filt:
            rec = _shadow(code, tf, group, sig, df, sells, cfg, filt, quality)
            if rec:
                shadow.append(rec)
            conflicts.append({"code": code, "timeframe": tf, "group": group,
                              "confirm_idx": idx, "reason": filt})
            continue
        signals.append(Signal(**{**sig.__dict__, "group": group,
                                 "env_grade": env_grade, "quality_grade": quality,
                                 "quality_reason": qreason}))
        in_position = True
    signals.sort(key=lambda s: s.confirm_idx)
    result = Broker(cfg).run(code, tf, df, signals)
    # 把质量/环境标记带进 trades（broker 按 event_key 对应）
    mark = {s.event_key: s for s in signals if s.action == "buy"}
    for t in result.trades:
        s = mark.get(t.get("event_key"))
        t["env_grade"] = s.env_grade if s else ""
        t["quality_grade"] = s.quality_grade if s else ""
    if result.open_position:
        s = mark.get(result.open_position.get("event_key"))
        result.open_position["quality_grade"] = s.quality_grade if s else ""
    return result, events, signals, shadow, conflicts
