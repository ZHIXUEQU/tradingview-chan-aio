# -*- coding: utf-8 -*-
"""统一统计：A/B 同一口径，样本内/外分开，确认延迟与跳空止损单独统计。"""
from __future__ import annotations

import math
from typing import Any, Iterable

import pandas as pd

from .config import FOCUS_SYMBOLS, LEVERAGED_ETF


def _max_drawdown_pct(pnl_pcts: list[float]) -> float:
    equity, peak, max_dd = 1.0, 1.0, 0.0
    for pct in pnl_pcts:
        equity *= 1 + pct / 100
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100)
    return max_dd


def summarize_trades(trades: list[dict[str, Any]], total_bars: int = 0,
                     holding_bars: int = 0) -> dict[str, Any]:
    if not trades:
        return {"trades": 0, "win_rate_pct": None, "avg_pnl_pct": None,
                "profit_factor": None, "expectancy_pct": None,
                "max_drawdown_pct": None, "total_pnl_abs": 0.0,
                "in_market_pct": (holding_bars / total_bars * 100) if total_bars else None,
                "turnover": 0, "stop_loss_count": 0, "gap_extra_loss_pct_sum": 0.0,
                "noise_zone_trades": 0}
    pcts = [float(t["pnl_pct"]) for t in trades]
    wins = [p for p in pcts if p > 0]
    losses = [p for p in pcts if p <= 0]
    gross_win, gross_loss = sum(wins), abs(sum(losses))
    return {
        "trades": len(trades),
        "win_rate_pct": len(wins) / len(pcts) * 100,
        "avg_pnl_pct": sum(pcts) / len(pcts),
        "avg_win_pct": (gross_win / len(wins)) if wins else None,
        "avg_loss_pct": (sum(losses) / len(losses)) if losses else None,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "expectancy_pct": sum(pcts) / len(pcts),
        "max_drawdown_pct": _max_drawdown_pct(pcts),
        "total_pnl_abs": sum(float(t["pnl_abs"]) for t in trades),
        "in_market_pct": (holding_bars / total_bars * 100) if total_bars else None,
        "turnover": len(trades) * 2,
        "stop_loss_count": sum(1 for t in trades if str(t.get("exit_reason", "")).startswith("stop_loss")),
        "gap_extra_loss_pct_sum": sum(float(t.get("gap_extra_loss_pct") or 0) for t in trades),
        "noise_zone_trades": sum(1 for t in trades if t.get("stop_noise_zone")),
    }


def delay_distribution(delays: Iterable[int | None]) -> dict[str, Any]:
    vals = sorted(int(d) for d in delays if d is not None)
    if not vals:
        return {"count": 0, "mean": None, "median": None, "p90": None, "max": None}
    def pct(p: float) -> float:
        k = min(len(vals) - 1, max(0, math.ceil(p / 100 * len(vals)) - 1))
        return float(vals[k])
    return {"count": len(vals), "mean": sum(vals) / len(vals),
            "median": pct(50), "p90": pct(90), "max": float(vals[-1])}


def build_summary_rows(runs: list[dict[str, Any]]) -> pd.DataFrame:
    """runs: [{group, code, timeframe, result(BrokerResult), events?}] → 汇总表。

    每组每代码每周期一行 overall，另加 in_sample/out_of_sample 两行；
    末尾加分组汇总行（重点7只/其余/杠杆ETF，code 列标注）。
    """
    rows: list[dict[str, Any]] = []
    for run in runs:
        result = run["result"]
        trades = result.trades
        for segment in ("overall", "in_sample", "out_of_sample"):
            seg_trades = trades if segment == "overall" else [
                t for t in trades if t.get("segment") == segment]
            row = {"group": run["group"], "code": run["code"],
                   "timeframe": run["timeframe"], "segment": segment,
                   "open_position": 1 if result.open_position else 0,
                   "ignored_signals": len(result.ignored_signals)}
            row.update(summarize_trades(
                seg_trades,
                total_bars=result.total_bars if segment == "overall" else 0,
                holding_bars=result.holding_bars if segment == "overall" else 0))
            rows.append(row)
    # 分组汇总（overall）
    for group in sorted({r["group"] for r in runs}):
        for tf in sorted({r["timeframe"] for r in runs if r["group"] == group}):
            subset = [r for r in runs if r["group"] == group and r["timeframe"] == tf]
            buckets = {
                "ALL": subset,
                "FOCUS7": [r for r in subset if r["code"] in FOCUS_SYMBOLS],
                "OTHERS": [r for r in subset if r["code"] not in FOCUS_SYMBOLS],
                "LEVERAGED_ETF": [r for r in subset if r["code"] in LEVERAGED_ETF],
            }
            for name, bucket in buckets.items():
                if not bucket:
                    continue
                trades = [t for r in bucket for t in r["result"].trades]
                row = {"group": group, "code": name, "timeframe": tf,
                       "segment": "overall",
                       "open_position": sum(1 for r in bucket if r["result"].open_position),
                       "ignored_signals": sum(len(r["result"].ignored_signals) for r in bucket)}
                row.update(summarize_trades(
                    trades,
                    total_bars=sum(r["result"].total_bars for r in bucket),
                    holding_bars=sum(r["result"].holding_bars for r in bucket)))
                rows.append(row)
    return pd.DataFrame(rows)


