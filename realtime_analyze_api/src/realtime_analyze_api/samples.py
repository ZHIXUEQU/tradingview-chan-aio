"""构造和 realtime_api 推送格式一致的合成快照：单元测试、集成测试和 post-sample 命令共用。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

DATE = "2026/12/10"


def _t(hhmm: str, date: str = DATE) -> str:
    return f"{date} {hhmm}"


@dataclass(frozen=True)
class BiSpec:
    direction: str  # 'Up' / 'Down'（和 Rust 输出一致）
    begin: str  # 'HH:MM'
    end: str
    begin_price: float
    end_price: float
    sure: bool


@dataclass(frozen=True)
class BspSpec:
    bi_idx: int
    time: str  # 'HH:MM'
    price: float
    types: tuple[str, ...]
    is_buy: bool
    sure: bool | None


def make_raw(
    *,
    symbol: str = "QQQ",
    level: str = "3m",
    last: str = "10:03",
    bis: tuple[BiSpec, ...] = (),
    bsps: tuple[BspSpec, ...] = (),
    version: int = 1,
    close: float = 100.0,
    date: str = DATE,
) -> dict[str, Any]:
    """生成一份和 RealtimeResult 同结构的 JSON（含 raw_kline_list / bi_list / zs_list / bsp_list）。"""
    start = datetime.strptime(f"{date} 09:30", "%Y/%m/%d %H:%M")
    end = datetime.strptime(f"{date} {last}", "%Y/%m/%d %H:%M")
    klines, moment, idx = [], start, 0
    while moment <= end:
        klines.append(
            {
                "idx": idx, "time": moment.strftime("%Y/%m/%d %H:%M"),
                "open": close, "high": close + 0.5, "low": close - 0.5, "close": close, "volume": 1000.0,
            }
        )
        moment += timedelta(minutes=3)
        idx += 1
    return {
        "symbol": symbol,
        "resolution": level,
        "version": version,
        "summary": {"raw_kline_count": len(klines), "bi_count": len(bis), "zs_count": 0, "bsp_count": len(bsps)},
        "raw_kline_list": klines,
        "bi_list": [
            {
                "idx": i, "dir": b.direction, "is_sure": b.sure, "seg_idx": None,
                "begin_time": _t(b.begin, date), "end_time": _t(b.end, date),
                "begin_price": b.begin_price, "end_price": b.end_price,
                "begin_klu_idx": 0, "end_klu_idx": 0,
            }
            for i, b in enumerate(bis)
        ],
        "zs_list": [],
        "bsp_list": [
            {
                "idx": i, "bi_idx": s.bi_idx, "klu_idx": 0, "time": _t(s.time, date), "price": s.price,
                "types": list(s.types), "is_buy": s.is_buy, "is_sure": s.sure,
            }
            for i, s in enumerate(bsps)
        ],
    }


# 一条完整的演示剧情（post-sample 命令按顺序发送）：
#   0 冷启动基线 -> 1 新笔确认 -> 2/3 买卖点连续出现(预警) -> 4 确认 -> 5/6 另一个买卖点预警 -> 7 消失(撤销)
def story(symbol: str = "ZZTEST") -> list[tuple[str, dict[str, Any]]]:
    d0 = BiSpec("Down", "09:30", "09:45", 105.0, 100.0, True)
    u1 = BiSpec("Up", "09:45", "09:57", 100.0, 104.0, True)
    d2_unsure = BiSpec("Down", "09:57", "10:00", 104.0, 102.0, False)
    d2_sure = BiSpec("Down", "09:57", "10:03", 104.0, 101.0, True)
    u3_unsure = BiSpec("Up", "10:03", "10:06", 101.0, 102.0, False)

    def raw(last, bis, bsps=(), version=1, close=100.0):
        return make_raw(symbol=symbol, last=last, bis=bis, bsps=bsps, version=version, close=close)

    buy_unsure = BspSpec(2, "10:03", 101.0, ("T2",), True, False)
    buy_sure = BspSpec(2, "10:03", 101.0, ("T2",), True, True)
    steps = [
        ("0 基线：已有 2 笔确认 + 1 笔未确认，只记录不通知", raw("10:00", (d0, u1, d2_unsure), version=1)),
        ("1 向下笔(09:57→10:03)确认，向上笔开始 -> 应有 1 条笔确认通知", raw("10:03", (d0, u1, d2_sure, u3_unsure), version=2)),
        ("2 二买(T2)第 1 次出现 -> 候选，不通知", raw("10:06", (d0, u1, d2_sure, u3_unsure), (buy_unsure,), version=3)),
        ("3 二买第 2 次出现 -> 应有 1 条预警", raw("10:09", (d0, u1, d2_sure, u3_unsure), (buy_unsure,), version=4)),
        ("4 二买确认 -> 应有 1 条确认", raw("10:12", (d0, u1, d2_sure, u3_unsure), (buy_sure,), version=5)),
    ]
    sell_unsure = BspSpec(3, "10:15", 102.5, ("T3A",), False, False)
    u3_ext = BiSpec("Up", "10:03", "10:15", 101.0, 102.5, False)
    steps += [
        ("5 三卖(T3A)第 1 次出现 -> 候选", raw("10:15", (d0, u1, d2_sure, u3_ext), (buy_sure, sell_unsure), version=6)),
        ("6 三卖第 2 次出现 -> 预警", raw("10:18", (d0, u1, d2_sure, u3_ext), (buy_sure, sell_unsure), version=7)),
        ("7 三卖消失 -> 应有 1 条撤销", raw("10:21", (d0, u1, d2_sure, u3_ext), (buy_sure,), version=8)),
    ]
    return steps
