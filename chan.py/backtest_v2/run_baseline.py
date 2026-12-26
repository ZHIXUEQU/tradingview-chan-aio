# -*- coding: utf-8 -*-
"""backtest_v2 手动入口：单独脚本触发，不依赖每日调度。

在 chan.py/ 目录下运行（与现有 run_v7_bi.py / run_v8_byma.py 相同习惯）：
  python -m backtest_v2.run_baseline --groups A,B --symbols TSLA,NVDA --timeframes 30M,1H
  python backtest_v2/run_baseline.py --groups A --symbols QQQ --timeframes 1H \
      --start 2023-07-01 --end 2026-12-24 --output-dir backtest_v2/results

数据经 kline_loader.load_kline_df 读 kline 表（VPS 本地 Supabase，
连接由现有环境变量配置，本脚本不读不写任何凭据）。
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

_CHAN_ROOT = Path(__file__).resolve().parent.parent
if str(_CHAN_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT))
if str(_CHAN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(_CHAN_ROOT.parent))

from backtest_v2.config import DEFAULT_SYMBOLS, BacktestConfig  # noqa: E402
from backtest_v2.report import build_summary_rows, delay_distribution, render_markdown  # noqa: E402
from backtest_v2.strategy_a_v7 import run_group_a  # noqa: E402
from backtest_v2.strategy_b_v8 import run_group_b  # noqa: E402
from backtest_v2.replay import replay_bars  # noqa: E402
from backtest_v2.strategy_c import run_group_c  # noqa: E402
from backtest_v2.strategy_d import run_group_d  # noqa: E402
from backtest_v2.strategy_e import run_group_e  # noqa: E402
from backtest_v2.strategy_f import run_group_f  # noqa: E402

F_VARIANTS = {  # 变体标签 -> (f1, f2, f3)
    "F": (True, True, True), "F1": (True, False, False),
    "F2": (False, True, False), "F3": (False, False, True),
    "F12": (True, True, False), "F13": (True, False, True),
    "F23": (False, True, True),
}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="backtest_v2 A/B/C/D/E/F 对照（手动触发）")
    p.add_argument("--groups", default="ALL", help="组别：A,B,C,D,E,F 或 ALL")
    p.add_argument("--f-variants", default=None,
                   help="F 变体，逗号分隔：F,F1,F2,F3,F12,F13,F23（定位单项增量）")
    p.add_argument("--f1-window", type=int, default=5, help="F1 等待窗口根数")
    p.add_argument("--f1-drop", action="store_true",
                   help="F1 窗口内无笔确认则放弃入场（默认不丢、只延迟）")
    p.add_argument("--legacy-anchor", action="store_true",
                   help="复现期一口径：笔确认后终点继续改写（锚点价含未来极值）")
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS),
                   help="代码清单，逗号分隔（默认 15 只，去YINN/YANG）")
    p.add_argument("--timeframes", default="1H,2H,30M",
                   help="周期，逗号分隔：30M,1H,2H,4H,1D,15M")
    p.add_argument("--enable-2h", action="store_true", default=True,
                   help="启用 2H（期二默认打开测试）")
    p.add_argument("--disable-2h", action="store_true", help="关闭 2H")
    p.add_argument("--start", default=None, help="数据起始日期，如 2023-07-01")
    p.add_argument("--end", default=None, help="数据结束日期（不含），如 2026-12-25")
    p.add_argument("--output-dir", default=str(Path(__file__).parent / "results"),
                   help="输出目录")
    p.add_argument("--ensure-data", action="store_true",
                   help="跑前先 ensure_kline_data 更新 kline 表（默认不更新，只读现有数据）")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    groups = [g.strip().upper() for g in args.groups.split(",") if g.strip()]
    if "ALL" in groups:
        groups = ["A", "B", "C", "D", "E", "F"]
    if args.disable_2h:
        args.enable_2h = False
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    timeframes = [t.strip().upper() for t in args.timeframes.split(",") if t.strip()]
    if not args.enable_2h and "2H" in timeframes:
        print("[backtest_v2] 2H 未启用（--enable-2h 打开），跳过 2H")
        timeframes = [t for t in timeframes if t != "2H"]
    config = BacktestConfig(enable_2h=args.enable_2h, f1_window=args.f1_window,
                            f1_drop=args.f1_drop, legacy_anchor=args.legacy_anchor)
    f_variants = ([v.strip().upper() for v in args.f_variants.split(",") if v.strip()]
                  if args.f_variants else ["F"])
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    import kline_loader  # 延迟导入：自检/合成数据路径不需要数据库

    if args.ensure_data:
        kline_loader.ensure_kline_data(symbols, timeframes)

    runs, all_trades, all_signals, all_events, all_shadow = [], [], [], [], []
    delays: dict[str, list] = {g: [] for g in "ABCDEF"}
    started = time.time()
    for code in symbols:
        for tf in timeframes:
            try:
                df = kline_loader.load_kline_df(code, tf, start=args.start, end=args.end)
            except Exception as exc:  # 单代码/周期失败不中断整批
                print(f"[backtest_v2] {code} {tf} 数据读取失败，跳过: {exc}")
                continue
            if df is None or len(df) < 80:
                print(f"[backtest_v2] {code} {tf} 数据不足（{0 if df is None else len(df)} 根），跳过")
                continue
            events = replay_bars(code, tf, df, legacy_anchor=args.legacy_anchor) if set(groups) & set("ACDEF") else []
            if events:
                all_events.extend(e.to_row() for e in events)
                delays["A"].extend(e.confirm_delay_bars for e in events
                                   if e.kind == "bi" and e.state == "confirmed")
            for group in groups:
                t0 = time.time()
                if group == "A":
                    result, events, signals = run_group_a(code, tf, df, config, events)
                elif group == "B":
                    result, signals = run_group_b(code, tf, df, config)
                elif group in ("C", "D", "E"):
                    fn = {"C": run_group_c, "D": run_group_d, "E": run_group_e}[group]
                    result, events, signals, shadow, _conf = fn(code, tf, df, config, events)
                    all_shadow.extend(shadow)
                elif group == "F":
                    for variant in f_variants:
                        if variant not in F_VARIANTS:
                            print(f"[backtest_v2] 未知 F 变体 {variant}，跳过")
                            continue
                        f1, f2, f3 = F_VARIANTS[variant]
                        vcfg = BacktestConfig(
                            **{**config.__dict__, "f1_enabled": f1,
                               "f2_enabled": f2, "f3_enabled": f3})
                        result, events, signals, shadow = run_group_f(
                            code, tf, df, vcfg, events, variant=variant)
                        all_shadow.extend(shadow)
                        runs.append({"group": variant, "code": code,
                                     "timeframe": tf, "result": result})
                        all_trades.extend(result.trades)
                        all_signals.extend(s.to_row() for s in signals)
                        print(f"[backtest_v2] {variant} {code} {tf}: bars={len(df)} "
                              f"signals={len(signals)} trades={len(result.trades)} "
                              f"open={1 if result.open_position else 0}")
                    continue
                else:
                    print(f"[backtest_v2] 未知组别 {group}，跳过")
                    continue
                runs.append({"group": group, "code": code, "timeframe": tf, "result": result})
                all_trades.extend(result.trades)
                all_signals.extend(s.to_row() for s in signals)
                print(f"[backtest_v2] {group} {code} {tf}: bars={len(df)} "
                      f"signals={len(signals)} trades={len(result.trades)} "
                      f"open={1 if result.open_position else 0} "
                      f"elapsed={time.time() - t0:.1f}s")

    summary = build_summary_rows(runs)
    header = {
        "生成时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "组别": ",".join(groups), "代码": ",".join(symbols),
        "周期": ",".join(timeframes), "enable_2h": args.enable_2h,
        "数据区间": f"{args.start or '最早'} ~ {args.end or '最新'}",
        "总耗时秒": round(time.time() - started, 1),
        "口径": "次日开盘成交/滑点0.05%·0.15%/手续费0.05%双边/10股/止损上限5%",
        "anchor口径": "legacy(期一)" if args.legacy_anchor else "frozen(期二现行)",
        "F变体": ",".join(f_variants) if "F" in groups else "-",
    }
    report_md = render_markdown(
        header, summary, {g: delay_distribution(d) for g, d in delays.items() if d},
        shadow=all_shadow, all_trades=all_trades)

    summary_path = out_dir / f"summary_{stamp}.csv"
    trades_path = out_dir / f"trades_{stamp}.csv"
    signals_path = out_dir / f"signals_{stamp}.csv"
    events_path = out_dir / f"events_{stamp}.csv"
    report_path = out_dir / f"report_{stamp}.md"
    summary.to_csv(summary_path, index=False, encoding="utf-8-sig")
    pd.DataFrame(all_trades).to_csv(trades_path, index=False, encoding="utf-8-sig")
    pd.DataFrame(all_signals).to_csv(signals_path, index=False, encoding="utf-8-sig")
    pd.DataFrame(all_events).to_csv(events_path, index=False, encoding="utf-8-sig")
    pd.DataFrame(all_shadow).to_csv(out_dir / f"shadow_{stamp}.csv",
                                    index=False, encoding="utf-8-sig")
    report_path.write_text(report_md, encoding="utf-8")
    print(f"[backtest_v2] 完成。报告: {report_path}")
    print(f"[backtest_v2] 汇总: {summary_path}  交易: {trades_path}  "
          f"信号: {signals_path}  事件: {events_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
