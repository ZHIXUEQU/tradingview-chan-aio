# -*- coding: utf-8 -*-
"""F 组：v8 梯子为主体（B 组规则原样），v7/v6 三项辅助叠加。

- F1 入场时机微调：B 入场信号后等向上笔起点确认（底分型定型，
  即 A 组 buy 触发口径；不用向上笔 is_sure 翻真——那意味着顶分型
  已定型、笔已走完）。窗口 f1_window 根内已有确认则不延迟；
  否则等窗口内第一次确认；窗口内无确认时默认不丢信号、
  延迟到窗口末根开仓（f1_drop=True 时改为放弃并记影子）。
- F2 中枢否决：入场时价格贴近中枢上沿压力未突破
  （quality 否决 near_zg_pressure_unconfirmed_breakout）→ 跳过本次
  入场（本轮 B 周期内不再入场，等 B 离场信号后恢复），影子统计。
- F3 离场加权：持仓中出现向下笔起点确认（顶分型定型，A 组 sell
  触发）且收盘跌破蓝梯子下沿（触发根或其后 5 根内）→ 提前离场，
  reason=exit_f3_down_bi_below_blue 单独统计；离场后本轮 B 周期内
  不再入场，避免同趋势反复进出。
每项独立开关（config.f1_enabled 等），变体标签 F/F1/F2/F3/F12/F13/F23
用于定位单项增量。成交仍走 broker 统一口径（次日开盘）。
"""
from __future__ import annotations

import pandas as pd

from .broker import Broker, BrokerResult, next_day_open_idx, normalize_bars
from .config import BacktestConfig
from .events import Signal, StructureEvent
from .quality import grade_quality
from .replay import replay_bars
from .strategy_a_v7 import signals_from_events
from .strategy_b_v8 import prepare_indicators, signals_from_bars


def _shadow(code, tf, group, sig, df, exit_confirm_idx, cfg, filter_reason):
    """被 F2 跳过 / F1 放弃信号的假设成绩：原信号次日开盘买、
    对应 B 离场信号次日开盘卖（无离场则期末收盘），含滑点手续费。"""
    entry_idx = next_day_open_idx(df, sig.confirm_idx)
    if entry_idx is None:
        return None
    slip = cfg.slippage_for(code)
    entry = float(df.loc[entry_idx, "open"]) * (1 + slip)
    exit_idx = next_day_open_idx(df, exit_confirm_idx) if exit_confirm_idx is not None else None
    if exit_idx is None:
        exit_price = float(df.loc[len(df) - 1, "close"])
        exit_time = str(df.loc[len(df) - 1, "time"])
    else:
        exit_price = float(df.loc[exit_idx, "open"]) * (1 - slip)
        exit_time = str(df.loc[exit_idx, "time"])
    fees = (entry + exit_price) * cfg.fee_rate
    return {"code": code, "timeframe": tf, "group": group,
            "filter_reason": filter_reason, "quality_grade": "",
            "confirm_idx": sig.confirm_idx, "confirm_time": sig.confirm_time,
            "anchor_time": sig.anchor_time, "anchor_price": sig.anchor_price,
            "entry_time": str(df.loc[entry_idx, "time"]), "entry_price": entry,
            "exit_time": exit_time, "exit_price": exit_price,
            "hypo_pnl_pct": (exit_price - entry - fees) / entry * 100}


