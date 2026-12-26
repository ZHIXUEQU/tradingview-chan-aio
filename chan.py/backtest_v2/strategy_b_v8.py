# -*- coding: utf-8 -*-
"""B 组：v8 蓝黄梯子 + MA55/60/65 单独基线。

规则与现有 user_strategy_v8_byma/backtest_engine.py 一致：
- 多头环境：蓝梯子整体不弱于黄梯子且黄梯子上下沿上行，连续 2 根确认；
- 首次入场：环境确认 + 收盘在蓝梯子内/上方且高于蓝下沿 + 站上 MA55/60/65；
- 重新入场：前 2 根收盘都在蓝下沿下方，当前收盘站回蓝梯子内（环境未结束）；
- 转弱预警：收盘跌破蓝下沿（只记事件，不卖）；
- 止损：收盘跌破蓝下沿且失守 MA55/60/65；
- 趋势离场：蓝梯子完全在黄梯子下方且收盘跌破黄下沿，离场后 8 根冷却。

与旧 v8 的口径差异：旧版信号当根收盘价成交；B 组信号当根收盘确认、
次日开盘成交（broker 统一口径），并计滑点/手续费/止损上限。
指标复用 shared_indicators.compute_byma_indicators，与图上梯子一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

_CHAN_ROOT = Path(__file__).resolve().parent.parent
if str(_CHAN_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT))
from shared_indicators import compute_byma_indicators  # noqa: E402

from .broker import Broker, BrokerResult, normalize_bars  # noqa: E402
from .config import BacktestConfig  # noqa: E402
from .events import Signal  # noqa: E402

BULL_CONFIRM_BARS = 2
REGIME_COOLDOWN_BARS = 8


def prepare_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = compute_byma_indicators(normalize_bars(df))
    out["yellow_rising"] = (
        (out["yellow_upper"] > out["yellow_upper"].shift(1))
        & (out["yellow_lower"] > out["yellow_lower"].shift(1))
    )
    out["blue_over_yellow"] = (
        (out["blue_upper"] >= out["yellow_upper"])
        & (out["blue_lower"] >= out["yellow_lower"])
    )
    out["blue_below_yellow"] = (
        (out["blue_upper"] < out["yellow_upper"])
        & (out["blue_lower"] < out["yellow_lower"])
    )
    out["in_blue_band"] = (out["close"] <= out["blue_upper"]) & (out["close"] >= out["blue_lower"])
    out["above_blue_upper"] = out["close"] > out["blue_upper"]
    out["above_ma"] = (
        (out["close"] > out["ma55"]) & (out["close"] > out["ma60"]) & (out["close"] > out["ma65"])
    )
    out["below_ma"] = (
        (out["close"] < out["ma55"]) & (out["close"] < out["ma60"]) & (out["close"] < out["ma65"])
    )
    bull_ready = out["blue_over_yellow"] & out["yellow_rising"]
    out["bull_confirmed"] = (
        bull_ready.rolling(BULL_CONFIRM_BARS, min_periods=BULL_CONFIRM_BARS)
        .sum().eq(BULL_CONFIRM_BARS).fillna(False)
    )
    out["initial_entry"] = (
        out["bull_confirmed"]
        & (out["in_blue_band"] | out["above_blue_upper"])
        & (out["close"] > out["blue_lower"])
        & out["above_ma"]
    )
    out["reentry"] = (
        (out["close"] > out["blue_lower"])
        & (out["close"].shift(1) < out["blue_lower"].shift(1))
        & (out["close"].shift(2) < out["blue_lower"].shift(2))
    )
    out["entry_ready"] = out["initial_entry"] | out["reentry"]
    out["weaken"] = out["close"] < out["blue_lower"]
    out["stop_state"] = out["weaken"] & out["below_ma"]
    out["exit_trend"] = out["blue_below_yellow"] & (out["close"] < out["yellow_lower"])
    return out


def signals_from_bars(code: str, timeframe: str, df: pd.DataFrame) -> list[Signal]:
    """按 v8 状态机逐根生成信号（信号层持仓状态与 broker 执行解耦）。"""
    data = prepare_indicators(df)
    signals: list[Signal] = []
    in_position = False
    regime_active = False
    cooldown_until = -1
    stop_armed = True
    exit_armed = False

    def emit(action: str, idx: int, reason: str, stop: float | None = None):
        signals.append(Signal(
            code=code, timeframe=timeframe.upper(), group="B", action=action,
            confirm_idx=idx, confirm_time=str(data.loc[idx, "time"]),
            anchor_idx=idx, anchor_time=str(data.loc[idx, "time"]),
            anchor_price=float(data.loc[idx, "close"]),
            structure_stop=stop, reason=reason,
            event_key=f"B|{reason}|{data.loc[idx, 'time']}",
        ))

    for i in range(2, len(data)):
        row = data.loc[i]
        if not bool(row["stop_state"]):
            stop_armed = True
        if not regime_active and bool(row["bull_confirmed"]) and i > cooldown_until:
            regime_active = True
            exit_armed = True
        if regime_active and bool(row["exit_trend"]) and exit_armed:
            if in_position:
                emit("sell", i, "long_exit_trend")
                in_position = False
            exit_armed = False
            regime_active = False
            cooldown_until = i + REGIME_COOLDOWN_BARS
            continue
        if bool(row["stop_state"]) and stop_armed and in_position:
            emit("sell", i, "long_stop_loss_blue_ma")
            in_position = False
            stop_armed = False
            continue
        if regime_active and bool(row["entry_ready"]) and not in_position:
            reason = "reentry_blue_band" if bool(row["reentry"]) else "initial_entry_bull_regime"
            emit("buy", i, reason, stop=float(row["blue_lower"]))
            in_position = True
    return signals


def run_group_b(code: str, timeframe: str, df: pd.DataFrame,
                config: BacktestConfig | None = None
                ) -> tuple[BrokerResult, list[Signal]]:
    df = normalize_bars(df)
    signals = signals_from_bars(code, timeframe, df)
    result = Broker(config).run(code, timeframe.upper(), df, signals)
    return result, signals
