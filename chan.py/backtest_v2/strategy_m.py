# -*- coding: utf-8 -*-
"""M_ma60 策略（2027-01-02 去窗口上限+虚笔存在+存活2根+阳K蓝梯子金叉定版：锚点+2起无上限，
向上虚笔存在期间首根同时满足阳K、
收盘不低于蓝下沿、蓝整体在黄上方（blue_lower>yellow_upper）的根，
后续+2根不消失才确认成交，15 只 2H 回测
175 笔/+168.2%/年化 32.7%/回撤 -27.7%/胜率 41.7%）。

规则口径：
- 入场：底分型（左1+中1+右1，chan.py 框架包含处理后 fx 标记，
  中1 为锚点即分型最低那根）锚点+2 起（不早于分型可知根）不再设
  窗口上限，向上虚笔存在期间任一根即可，不要求 candidate 首次出现；
  存在口径为最近一次 candidate 方向向上且未失效，虚笔消失或新底分型
  锚点更新（下一底分型可知）则旧锚点作废。触发根为首根同时满足
  存在向上虚笔与下列入场K线条件的根，记入场
  信号，后续+2根虚笔不消失（确认根=触发根+2）且期间收盘不破锚点
  低点才确认成交，成交为确认次一交易日开盘；无满足根、
  触发前/存活期内收盘跌破锚点低点或虚笔消失则放弃。入场K线须：阳K
  （close>=open）、收盘在蓝色梯子内或上方（close>=blue_lower）、
  蓝色梯子整体在黄色梯子上方金叉状态（blue_lower>yellow_upper）；
  任一不满足放弃该分型。不判 MA60、不判 F2 中枢上沿压力；
- 止损窗口：锚点+2/+3/+4 三根内任一根收盘低于中1低点即止损，
  锚点+5 起止损失效（走远后破锚点不再离场）；
- 离场任一触发（同根归因顺序 死叉 > 向下虚笔 > 止损窗口）：
  ①严定义死叉：蓝梯子上沿跌破黄梯子下沿（blue_upper <
  yellow_lower）边沿触发，入场时已在死叉状态则等回到黄上方
  再向下死叉才离场；
  ②向下虚笔 candidate 出现且当根蓝下沿在黄下沿下方
  （blue_lower < yellow_lower）；
  ③止损窗口内收盘破中1低点；
- 预警只记录不离场：持仓中向下笔确认、收盘首次跌破蓝梯子下边缘、
  神奇九转上涨计数（indicators_api._calc_td9_labels 同口径）到 7
  （只保留 7，去掉 8/9）、顶分型中1锚点+2..+4 窗口内向下虚笔
  candidate 首次出现，每段持仓每类只记首次。

成交仍走 dry-run / broker 统一口径（信号根收盘确认、次一交易日开盘）。
3m 虚笔预警是另一条线，逻辑与定义不在本文件、未改。
"""
from __future__ import annotations

import pandas as pd

from .broker import normalize_bars
from .events import Signal
from .replay import KL_TYPE_MAP, _klu, replay_bars
from .strategy_b_v8 import prepare_indicators

GROUP = "M_ma60"
FRACTAL_OFFSET = 2
STOP_WINDOW_END = 4  # 止损只在锚点+2..+4 判定，+5 起失效
SURVIVE_BARS = 2  # 触发后虚笔须存活+2根不消失才确认


