# -*- coding: utf-8 -*-
"""dry-run 自检：内存存储 + 合成 K 线，验证扫描/执行/幂等/账目/日报。

运行（chan.py/ 目录下）：python -m backtest_v2.selftest_dryrun
"""
from __future__ import annotations

import sys
from pathlib import Path

_CHAN_ROOT = Path(__file__).resolve().parent.parent
if str(_CHAN_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT))

from backtest_v2.dryrun import DryRunSwitches, run_dryrun  # noqa: E402
from backtest_v2.dryrun_store import MemoryStore  # noqa: E402
from backtest_v2.selftest_synthetic import synthetic_bars  # noqa: E402


def main():
    df = synthetic_bars(days=120, bars_per_day=4)  # 近似 2H 节奏
    bars = {("TEST", "2H"): df, ("TEST", "1H"): df}
    dates = sorted({str(t)[:10] for t in df["time"]})
    store = MemoryStore()
    sent = []
    total_signals = 0
    # 逐日补跑最近 30 个交易日（验收口径：补跑账目自洽）
    for d in dates[-30:]:
        out = run_dryrun(d, switches=DryRunSwitches(notify=True), store=store,
                         bars_by_key=bars,
                         notify_fn=lambda text, dt: sent.append((dt, text)) or {"ok": True})
        total_signals += out["scan"]["signals"] + out["scan"]["recorded"]
    print(f"[selftest-dryrun] signals={len(store.signals)} trades={len(store.trades)} "
          f"positions={len(store.positions)} pnl_rows={len(store.pnl)} reports={len(sent)}")
    # 幂等：同一天重复跑，信号/成交不增加
    before = (len(store.signals), len(store.trades))
    run_dryrun(dates[-1], switches=DryRunSwitches(notify=False), store=store,
               bars_by_key=bars)
    after = (len(store.signals), len(store.trades))
    assert before == after, (before, after)
    # 账目自洽：持仓数量与未平仓买入一致；已实现盈亏可复算
    buys = [t for t in store.trades if t["direction"] == "buy"]
    sells = [t for t in store.trades if t["direction"] == "sell"]
    assert len(buys) - len(sells) == len(store.positions), (len(buys), len(sells))
    for t in sells:
        assert t["realized_pnl"] is not None
    # 1H 只记录不执行：成交周期只能是 2H
    assert all(t["timeframe"] == "2H" for t in store.trades)
    assert all(s["status"] == "recorded" for s in store.signals
               if s["timeframe"] == "1H" and s["status"] != "vetoed")
    # 关执行开关：只记信号不成交
    store2 = MemoryStore()
    run_dryrun(dates[-1], switches=DryRunSwitches(notify=False, execute=False),
               store=store2, bars_by_key=bars)
    assert len(store2.trades) == 0
    # 手工种一条 pending 买入 + 卖出，验证成交/持仓/盈亏闭环
    store3 = MemoryStore()
    d0, d1 = dates[-3], dates[-2]
    sid = store3.insert_signal({
        "signal_date": d0, "code": "TEST", "timeframe": "2H", "direction": "buy",
        "reason": "selftest", "veto_reason": None, "reference_price": 100.0,
        "stop_price": 90.0, "status": "pending", "event_key": "selftest|buy",
        "confirm_time": f"{d0} 15:30:00"})
    out = run_dryrun(d1, switches=DryRunSwitches(scan=False, notify=False),
                     store=store3, bars_by_key=bars)
    assert out["execute"]["executed"] == 1 and len(store3.positions) == 1, out
    store3.insert_signal({
        "signal_date": d1, "code": "TEST", "timeframe": "2H", "direction": "sell",
        "reason": "selftest", "veto_reason": None, "reference_price": 100.0,
        "stop_price": None, "status": "pending", "event_key": "selftest|sell",
        "confirm_time": f"{d1} 15:30:00"})
    out = run_dryrun(dates[-1], switches=DryRunSwitches(scan=False, notify=False),
                     store=store3, bars_by_key=bars)
    assert out["execute"]["executed"] == 1 and len(store3.positions) == 0, out
    assert store3.trades[-1]["realized_pnl"] is not None
    print("[selftest-dryrun] 成交闭环 OK")
    print("[selftest-dryrun] 幂等/账目/1H只记录/三开关 OK")
    print("SELFTEST DRYRUN OK")


if __name__ == "__main__":
    main()
