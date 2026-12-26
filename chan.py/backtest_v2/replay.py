# -*- coding: utf-8 -*-
"""逐根重放驱动：把 K 线一根根喂给 CChan（trigger_load），每步提取尾部结构 diff。

不走 data_src / step_load 的取数路径：数据由调用方以 DataFrame 传入
（真实运行经 kline_loader 读 VPS 本地 Supabase 的 kline 表），
这样回测口径与数据来源解耦，合成数据自检也能用同一路径。

事件状态机（借 realtime_analyze_api/rules.py 的键与状态思路）：
- 笔键 = 方向|起点时间；买卖点键 = 买卖|所属笔方向|所属笔起点时间；
- 首次出现记候选（预警），is_sure 翻真记确认，确认前消失记失效；
- 未确认期端点被改写只更新 payload 并计 revisions，不当新事件。
每步只提取尾部若干笔/买卖点/中枢的标量字段，不保留框架对象引用
（step 推进时框架内部对象会被原地改写/删除）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import pandas as pd

# chan.py 框架以 chan.py/ 为根用顶层包名导入（Chan、Common、KLine...）
_CHAN_ROOT = Path(__file__).resolve().parent.parent
if str(_CHAN_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT))

from Chan import CChan  # noqa: E402
from ChanConfig import CChanConfig  # noqa: E402
from Common.CEnum import DATA_FIELD, KL_TYPE  # noqa: E402
from Common.CTime import CTime  # noqa: E402
from KLine.KLine_Unit import CKLine_Unit  # noqa: E402
from shared_chan_config import DEFAULT_CHAN_CONFIG  # noqa: E402

from .broker import normalize_bars  # noqa: E402
from .events import StructureEvent  # noqa: E402

# 框架 KL_TYPE 没有 2H/4H，与旧 chan_loader 一致映射到 K_60M（只影响框架内部级别标记）
KL_TYPE_MAP = {
    "1D": KL_TYPE.K_DAY, "4H": KL_TYPE.K_60M, "2H": KL_TYPE.K_60M,
    "1H": KL_TYPE.K_60M, "30M": KL_TYPE.K_30M, "15M": KL_TYPE.K_15M,
}
TAIL_BI = 8
TAIL_BSP = 8
TAIL_ZS = 3


def _klu(row: pd.Series) -> CKLine_Unit:
    t = row["time"]
    return CKLine_Unit({
        DATA_FIELD.FIELD_TIME: CTime(t.year, t.month, t.day, t.hour, t.minute, t.second, auto=False),
        DATA_FIELD.FIELD_OPEN: float(row["open"]),
        DATA_FIELD.FIELD_HIGH: float(row["high"]),
        DATA_FIELD.FIELD_LOW: float(row["low"]),
        DATA_FIELD.FIELD_CLOSE: float(row["close"]),
        DATA_FIELD.FIELD_VOLUME: float(row.get("volume", 0) or 0),
    })


def _bi_snapshot(bi) -> dict[str, Any]:
    begin_klu, end_klu = bi.get_begin_klu(), bi.get_end_klu()
    direction = "up" if bi.is_up() else "down"
    return {
        "key": f"{direction}|{begin_klu.time.to_str()}",
        "direction": direction,
        "anchor_idx": begin_klu.idx, "anchor_time": begin_klu.time.to_str(),
        "anchor_price": float(bi.get_begin_val()),
        "end_idx": end_klu.idx, "end_time": end_klu.time.to_str(),
        "end_price": float(bi.get_end_val()),
        "is_sure": bool(bi.is_sure),
        "used_to_be_sure": bool(getattr(bi, "used_to_be_sure", False)),
    }


def _bsp_snapshot(bsp) -> dict[str, Any]:
    bi = bsp.bi
    begin_klu = bi.get_begin_klu()
    bi_dir = "up" if bi.is_up() else "down"
    side = "buy" if bsp.is_buy else "sell"
    return {
        "key": f"{side}|{bi_dir}|{begin_klu.time.to_str()}",
        "direction": bi_dir,
        "anchor_idx": begin_klu.idx, "anchor_time": begin_klu.time.to_str(),
        "anchor_price": float(bi.get_begin_val()),
        "end_idx": bsp.klu.idx, "end_time": bsp.klu.time.to_str(),
        "end_price": float(bi.get_end_val()),
        "is_sure": bool(bi.is_sure),
        "extra": {"bsp_side": side, "bsp_types": bsp.type2str()},
    }


def _zs_snapshot(zs) -> dict[str, Any]:
    begin = zs.begin
    return {
        "key": f"zs|{begin.time.to_str()}",
        "direction": "",
        "anchor_idx": begin.idx, "anchor_time": begin.time.to_str(),
        "anchor_price": float(zs.low),  # ZD
        "end_idx": zs.end.idx, "end_time": zs.end.time.to_str(),
        "end_price": float(zs.high),    # ZG
        "is_sure": bool(zs.is_sure),
        "extra": {"zg": float(zs.high), "zd": float(zs.low)},
    }


class _EventTracker:
    """对一类结构（bi/bsp/zs）维护候选→确认/失效状态机。"""

    def __init__(self, code: str, timeframe: str, kind: str, legacy_anchor: bool = False):
        self.code, self.timeframe, self.kind = code, timeframe, kind
        self.legacy_anchor = legacy_anchor
        self.events: dict[str, StructureEvent] = {}
        self._seen_last_step: set[str] = set()

    def update(self, snapshots: list[dict[str, Any]], bar_idx: int, bar_time: str):
        seen_now: set[str] = set()
        for snap in snapshots:
            key = snap["key"]
            seen_now.add(key)
            ev = self.events.get(key)
            if ev is None:
                ev = StructureEvent(
                    code=self.code, timeframe=self.timeframe, kind=self.kind, key=key,
                    direction=snap["direction"],
                    anchor_idx=snap["anchor_idx"], anchor_time=snap["anchor_time"],
                    anchor_price=snap["anchor_price"],
                    end_idx=snap["end_idx"], end_time=snap["end_time"],
                    end_price=snap["end_price"],
                    candidate_idx=bar_idx, candidate_time=bar_time,
                    is_sure=snap["is_sure"], extra=dict(snap.get("extra") or {}),
                )
                self.events[key] = ev
            else:
                if ev.state == "candidate" and (
                    ev.end_idx != snap["end_idx"] or ev.end_price != snap["end_price"]
                ):
                    ev.revisions += 1
                if ev.state != "confirmed" or self.legacy_anchor:
                    # 现行口径：确认后冻结极值端点，防时间倒挂。
                    # legacy_anchor（期一口径）：确认后终点继续被后续改写，
                    # 锚点价=最终极值（未来信息），止损更远、止损触发更少。
                    ev.end_idx, ev.end_time, ev.end_price = (
                        snap["end_idx"], snap["end_time"], snap["end_price"])
                if snap.get("extra"):
                    ev.extra.update(snap["extra"])
            sure_mark = f"{bar_idx}:{1 if snap['is_sure'] else 0}"
            if not ev.sure_history.endswith(sure_mark.split(":")[1]) or not ev.sure_history:
                ev.sure_history = f"{ev.sure_history},{sure_mark}" if ev.sure_history else sure_mark
            if snap["is_sure"] and ev.state == "candidate":
                ev.state = "confirmed"
                ev.is_sure = True
                ev.confirm_idx, ev.confirm_time = bar_idx, bar_time
                ev.confirm_end_idx = snap["end_idx"]
            elif not snap["is_sure"] and ev.state == "confirmed":
                # 已确认后又变未确认（虚笔回滚等）：记录但不撤销确认事实
                ev.extra["sure_reverted_idx"] = bar_idx
        # 上一步尾部可见、本步消失且未确认 → 失效
        for key in self._seen_last_step - seen_now:
            ev = self.events.get(key)
            if ev is not None and ev.state == "candidate":
                ev.state = "invalidated"
                ev.invalid_idx, ev.invalid_time = bar_idx, bar_time
        self._seen_last_step = seen_now


def replay_bars(code: str, timeframe: str, df: pd.DataFrame,
                chan_config: Optional[dict] = None,
                legacy_anchor: bool = False) -> list[StructureEvent]:
    """逐根重放，返回全部结构事件（笔/买卖点/中枢）。"""
    df = normalize_bars(df)
    tf = timeframe.upper()
    kl_type = KL_TYPE_MAP[tf]
    config = CChanConfig(dict(chan_config or DEFAULT_CHAN_CONFIG))
    config.trigger_step = True
    chan = CChan(code=code, data_src="custom:OfflineYFinanceIntradayCsvAPI.COfflineYFinance30MCsvAPI",
                 lv_list=[kl_type], config=config)

    trackers = {kind: _EventTracker(code, tf, kind, legacy_anchor)
                for kind in ("bi", "bsp", "zs")}
    for i in range(len(df)):
        klu = _klu(df.loc[i])
        klu.set_idx(i)
        chan.trigger_load({kl_type: [klu]})
        kl_list = chan.kl_datas[kl_type]
        bar_time = str(df.loc[i, "time"])
        trackers["bi"].update(
            [_bi_snapshot(b) for b in list(kl_list.bi_list)[-TAIL_BI:]], i, bar_time)
        trackers["bsp"].update(
            [_bsp_snapshot(b) for b in list(kl_list.bs_point_lst.bsp_iter_v2())[:TAIL_BSP]],
            i, bar_time)
        trackers["zs"].update(
            [_zs_snapshot(z) for z in list(kl_list.zs_list)[-TAIL_ZS:]], i, bar_time)

    events: list[StructureEvent] = []
    for tracker in trackers.values():
        events.extend(tracker.events.values())
    events.sort(key=lambda e: (e.candidate_idx if e.candidate_idx is not None else 0, e.kind, e.key))
    return events