def run_group_f(code, timeframe, df, config=None, events=None, variant="F"):
    cfg = config or BacktestConfig()
    df = normalize_bars(df)
    tf = timeframe.upper()
    if events is None:
        events = replay_bars(code, tf, df)
    data = prepare_indicators(df)
    b_signals = signals_from_bars(code, tf, df)
    triggers = signals_from_events(code, tf, events)
    buy_confirm = sorted(s.confirm_idx for s in triggers if s.action == "buy")
    sell_confirm = sorted(s.confirm_idx for s in triggers if s.action == "sell")

    signals: list[Signal] = []
    shadow: list[dict] = []
    in_position = False      # F 信号层持仓
    cycle_blocked = False    # 本轮 B 周期已跳过/提前离场，等 B sell 后恢复
    entry_confirm_idx: int | None = None

    def emit_sell(idx, reason):
        signals.append(Signal(
            code=code, timeframe=tf, group=variant, action="sell",
            confirm_idx=idx, confirm_time=str(df.loc[idx, "time"]),
            anchor_idx=idx, anchor_time=str(df.loc[idx, "time"]),
            anchor_price=float(df.loc[idx, "close"]), reason=reason,
            event_key=f"{variant}|{reason}|{df.loc[idx, 'time']}"))

    # F3 候选离场根：向下笔确认根起 5 根内收盘跌破蓝下沿的最早一根
    f3_exit_at: dict[int, int] = {}  # 离场根 -> 触发确认根
    if cfg.f3_enabled:
        for c in sell_confirm:
            for i in range(c, min(c + 6, len(data))):
                if float(data.loc[i, "close"]) < float(data.loc[i, "blue_lower"]):
                    f3_exit_at.setdefault(i, c)
                    break

    timeline = sorted([(s.confirm_idx, 1, s) for s in b_signals] +
                      [(i, 0, None) for i in f3_exit_at])
    for idx, kind, sig in timeline:
        if kind == 0:  # F3 提前离场候选（同根先于 B 信号处理）
            if in_position and entry_confirm_idx is not None and idx > entry_confirm_idx:
                emit_sell(idx, "exit_f3_down_bi_below_blue")
                in_position = False
                cycle_blocked = True
            continue
        if sig.action == "sell":
            if in_position:
                signals.append(Signal(**{**sig.__dict__, "group": variant}))
                in_position = False
            cycle_blocked = False
            continue
        # B 入场信号
        if in_position or cycle_blocked:
            continue
        # F2 中枢上沿压力否决
        if cfg.f2_enabled:
            price = float(df.loc[idx, "close"])
            _q, qreason, _zg, _zd, _rr = grade_quality(
                events, idx, price, sig.structure_stop, "",
                rr_enabled=False)
            if qreason == "near_zg_pressure_unconfirmed_breakout":
                nxt_sell = next((s.confirm_idx for s in b_signals
                                 if s.action == "sell" and s.confirm_idx > idx), None)
                rec = _shadow(code, tf, variant, sig, df, nxt_sell, cfg,
                              "f2_zs_upper_pressure_veto")
                if rec:
                    shadow.append(rec)
                cycle_blocked = True
                continue
        # F1 入场等向上笔起点确认
        entry_idx = idx
        delay = 0
        if cfg.f1_enabled:
            w = cfg.f1_window
            if not any(idx - w <= c <= idx for c in buy_confirm):
                future = [c for c in buy_confirm if idx < c <= idx + w]
                if future:
                    entry_idx = future[0]
                elif cfg.f1_drop:
                    nxt_sell = next((s.confirm_idx for s in b_signals
                                     if s.action == "sell" and s.confirm_idx > idx), None)
                    rec = _shadow(code, tf, variant, sig, df, nxt_sell, cfg,
                                  "f1_no_up_bi_confirm_dropped")
                    if rec:
                        shadow.append(rec)
                    cycle_blocked = True
                    continue
                else:
                    entry_idx = min(idx + w, len(df) - 1)
                delay = entry_idx - idx
        signals.append(Signal(**{
            **sig.__dict__, "group": variant,
            "confirm_idx": entry_idx,
            "confirm_time": str(df.loc[entry_idx, "time"]),
            "reason": sig.reason + (f"+f1_delay{delay}" if delay else ""),
            "confirm_delay_bars": delay if cfg.f1_enabled else None,
        }))
        in_position = True
        entry_confirm_idx = entry_idx

    signals.sort(key=lambda s: s.confirm_idx)
    result = Broker(cfg).run(code, tf, df, signals)
    return result, events, signals, shadow
