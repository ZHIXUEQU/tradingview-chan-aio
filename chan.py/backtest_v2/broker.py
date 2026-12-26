# -*- coding: utf-8 -*-
"""统一成交与记账：信号确认日收盘后产生 → 次日开盘价成交。

口径（期一拍板）：
- 固定 10 股、一代码同时一仓位；
- 滑点普通 0.05% / 高波动 0.15%，手续费 0.05% 双边；
- 止损位 = max(结构止损, 入场价×(1-5%))；止损距离 <1% 标记噪声区不拦截；
- 离线止损：收盘跌破止损位当日确认，次日开盘执行，跳空额外亏损单独统计；
- 期末未平仓不强制平仓，按最后收盘价记浮动盈亏单独报。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from .config import BacktestConfig
from .events import Signal


def normalize_bars(df: pd.DataFrame) -> pd.DataFrame:
    """统一 K 线列：time/open/high/low/close/volume，升序、去重、重置索引。"""
    out = df.copy()
    out.columns = [str(c).strip().lower() for c in out.columns]
    for cand in ("dt", "datetime", "timestamp", "date"):
        if "time" not in out.columns and cand in out.columns:
            out = out.rename(columns={cand: "time"})
    missing = {"time", "open", "high", "low", "close"} - set(out.columns)
    if missing:
        raise ValueError(f"K线缺少列: {sorted(missing)}")
    out["time"] = pd.to_datetime(out["time"], errors="coerce")
    for c in ("open", "high", "low", "close"):
        out[c] = pd.to_numeric(out[c], errors="coerce")
    if "volume" not in out.columns:
        out["volume"] = 0.0
    out = out.dropna(subset=["time", "open", "high", "low", "close"])
    out = out.sort_values("time").drop_duplicates(subset=["time"], keep="last")
    return out.reset_index(drop=True)


def next_day_open_idx(df: pd.DataFrame, confirm_idx: int) -> Optional[int]:
    """确认根之后、下一个交易日第一根 K 线索引；无则 None。"""
    if confirm_idx < 0 or confirm_idx >= len(df):
        return None
    confirm_date = df.loc[confirm_idx, "time"].date()
    dates = df["time"].dt.date
    later = df.index[dates > confirm_date]
    return int(later[0]) if len(later) else None


@dataclass
class BrokerResult:
    trades: list[dict[str, Any]] = field(default_factory=list)
    open_position: Optional[dict[str, Any]] = None
    ignored_signals: list[dict[str, Any]] = field(default_factory=list)
    holding_bars: int = 0
    total_bars: int = 0


class Broker:
    def __init__(self, config: BacktestConfig | None = None):
        self.cfg = config or BacktestConfig()

    def run(self, code: str, timeframe: str, df: pd.DataFrame,
            signals: list[Signal]) -> BrokerResult:
        df = normalize_bars(df)
        cfg = self.cfg
        result = BrokerResult(total_bars=len(df))
        split_idx = int(len(df) * 2 / 3)
        slip = cfg.slippage_for(code)

        pending: list[tuple[int, Signal]] = []  # (执行根索引, 信号)
        for sig in sorted(signals, key=lambda s: s.confirm_idx):
            exec_idx = next_day_open_idx(df, sig.confirm_idx)
            if exec_idx is None:
                result.ignored_signals.append({**sig.to_row(), "ignore_reason": "no_next_day_bar"})
            else:
                pending.append((exec_idx, sig))
        pending.sort(key=lambda x: x[0])

        position: Optional[dict[str, Any]] = None
        stop_pending = False
        trade_seq = 0
        pi = 0
        for i in range(len(df)):
            # 1) 先执行到期信号（次日开盘）
            while pi < len(pending) and pending[pi][0] == i:
                _, sig = pending[pi]
                pi += 1
                open_price = float(df.loc[i, "open"])
                if sig.action == "buy" and position is None:
                    entry_price = open_price * (1 + slip)
                    cap_stop = entry_price * (1 - cfg.stop_cap_pct)
                    structure_stop = sig.structure_stop
                    stop_price = max(structure_stop, cap_stop) if structure_stop else cap_stop
                    stop_distance = (entry_price - stop_price) / entry_price
                    position = {
                        "code": code, "timeframe": timeframe, "group": sig.group,
                        "entry_idx": i, "entry_time": str(df.loc[i, "time"]),
                        "entry_open": open_price, "entry_price": entry_price,
                        "shares": cfg.shares, "stop_price": stop_price,
                        "structure_stop": structure_stop,
                        "stop_distance_pct": stop_distance * 100,
                        "stop_noise_zone": bool(stop_distance < cfg.stop_min_distance_pct),
                        "entry_reason": sig.reason, "event_key": sig.event_key,
                        "confirm_idx": sig.confirm_idx, "confirm_time": sig.confirm_time,
                        "anchor_time": sig.anchor_time, "anchor_price": sig.anchor_price,
                        "confirm_delay_bars": sig.confirm_delay_bars,
                        "segment": "in_sample" if sig.confirm_idx < split_idx else "out_of_sample",
                        "entry_fee": entry_price * cfg.shares * cfg.fee_rate,
                    }
                    stop_pending = False
                elif sig.action == "sell" and position is not None:
                    trade_seq += 1
                    result.trades.append(self._close(
                        position, i, df, open_price, slip, sig.reason, trade_seq))
                    result.holding_bars += i - position["entry_idx"]
                    position = None
                    stop_pending = False
                else:
                    result.ignored_signals.append(
                        {**sig.to_row(), "ignore_reason": "position_state_mismatch"})
            # 2) 收盘后检查止损（当日确认，次日开盘执行）
            if position is not None and not stop_pending and i >= position["entry_idx"]:
                if float(df.loc[i, "close"]) < position["stop_price"]:
                    stop_sig = Signal(
                        code=code, timeframe=timeframe, group=position["group"],
                        action="sell", confirm_idx=i, confirm_time=str(df.loc[i, "time"]),
                        reason="stop_loss_close_below_stop", event_key=position["event_key"])
                    exec_idx = next_day_open_idx(df, i)
                    if exec_idx is None:
                        result.ignored_signals.append(
                            {**stop_sig.to_row(), "ignore_reason": "stop_no_next_day_bar"})
                    else:
                        # 插入待执行队列并保持顺序
                        pending.insert(pi, (exec_idx, stop_sig))
                        pending[pi:] = sorted(pending[pi:], key=lambda x: x[0])
                        stop_pending = True

        if position is not None:
            last_close = float(df.loc[len(df) - 1, "close"]) if len(df) else position["entry_price"]
            result.holding_bars += max(0, len(df) - 1 - position["entry_idx"])
            result.open_position = {
                **position,
                "last_close": last_close,
                "unrealized_pnl_pct": (last_close / position["entry_price"] - 1) * 100,
                "unrealized_pnl_abs": (last_close - position["entry_price"]) * cfg.shares
                - position["entry_fee"],
            }
        return result

    def _close(self, pos, exit_idx, df, open_price, slip, reason, trade_seq):
        cfg = self.cfg
        exit_price = open_price * (1 - slip)
        exit_fee = exit_price * cfg.shares * cfg.fee_rate
        gross = (exit_price - pos["entry_price"]) * cfg.shares
        net = gross - pos["entry_fee"] - exit_fee
        cost_basis = pos["entry_price"] * cfg.shares + pos["entry_fee"]
        gap_extra_pct = 0.0
        if reason.startswith("stop_loss") and open_price < pos["stop_price"]:
            gap_extra_pct = (pos["stop_price"] - open_price) / pos["entry_price"] * 100
        return {
            **pos,
            "trade_id": trade_seq,
            "exit_idx": exit_idx, "exit_time": str(df.loc[exit_idx, "time"]),
            "exit_open": open_price, "exit_price": exit_price,
            "exit_reason": reason, "exit_fee": exit_fee,
            "holding_bars": exit_idx - pos["entry_idx"],
            "pnl_abs": net, "pnl_pct": net / cost_basis * 100,
            "gross_pnl_pct": (exit_price / pos["entry_price"] - 1) * 100,
            "gap_extra_loss_pct": gap_extra_pct,
        }
