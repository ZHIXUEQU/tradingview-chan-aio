# -*- coding: utf-8 -*-
"""M_ma60 策略（2027-01-01 定版，七轮变体回测验证：2H +135.5%/-16.0%）。

规则与回测脚本 run_variants6.py / run_variants7.py 口径一致：
- 入场：底分型虚笔（向上笔 candidate 首次出现）推迟 1 根 K 线、
  该根收盘前未失效（invalid_idx > candidate+1 或未失效），触发根收盘
  > MA60 且 > 黄梯子下边缘（2027-01-01 晚加黄下沿过滤：入场时已在
  黄下沿下方会同日触发破黄离场、从未真正持有）；
- F2 否决：入场价贴近中枢上沿压力未突破（quality 否决
  near_zg_pressure_unconfirmed_breakout）→ 跳过本次入场，本段持仓
  周期内不再入场，等离场信号后恢复（同回测 apply_f2）；
- 离场：收盘跌破黄梯子下边缘；虚笔破坏止损（收盘跌破入场虚笔
  底分型最低价 = anchor_idx..入场根 low 最小值）保留，黄下沿优先；
- 预警只记录不离场：持仓中向下笔确认、收盘首次跌破蓝梯子下边缘、
  神奇九转上涨计数（indicators_api._calc_td9_labels 同口径）到 7/8/9，
  每段持仓每类只记首次。

成交仍走 dry-run / broker 统一口径（信号根收盘确认、次一交易日开盘）。
"""
from __future__ import annotations

import pandas as pd

from .broker import normalize_bars
from .events import Signal
from .quality import grade_quality
from .replay import replay_bars
from .strategy_b_v8 import prepare_indicators

GROUP = "M_ma60"


def _virt_buy_triggers(events) -> dict:
    """向上虚笔 candidate+1 触发表（推迟 1 根、未破坏才算）。"""
    buy = {}
    for e in events:
        if e.kind != "bi" or e.candidate_idx is None or e.direction != "up":
            continue
        t = e.candidate_idx + 1
        if e.invalid_idx is not None and e.invalid_idx <= t:
            continue
        buy[t] = e
    return buy


def _down_confirm_triggers(events) -> dict:
    return {e.confirm_idx: e for e in events
            if e.kind == "bi" and e.direction == "down"
            and e.confirm_idx is not None}


def _td_up_counts(df: pd.DataFrame) -> list[int]:
    """神奇九转上涨计数，与 indicators_api._calc_td9_labels 计数口径一致。"""
    closes = df["close"].astype(float).tolist()
    td_up = td_dn = 0
    out = [0] * len(df)
    for i in range(len(df)):
        if i < 4:
            td_up = td_dn = 0
        elif closes[i] > closes[i - 4]:
            td_up += 1
            td_dn = 0
        elif closes[i] < closes[i - 4]:
            td_dn += 1
            td_up = 0
        else:
            td_up = td_dn = 0
        out[i] = td_up
    return out


def run_m_ma60(code, timeframe, df, events=None):
    """返回 (signals, warnings, vetoed)。

    signals: F2 过滤后的 buy/sell Signal 列表（信号层状态机全历史重放）；
    warnings: 预警 dict 列表（confirm_idx/confirm_time/reason/reference_price/
              event_key），只含 F2 未否决入场段内的预警；
    vetoed: F2 否决入场 dict 列表（confirm_time/anchor_price/filter_reason）。
    """
    df = normalize_bars(df)
    tf = timeframe.upper()
    if events is None:
        events = replay_bars(code, tf, df)
    data = prepare_indicators(df)
    buy_trig = _virt_buy_triggers(events)
    down_conf = _down_confirm_triggers(events)
    td = _td_up_counts(df)

    raw: list[Signal] = []
    seg_warnings: list[list[dict]] = []  # 与 raw 中 buy 一一对应的段内预警
    in_pos = False
    stop_px = None
    prev_below_blue = False
    warn_seen: set = set()
    cur_warnings: list[dict] = []

    def emit(action, idx, reason, stop=None, key=""):
        raw.append(Signal(
            code=code, timeframe=tf, group=GROUP, action=action,
            confirm_idx=idx, confirm_time=str(df.loc[idx, "time"]),
            anchor_idx=idx, anchor_time=str(df.loc[idx, "time"]),
            anchor_price=float(df.loc[idx, "close"]),
            structure_stop=stop, reason=reason,
            event_key=key or f"{GROUP}|{reason}|{df.loc[idx, 'time']}"))

    def warn(idx, reason):
        if reason in warn_seen:
            return
        warn_seen.add(reason)
        cur_warnings.append({
            "confirm_idx": idx, "confirm_time": str(df.loc[idx, "time"]),
            "reason": reason, "reference_price": float(df.loc[idx, "close"]),
            "event_key": f"{GROUP}|{reason}|{df.loc[idx, 'time']}",
        })

    for i in range(2, len(df)):
        r = data.loc[i]
        close = float(r["close"])
        below_blue = close < float(r["blue_lower"])
        if in_pos:
            if close < float(r["yellow_lower"]):
                emit("sell", i, "exit_below_yellow_lower")
                in_pos = False
                stop_px = None
                prev_below_blue = below_blue
                continue
            if stop_px is not None and close < stop_px:
                emit("sell", i, "exit_virtual_bi_broken_stop")
                in_pos = False
                stop_px = None
                prev_below_blue = below_blue
                continue
            if i in down_conf:
                warn(i, "warn_down_bi_confirmed")
            if below_blue and not prev_below_blue:
                warn(i, "warn_below_blue_lower")
            if td[i] in (7, 8, 9):
                warn(i, f"warn_td_up_{td[i]}")
            prev_below_blue = below_blue
            continue
        prev_below_blue = below_blue
        if i in buy_trig:
            if not (pd.notna(r["ma60"]) and close > float(r["ma60"])):
                continue
            if not (pd.notna(r["yellow_lower"])
                    and close > float(r["yellow_lower"])):
                continue
            e = buy_trig[i]
            a = e.anchor_idx if e.anchor_idx is not None else i
            stop_px = float(df.loc[max(a, 0):i, "low"].min())
            emit("buy", i, "virtual_up_delay1", stop=stop_px, key=e.key)
            in_pos = True
            warn_seen = set()
            cur_warnings = []
            seg_warnings.append(cur_warnings)

    # F2 中枢上沿压力否决（同回测 apply_f2：否决后本段不再入场，
    # 等离场信号后恢复；被否决段的预警不记录）
    signals: list[Signal] = []
    warnings: list[dict] = []
    vetoed: list[dict] = []
    in_pos = False
    blocked = False
    buy_no = -1
    for s in raw:
        if s.action == "buy":
            buy_no += 1
        if s.action == "sell":
            if in_pos:
                signals.append(s)
                in_pos = False
            blocked = False
            continue
        if in_pos or blocked:
            continue
        price = float(df.loc[s.confirm_idx, "close"])
        _q, qreason, _zg, _zd, _rr = grade_quality(
            events, s.confirm_idx, price, s.structure_stop, "",
            rr_enabled=False)
        if qreason == "near_zg_pressure_unconfirmed_breakout":
            vetoed.append({
                "confirm_time": s.confirm_time, "anchor_price": s.anchor_price,
                "filter_reason": "f2_zs_upper_pressure_veto",
                "event_key": f"F2|veto|{s.confirm_time}",
            })
            blocked = True
            continue
        signals.append(s)
        warnings.extend(seg_warnings[buy_no])
        in_pos = True
    return signals, warnings, vetoed
