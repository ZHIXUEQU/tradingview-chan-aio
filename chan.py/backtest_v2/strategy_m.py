# -*- coding: utf-8 -*-
"""M_ma60 策略（2027-01-02 C4 定版：底分型+4 入场 + 新止损，
15 只 2H 回测 608 笔/+142.2%/-25.5%/胜率 33.2%）。

规则口径：
- 入场：底分型（chan.py 框架包含处理后 fx 标记，锚点为分型最低那根）
  后第 4 根触发，触发根 = max(锚点+4, 分型可知根)；触发前任一根
  收盘跌破锚点低点则不触发；触发根收盘 > MA60 且 > 黄梯子下边缘
  （黄下沿过滤：入场时已在黄下沿下方会同日触发破黄离场）。
  虚笔 candidate 时点中位滞后锚点 7 根、太晚，2027-01-02 改底分型结构；
- F2 否决：入场价贴近中枢上沿压力未突破（quality 否决
  near_zg_pressure_unconfirmed_breakout）→ 跳过本次入场，本段持仓
  周期内不再入场，等离场信号后恢复（同回测 apply_f2）；
- 离场：收盘跌破黄梯子下边缘；底分型破坏止损（收盘跌破入场底分型
  锚点低点，只锚锚点那根 low）保留，黄下沿优先；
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
from .replay import KL_TYPE_MAP, _klu, replay_bars
from .strategy_b_v8 import prepare_indicators

GROUP = "M_ma60"
FRACTAL_OFFSET = 4


def _bottom_fractals(code, timeframe, df) -> list:
    """逐根重放提取底分型：[(anchor_idx, anchor_low, known_idx)]。

    分型取 chan.py 框架包含处理后 KLC 的 fx 标记（与回测同口径），
    锚点为分型 KLC 内最低价原始 K 线，known 为 fx 首次出现的重放根。
    """
    from Chan import CChan
    from ChanConfig import CChanConfig
    from Common.CEnum import FX_TYPE
    from shared_chan_config import DEFAULT_CHAN_CONFIG

    cfg = CChanConfig(dict(DEFAULT_CHAN_CONFIG))
    cfg.trigger_step = True
    kl = KL_TYPE_MAP[timeframe.upper()]
    chan = CChan(
        code=code,
        data_src="custom:OfflineYFinanceIntradayCsvAPI.COfflineYFinance30MCsvAPI",
        lv_list=[kl], config=cfg)
    seen, out = set(), []
    for i in range(len(df)):
        klu = _klu(df.loc[i])
        klu.set_idx(i)
        chan.trigger_load({kl: [klu]})
        for klc in chan.kl_datas[kl].lst[-4:]:
            if klc.fx == FX_TYPE.BOTTOM:
                key = (klc.idx, str(klc.time_begin))
                if key in seen:
                    continue
                seen.add(key)
                anchor = min(klc.lst, key=lambda u: u.low)
                out.append((int(anchor.idx), float(anchor.low), i))
    return out


def _fractal_buy_triggers(df, fractals) -> dict:
    """底分型+4 触发表 {trigger_idx: (anchor_idx, anchor_low)}。

    触发根 = max(锚点+4, 分型可知根)；触发前收盘破锚点低点不触发；
    同根多分型取最后（最新锚点），与回测口径一致。
    """
    buy = {}
    closes = df["close"].astype(float).tolist()
    for anchor_idx, anchor_low, known_idx in fractals:
        t = max(anchor_idx + FRACTAL_OFFSET, known_idx)
        if t >= len(df):
            continue
        if any(closes[j] < anchor_low for j in range(anchor_idx + 1, t + 1)):
            continue
        buy[t] = (anchor_idx, anchor_low)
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
    buy_trig = _fractal_buy_triggers(df, _bottom_fractals(code, tf, df))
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
            anchor_idx, anchor_low = buy_trig[i]
            stop_px = float(anchor_low)  # 新止损：只锚底分型锚点低点
            emit("buy", i, "bottom_fractal_plus4", stop=stop_px,
                 key=f"{GROUP}|bottom_fractal_plus4|{df.loc[anchor_idx, 'time']}")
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
