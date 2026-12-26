# -*- coding: utf-8 -*-
"""A 组：v7 笔信号单独基线（修确认时点后，无环境/质量过滤）。

确认口径（与旧 v7 的根本差异）：
- 旧 v7：全量历史算完后拿最终笔列表，锚点落回笔起点 +2 根倒推成交，
  未确认向上笔也发买入提示。
- A 组：逐根重放。买入确认 = 底分型定型那一根，即向下笔 is_sure 翻真
  （或以该底为起点的向上虚笔首次出现，取两者较早者）；卖出镜像 =
  顶分型定型（向上笔翻真 / 向下虚笔首次出现）。
  注意：向上笔本身翻真意味着顶分型已定型、笔已走完，在那时买入是
  「笔走完才给信号」，故不作为买入触发，只记事件备查。
- 未确认虚笔只记预警事件（events.csv），不开仓；
- 结构止损 = 底分型锚点价（向上笔起点价），broker 再做 5% 上限封顶；
- 成交由 broker 统一：确认日收盘后信号，次日开盘成交。
"""
from __future__ import annotations

import pandas as pd

from .broker import Broker, BrokerResult, normalize_bars
from .config import BacktestConfig
from .events import Signal, StructureEvent
from .replay import replay_bars


def signals_from_events(code: str, timeframe: str,
                        events: list[StructureEvent]) -> list[Signal]:
    """从笔事件生成买卖信号，同一锚点只触发一次。"""
    bi_events = [e for e in events if e.kind == "bi"]
    # 锚点时间 -> 该锚点出发的笔事件（向上笔锚点=底， 向下笔锚点=顶）
    signals: list[Signal] = []
    fired_buy_anchors: set[str] = set()
    fired_sell_anchors: set[str] = set()

    # 候选触发点：(确认根索引, 动作, 锚点时间, 锚点价, 事件键, 确认延迟)
    triggers: list[tuple[int, str, str, float | None, str, int | None, str]] = []
    for ev in bi_events:
        if ev.direction == "down" and ev.confirm_idx is not None:
            # 向下笔翻真 = 底分型定型，锚点为其终点（底）
            triggers.append((ev.confirm_idx, "buy", ev.end_time, ev.end_price,
                             ev.key, ev.confirm_delay_bars, "bottom_fractal_confirmed"))
        elif ev.direction == "up" and ev.confirm_idx is not None:
            # 向上笔翻真 = 顶分型定型，锚点为其终点（顶）
            triggers.append((ev.confirm_idx, "sell", ev.end_time, ev.end_price,
                             ev.key, ev.confirm_delay_bars, "top_fractal_confirmed"))
        elif ev.direction == "up" and ev.candidate_idx is not None:
            # 向上虚笔首次出现：其起点底分型可能已定型但向下笔事件未被尾部捕获时兜底。
            # 仅当该虚笔后来确认或仍存续（未失效）才算数，避免噪声虚笔触发。
            if ev.state in ("confirmed", "candidate"):
                triggers.append((ev.candidate_idx, "buy", ev.anchor_time, ev.anchor_price,
                                 ev.key, None, "up_virtual_bi_first_seen"))
        elif ev.direction == "down" and ev.candidate_idx is not None:
            if ev.state in ("confirmed", "candidate"):
                triggers.append((ev.candidate_idx, "sell", ev.anchor_time, ev.anchor_price,
                                 ev.key, None, "down_virtual_bi_first_seen"))

    for confirm_idx, action, anchor_time, anchor_price, key, delay, reason in sorted(triggers):
        fired = fired_buy_anchors if action == "buy" else fired_sell_anchors
        if anchor_time in fired:
            continue
        fired.add(anchor_time)
        signals.append(Signal(
            code=code, timeframe=timeframe.upper(), group="A", action=action,
            confirm_idx=confirm_idx, confirm_time="",  # 由调用方按 df 补
            anchor_time=anchor_time, anchor_price=anchor_price,
            structure_stop=anchor_price if action == "buy" else None,
            reason=reason, event_key=key, confirm_delay_bars=delay,
        ))
    signals.sort(key=lambda s: s.confirm_idx)
    return signals


def run_group_a(code: str, timeframe: str, df: pd.DataFrame,
                config: BacktestConfig | None = None,
                events: list[StructureEvent] | None = None
                ) -> tuple[BrokerResult, list[StructureEvent], list[Signal]]:
    df = normalize_bars(df)
    if events is None:
        events = replay_bars(code, timeframe, df)
    signals = signals_from_events(code, timeframe, events)
    for sig in signals:
        if 0 <= sig.confirm_idx < len(df):
            sig.confirm_time = str(df.loc[sig.confirm_idx, "time"])
    result = Broker(config).run(code, timeframe.upper(), df, signals)
    return result, events, signals