def _md_table(df: pd.DataFrame, cols: list[str]) -> str:
    cols = [c for c in cols if c in df.columns]
    lines = ["| " + " | ".join(cols) + " |",
             "|" + "|".join("---" for _ in cols) + "|"]
    for _, row in df.iterrows():
        cells = []
        for c in cols:
            v = row[c]
            cells.append("" if v is None or (isinstance(v, float) and math.isnan(v))
                         else f"{v:.4f}" if isinstance(v, float) else str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_markdown(header: dict[str, Any], summary: pd.DataFrame,
                    delays_by_group: dict[str, dict[str, Any]],
                    shadow: list[dict[str, Any]] | None = None,
                    all_trades: list[dict[str, Any]] | None = None) -> str:
    lines = ["# backtest_v2 A/B/C/D/E/F 对照报告", ""]
    for k, v in header.items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## 确认延迟分布（预警→确认，根数）", ""]
    for group, dist in sorted(delays_by_group.items()):
        lines.append(f"- {group} 组: {dist}")
    lines += ["", "## 汇总（overall）", ""]
    overall = summary[summary["segment"] == "overall"] if not summary.empty else summary
    if overall.empty:
        lines.append("无交易。")
    else:
        cols = ["group", "code", "timeframe", "trades", "win_rate_pct", "avg_pnl_pct",
                "profit_factor", "max_drawdown_pct", "total_pnl_abs", "in_market_pct",
                "stop_loss_count", "gap_extra_loss_pct_sum", "noise_zone_trades"]
        lines.append(_md_table(overall, cols))
    lines += ["", "## 样本内 / 样本外", ""]
    seg = summary[summary["segment"] != "overall"] if not summary.empty else summary
    if seg.empty:
        lines.append("无数据。")
    else:
        cols = ["group", "code", "timeframe", "segment", "trades", "win_rate_pct",
                "avg_pnl_pct", "profit_factor", "max_drawdown_pct"]
        lines.append(_md_table(seg, cols))
    # 五组并排（ALL 行）+ 净值回撤
    if all_trades is not None and not overall.empty:
        lines += ["", "## 六组并排对比（ALL，净值回撤口径）", ""]
        comp = overall[overall["code"] == "ALL"].copy()
        if not comp.empty:
            comp["equity_max_dd_pct"] = [
                equity_max_drawdown_pct([t for t in all_trades
                                         if t.get("group") == r.group and t.get("timeframe") == r.timeframe])
                for r in comp.itertuples()]
            lines.append(_md_table(comp, ["group", "timeframe", "trades", "win_rate_pct",
                "avg_pnl_pct", "profit_factor", "equity_max_dd_pct", "in_market_pct"]))
        fb = f_vs_b_summary(comp)
        if not fb.empty:
            lines += ["", "## F vs B 对比（同周期增量）", "",
                      _md_table(fb, ["group", "timeframe", "trades", "trades_delta_vs_b",
                                     "avg_pnl_pct", "avg_delta_vs_b", "profit_factor",
                                     "pf_delta_vs_b", "win_rate_pct"])]
        qs = quality_summary(all_trades)
        if not qs.empty:
            lines += ["", "## 质量分级统计（C级单独）", "",
                      _md_table(qs, ["group", "timeframe", "quality_grade", "trades",
                                     "avg_pnl_pct", "win_rate_pct"])]
        es = exit_tier_summary(all_trades)
        if not es.empty:
            lines += ["", "## 离场分档统计", "",
                      _md_table(es, ["group", "timeframe", "exit_reason", "count",
                                     "avg_pnl_pct", "win_rate_pct"])]
    if shadow:
        ss = shadow_summary(shadow)
        if not ss.empty:
            lines += ["", "## 影子统计（被过滤信号假设成绩，A式离场不含止损）", "",
                      _md_table(ss, ["group", "timeframe", "filter_reason", "count",
                                     "hypo_avg_pnl_pct", "hypo_win_rate_pct"])]
    lines += ["", "> 口径：次日开盘成交，滑点普通0.05%/高波动0.15%，手续费0.05%双边，"
              "固定10股一代码一仓位，止损上限5%、最小距离1%只标记。"
              "30M 样本约九个半月，结论以 1H 为主、30M 为辅。"]
    return "\n".join(lines) + "\n"


def equity_max_drawdown_pct(trades: list[dict[str, Any]], initial: float = 10000.0) -> float:
    """净值曲线回撤：初始资金 + 已实现盈亏累计（按平仓时间），替代逐笔累加口径。"""
    equity = peak = initial
    max_dd = 0.0
    for t in sorted(trades, key=lambda x: str(x.get("exit_time", ""))):
        equity += float(t.get("pnl_abs") or 0)
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100)
    return max_dd