def _fractals(code, timeframe, df):
    """逐根重放提取底/顶分型：(bottoms, tops)，元素 (anchor_idx, anchor_px, known_idx)。

    分型取 chan.py 框架包含处理后 KLC 的 fx 标记（与回测同口径），
    底分型锚点为分型 KLC 内最低价原始 K 线（中1）、顶分型锚点为
    最高价原始 K 线（中1），known 为 fx 首次出现的重放根。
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
    seen, bottoms, tops = set(), [], []
    for i in range(len(df)):
        klu = _klu(df.loc[i])
        klu.set_idx(i)
        chan.trigger_load({kl: [klu]})
        for klc in chan.kl_datas[kl].lst[-4:]:
            if klc.fx in (FX_TYPE.BOTTOM, FX_TYPE.TOP):
                key = (klc.idx, str(klc.time_begin), klc.fx)
                if key in seen:
                    continue
                seen.add(key)
                if klc.fx == FX_TYPE.BOTTOM:
                    anchor = min(klc.lst, key=lambda u: u.low)
                    bottoms.append((int(anchor.idx), float(anchor.low), i))
                else:
                    anchor = max(klc.lst, key=lambda u: u.high)
                    tops.append((int(anchor.idx), float(anchor.high), i))
    return bottoms, tops




def _fractal_buy_triggers(df, data, fractals, up_exists) -> dict:
    """底分型+虚笔存在入场触发表 {确认根: (锚点, 锚点低点, 触发根)}。

    锚点+2 起（不早于分型可知根）无窗口上限，向上虚笔存在期间
    任一根即可，不要求首次出现；虚笔消失或新底分型锚点更新（下一
    底分型可知根到达）旧锚点作废。触发根为首根同时满足存在向上虚笔、
    阳K、收盘>=蓝下沿、蓝整体在黄上方的根，后续+2根虚笔不消失
    （invalid_idx 为空或晚于确认根）且期间收盘不破锚点低点，
    确认根=触发根+2；同根多分型取最后（最新锚点），与回测一致。
    """
    buy = {}
    closes = df["close"].astype(float).tolist()
    opens = df["open"].astype(float).tolist()
    blue_lower = data["blue_lower"].astype(float).tolist()
    yellow_upper = data["yellow_upper"].astype(float).tolist()
    ordered = sorted(fractals)
    for k, (anchor_idx, anchor_low, known_idx) in enumerate(ordered):
        start = max(anchor_idx + FRACTAL_OFFSET, known_idx)
        end = ordered[k + 1][2] if k + 1 < len(ordered) else len(df)
        if any(closes[j] < anchor_low
               for j in range(anchor_idx + 1, start)):
            continue
        for t in range(start, min(end, len(df))):
            if closes[t] < anchor_low:
                break
            if (t in up_exists and closes[t] >= opens[t]
                    and closes[t] >= blue_lower[t]
                    and blue_lower[t] > yellow_upper[t]):
                entry = t + SURVIVE_BARS
                e = up_exists[t]
                alive = e.invalid_idx is None or e.invalid_idx > entry
                if (entry < len(df) and alive and not any(
                        closes[j] < anchor_low
                        for j in range(anchor_idx + 1, entry + 1))):
                    buy[entry] = (anchor_idx, anchor_low, t)
                break
    return buy


def _up_exists_events(events, n_bars) -> dict:
    """每根 K 线向上虚笔存在判定 {bar_idx: candidate 事件}。

    最近一次 candidate 方向向上且未失效（invalid_idx 为空或晚于当根）
    即存在，不要求 candidate 在当根首次出现。
    """
    cands = sorted(
        (e for e in events if e.kind == "bi" and e.candidate_idx is not None),
        key=lambda e: e.candidate_idx)
    out: dict = {}
    latest = None
    pos = 0
    for t in range(n_bars):
        while pos < len(cands) and cands[pos].candidate_idx <= t:
            latest = cands[pos]
            pos += 1
        if (latest is not None and latest.direction == "up"
                and (latest.invalid_idx is None or latest.invalid_idx > t)):
            out[t] = latest
    return out


def _top_fractal_warn_triggers(df, tops, down_cand) -> set:
    """顶分型预警触发根集合：中1锚点+2..+4 窗口内向下虚笔首次出现根。"""
    out = set()
    for anchor_idx, _anchor_high, known_idx in tops:
        start = max(anchor_idx + FRACTAL_OFFSET, known_idx)
        for t in range(start, anchor_idx + STOP_WINDOW_END + 1):
            if t >= len(df):
                break
            if t in down_cand:
                out.add(t)
                break
    return out


def _down_confirm_triggers(events) -> dict:
    return {e.confirm_idx: e for e in events
            if e.kind == "bi" and e.direction == "down"
            and e.confirm_idx is not None}


def _down_candidate_triggers(events) -> set:
    """向下虚笔 candidate 首次出现根集合（与回测/3m bi_warn 同口径）。"""
    return {e.candidate_idx for e in events
            if e.kind == "bi" and e.direction == "down"
            and e.candidate_idx is not None}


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

    signals: buy/sell Signal 列表（信号层状态机全历史重放）；
    warnings: 预警 dict 列表（confirm_idx/confirm_time/reason/
              reference_price/event_key）；
    vetoed: 本版无 F2 否决，恒为空列表（保留接口兼容 dryrun）。
    """
    df = normalize_bars(df)
    tf = timeframe.upper()
    if events is None:
        events = replay_bars(code, tf, df)
    data = prepare_indicators(df)
    bottoms, tops = _fractals(code, tf, df)
    buy_trig = _fractal_buy_triggers(df, data, bottoms, _up_exists_events(events, len(df)))
    down_conf = _down_confirm_triggers(events)
    down_cand = _down_candidate_triggers(events)
    top_warn = _top_fractal_warn_triggers(df, tops, down_cand)
    td = _td_up_counts(df)

    blue_upper = data["blue_upper"].astype(float).tolist()
    blue_lower = data["blue_lower"].astype(float).tolist()
    yellow_lower = data["yellow_lower"].astype(float).tolist()
    closes = data["close"].astype(float).tolist()

    signals: list[Signal] = []
    warnings: list[dict] = []
    in_pos = False
    anchor_idx = None
    stop_px = None
    prev_below_blue = False
    prev_dc_below = bool(len(df) > 1 and blue_upper[1] < yellow_lower[1])
    warn_seen: set = set()

    def emit(action, idx, reason, stop=None, key=""):
        signals.append(Signal(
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
        warnings.append({
            "confirm_idx": idx, "confirm_time": str(df.loc[idx, "time"]),
            "reason": reason, "reference_price": float(df.loc[idx, "close"]),
            "event_key": f"{GROUP}|{reason}|{df.loc[idx, 'time']}",
        })

    for i in range(2, len(df)):
        close = closes[i]
        below_blue = close < blue_lower[i]
        dc_below = blue_upper[i] < yellow_lower[i]
        dc_edge = dc_below and not prev_dc_below
        prev_dc_below = dc_below
        if in_pos:
            exit_reason = None
            if dc_edge:
                exit_reason = "exit_death_cross"
            elif i in down_cand and blue_lower[i] < yellow_lower[i]:
                exit_reason = "exit_down_virtual_blue_below"
            elif (anchor_idx is not None
                    and anchor_idx + FRACTAL_OFFSET <= i
                    <= anchor_idx + STOP_WINDOW_END
                    and stop_px is not None and close < stop_px):
                exit_reason = "stop_window_low"
            if exit_reason:
                emit("sell", i, exit_reason)
                in_pos = False
                anchor_idx = None
                stop_px = None
                prev_below_blue = below_blue
                continue
            if i in down_conf:
                warn(i, "warn_down_bi_confirmed")
            if below_blue and not prev_below_blue:
                warn(i, "warn_below_blue_lower")
            if td[i] == 7:
                warn(i, "warn_td_up_7")
            if i in top_warn:
                warn(i, "warn_top_fractal_down_virtual")
            prev_below_blue = below_blue
            continue
        prev_below_blue = below_blue
        if i in buy_trig:
            anchor_idx, anchor_low, appearance_idx = buy_trig[i]
            stop_px = float(anchor_low)  # 止损窗口锚中1低点
            # confirm_idx 为存活确认根（成交次日开盘），anchor_* 记触发根
            signals.append(Signal(
                code=code, timeframe=tf, group=GROUP, action="buy",
                confirm_idx=i, confirm_time=str(df.loc[i, "time"]),
                anchor_idx=appearance_idx,
                anchor_time=str(df.loc[appearance_idx, "time"]),
                anchor_price=float(df.loc[appearance_idx, "close"]),
                structure_stop=stop_px,
                reason="bottom_fractal_virtualbi_nowindow_survive2_yang_blue",
                event_key=(f"{GROUP}|bottom_fractal_virtualbi_nowindow_survive2_yang_blue|"
                           f"{df.loc[anchor_idx, 'time']}")))
            in_pos = True
            warn_seen = set()
    return signals, warnings, []
