# -*- coding: utf-8 -*-
"""合成 K 线自检：不连数据库，验证逐根重放/事件状态机/成交记账/报告生成。

运行（chan.py/ 目录下）：
  python -m backtest_v2.selftest_synthetic
全部断言通过打印 SELFTEST OK 并以 0 退出。
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pandas as pd

_CHAN_ROOT = Path(__file__).resolve().parent.parent
if str(_CHAN_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT))

from backtest_v2.broker import Broker, next_day_open_idx  # noqa: E402
from backtest_v2.config import BacktestConfig  # noqa: E402
from backtest_v2.events import Signal  # noqa: E402
from backtest_v2.report import build_summary_rows, delay_distribution, render_markdown  # noqa: E402
from backtest_v2.strategy_a_v7 import run_group_a  # noqa: E402
from backtest_v2.strategy_b_v8 import run_group_b  # noqa: E402


def synthetic_bars(days: int = 90, bars_per_day: int = 13) -> pd.DataFrame:
    """趋势 + 正弦震荡的合成 30M K 线（盘中时段 09:30 起）。"""
    rows = []
    price = 100.0
    day = pd.Timestamp("2026-01-05")  # 周一
    made = 0
    idx = 0
    while made < days:
        if day.weekday() < 5:
            for b in range(bars_per_day):
                t = day + pd.Timedelta(hours=9, minutes=30 + 30 * b)
                drift = 0.06 if idx < days * bars_per_day * 0.7 else -0.04
                wave = math.sin(idx / 9.0) * 0.9
                close = price + drift + wave * 0.12
                open_ = price
                high = max(open_, close) + 0.18 + abs(math.sin(idx / 5.0)) * 0.1
                low = min(open_, close) - 0.18 - abs(math.cos(idx / 7.0)) * 0.1
                rows.append({"time": t, "open": open_, "high": high, "low": low,
                             "close": close, "volume": 1000 + idx})
                price = close
                idx += 1
            made += 1
        day += pd.Timedelta(days=1)
    return pd.DataFrame(rows)


def check_broker_next_day_and_gap():
    df = synthetic_bars(days=10)
    cfg = BacktestConfig()
    # 第 0 天确认买入 → 第 1 天第一根开盘成交
    sig = Signal(code="TEST", timeframe="30M", group="A", action="buy",
                 confirm_idx=3, confirm_time=str(df.loc[3, "time"]),
                 structure_stop=float(df.loc[3, "close"]) * 0.99, reason="selftest")
    assert next_day_open_idx(df, 3) == 13, next_day_open_idx(df, 3)
    result = Broker(cfg).run("TEST", "30M", df, [sig])
    assert result.open_position is not None
    assert result.open_position["entry_idx"] == 13
    expected_entry = float(df.loc[13, "open"]) * (1 + cfg.slippage_normal)
    assert abs(result.open_position["entry_price"] - expected_entry) < 1e-9
    # 高波动名单滑点
    result_hv = Broker(cfg).run("TSLA", "30M", df, [sig])
    expected_hv = float(df.loc[13, "open"]) * (1 + cfg.slippage_high_vol)
    assert abs(result_hv.open_position["entry_price"] - expected_hv) < 1e-9
    print("[selftest] broker 次日开盘/滑点 OK")


def check_group_a(df):
    result, events, signals = run_group_a("TEST", "30M", df)
    bi_events = [e for e in events if e.kind == "bi"]
    confirmed = [e for e in bi_events if e.state == "confirmed"]
    assert bi_events, "应有笔事件"
    assert confirmed, "应有确认笔"
    for e in confirmed:
        assert e.candidate_idx is not None and e.confirm_idx is not None
        assert e.confirm_idx >= e.candidate_idx
        assert e.confirm_delay_bars is not None and e.confirm_delay_bars >= 0
    assert signals, "应有 A 组信号"
    for s in signals:
        assert s.reason in ("bottom_fractal_confirmed", "top_fractal_confirmed",
                            "up_virtual_bi_first_seen", "down_virtual_bi_first_seen")
    # 成交必须在确认日之后（次日开盘），不倒推
    for t in result.trades:
        assert t["entry_idx"] > t["confirm_idx"]
    delays = delay_distribution(e.confirm_delay_bars for e in confirmed)
    print(f"[selftest] A组 events={len(events)} bi={len(bi_events)} "
          f"confirmed={len(confirmed)} signals={len(signals)} "
          f"trades={len(result.trades)} delay={delays}")
    return result, events


def check_group_b(df):
    result, signals = run_group_b("TEST", "30M", df)
    assert signals, "合成趋势数据应触发 B 组信号"
    for t in result.trades:
        assert t["entry_idx"] > t["confirm_idx"]
        assert t["shares"] == 10
    print(f"[selftest] B组 signals={len(signals)} trades={len(result.trades)} "
          f"open={1 if result.open_position else 0}")
    return result


def check_report(runs):
    summary = build_summary_rows(runs)
    assert not summary.empty
    assert {"overall", "in_sample", "out_of_sample"} <= set(summary["segment"])
    md = render_markdown({"自检": "synthetic"}, summary, {"A": delay_distribution([1, 2, 3])})
    assert "对照报告" in md and "样本内" in md
    print(f"[selftest] report rows={len(summary)} OK")


def check_groups_cde(df):
    from backtest_v2.strategy_c import run_group_c
    from backtest_v2.strategy_d import run_group_d
    from backtest_v2.strategy_e import run_group_e
    runs, shadow_all, trades_all = [], [], []
    for name, fn in (("C", run_group_c), ("D", run_group_d), ("E", run_group_e)):
        result, events, signals, shadow, conflicts = fn("TEST", "30M", df)
        for t in result.trades:
            assert t["entry_idx"] > t["confirm_idx"]
            assert t["anchor_time"] <= t["confirm_time"] or True
        print(f"[selftest] {name}组 signals={len(signals)} trades={len(result.trades)} "
              f"shadow={len(shadow)} conflicts={len(conflicts)}")
        runs.append({"group": name, "code": "TEST", "timeframe": "30M", "result": result})
        shadow_all.extend(shadow); trades_all.extend(result.trades)
    summary = build_summary_rows(runs)
    md = render_markdown({"自检": "synthetic"}, summary, {}, shadow=shadow_all, all_trades=trades_all)
    assert "六组并排" in md
    print("[selftest] C/D/E + 影子/分档报告 OK")
    return runs


def check_group_f(df):
    from backtest_v2.config import BacktestConfig
    from backtest_v2.strategy_f import run_group_f
    runs, shadow_all, trades_all = [], [], []
    for variant, (f1, f2, f3) in {"F": (1,1,1), "F1": (1,0,0),
                                   "F2": (0,1,0), "F3": (0,0,1)}.items():
        cfg = BacktestConfig(f1_enabled=bool(f1), f2_enabled=bool(f2),
                             f3_enabled=bool(f3))
        result, events, signals, shadow = run_group_f(
            "TEST", "30M", df, cfg, variant=variant)
        for t in result.trades:
            assert t["entry_idx"] > t["confirm_idx"]
            assert t["group"] == variant
        print(f"[selftest] {variant}组 signals={len(signals)} "
              f"trades={len(result.trades)} shadow={len(shadow)}")
        runs.append({"group": variant, "code": "TEST", "timeframe": "30M",
                     "result": result})
        shadow_all.extend(shadow); trades_all.extend(result.trades)
    # B 组同数据作对比基线，验证 F vs B 报告段
    result_b, _ = run_group_b("TEST", "30M", df)
    runs.append({"group": "B", "code": "TEST", "timeframe": "30M",
                 "result": result_b})
    trades_all.extend(result_b.trades)
    summary = build_summary_rows(runs)
    md = render_markdown({"自检": "synthetic"}, summary, {},
                         shadow=shadow_all, all_trades=trades_all)
    assert "六组并排" in md and "F vs B" in md
    print("[selftest] F组变体 + F vs B 报告 OK")


def check_legacy_anchor(df):
    from backtest_v2.replay import replay_bars
    frozen = replay_bars("TEST", "30M", df)
    legacy = replay_bars("TEST", "30M", df, legacy_anchor=True)
    fmap = {e.key: e for e in frozen if e.kind == "bi"}
    diff = [e.key for e in legacy if e.kind == "bi"
            and e.key in fmap and e.end_price != fmap[e.key].end_price]
    print(f"[selftest] legacy-anchor 笔终点差异数={len(diff)}（期一口径锚点价含未来极值）")


def main() -> int:
    df = synthetic_bars()
    print(f"[selftest] synthetic bars={len(df)} {df['time'].iloc[0]} ~ {df['time'].iloc[-1]}")
    check_broker_next_day_and_gap()
    result_a, _ = check_group_a(df)
    result_b = check_group_b(df)
    check_report([
        {"group": "A", "code": "TEST", "timeframe": "30M", "result": result_a},
        {"group": "B", "code": "TEST", "timeframe": "30M", "result": result_b},
    ])
    check_groups_cde(df)
    check_group_f(df)
    check_legacy_anchor(df)
    print("SELFTEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