def shadow_summary(shadow: list[dict[str, Any]]) -> pd.DataFrame:
    if not shadow:
        return pd.DataFrame()
    rows = []
    df = pd.DataFrame(shadow)
    for (group, tf, reason), g in df.groupby(["group", "timeframe", "filter_reason"]):
        rows.append({"group": group, "timeframe": tf, "filter_reason": reason,
                     "count": len(g), "hypo_avg_pnl_pct": g["hypo_pnl_pct"].mean(),
                     "hypo_win_rate_pct": (g["hypo_pnl_pct"] > 0).mean() * 100})
    return pd.DataFrame(rows)


def quality_summary(trades: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    df = pd.DataFrame([t for t in trades if t.get("quality_grade")])
    if df.empty:
        return df
    for (group, tf, q), g in df.groupby(["group", "timeframe", "quality_grade"]):
        rows.append({"group": group, "timeframe": tf, "quality_grade": q,
                     "trades": len(g), "avg_pnl_pct": g["pnl_pct"].mean(),
                     "win_rate_pct": (g["pnl_pct"] > 0).mean() * 100})
    return pd.DataFrame(rows)


def exit_tier_summary(trades: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    df = pd.DataFrame(trades)
    if df.empty or "exit_reason" not in df:
        return pd.DataFrame()
    for (group, tf, reason), g in df.groupby(["group", "timeframe", "exit_reason"]):
        rows.append({"group": group, "timeframe": tf, "exit_reason": reason,
                     "count": len(g), "avg_pnl_pct": g["pnl_pct"].mean(),
                     "win_rate_pct": (g["pnl_pct"] > 0).mean() * 100})
    return pd.DataFrame(rows)


def f_vs_b_summary(comp: pd.DataFrame) -> pd.DataFrame:
    """F 及其变体相对同周期 B 的增量（comp 为 ALL 并排表）。"""
    rows = []
    b_rows = {r.timeframe: r for r in comp.itertuples() if r.group == "B"}
    for r in comp.itertuples():
        if not str(r.group).startswith("F") or r.timeframe not in b_rows:
            continue
        b = b_rows[r.timeframe]
        rows.append({
            "group": r.group, "timeframe": r.timeframe, "trades": r.trades,
            "trades_delta_vs_b": r.trades - b.trades,
            "avg_pnl_pct": r.avg_pnl_pct,
            "avg_delta_vs_b": (r.avg_pnl_pct - b.avg_pnl_pct)
                if pd.notna(r.avg_pnl_pct) and pd.notna(b.avg_pnl_pct) else None,
            "profit_factor": r.profit_factor,
            "pf_delta_vs_b": (r.profit_factor - b.profit_factor)
                if pd.notna(r.profit_factor) and pd.notna(b.profit_factor) else None,
            "win_rate_pct": r.win_rate_pct,
        })
    return pd.DataFrame(rows)
