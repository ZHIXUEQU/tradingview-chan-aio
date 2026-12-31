# -*- coding: utf-8 -*-
"""期三 dry-run：冻结规则 B+F2（v8 梯子主体 + 中枢上沿压力否决）。

- 周期：2H 执行，1H 只记录不执行；15 只默认名单；每只 10 股一仓位。
- 时序（北京时间早上调度最后一步）：扫描上一美股交易日确认的信号落表，
  对已到执行日（次一交易日开盘 bar 已存在）的 pending 信号虚拟成交，
  按最新收盘更新浮动盈亏，生成日报并发 Discord+邮件。
- 三开关：scan / notify / execute 独立；关 execute 只记信号不成交。
- 幂等：信号唯一键 + 成交 idempotency_key，--date 补跑重复执行不重复记账。
- 手动运行（chan.py/ 目录下）：
    python -m backtest_v2.dryrun --date 2026-12-24
    python -m backtest_v2.dryrun --no-execute        # 只扫描+日报
    python -m backtest_v2.dryrun --no-notify         # 不发 Discord/邮件
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Optional

import pandas as pd

from .broker import normalize_bars
from .config import DEFAULT_SYMBOLS, BacktestConfig
from .dryrun_store import MemoryStore, PgStore
from .strategy_f import run_group_f

EXEC_TIMEFRAME = "2H"
RECORD_TIMEFRAMES = ["2H", "1H"]


@dataclass
class DryRunSwitches:
    scan: bool = True
    notify: bool = True
    execute: bool = True


def _f2_config() -> BacktestConfig:
    cfg = BacktestConfig()
    cfg.f1_enabled = False   # F1 负增量，砍
    cfg.f2_enabled = True    # 唯一正增量，留
    cfg.f3_enabled = False   # F3 负增量，砍
    return cfg


def scan_signals(store, bars_by_key: dict, target_date: str,
                 cfg: BacktestConfig | None = None) -> dict:
    """扫描 target_date（美股交易日）确认的 B+F2 信号与 F2 否决，落 signal_log。

    bars_by_key: {(code, timeframe): df}，df 含 time/open/high/low/close。
    2H 信号 status=pending 待执行；1H status=recorded 只记录；否决 status=vetoed。
    """
    cfg = cfg or _f2_config()
    stats = {"signals": 0, "vetoed": 0, "recorded": 0, "duplicates": 0}
    for (code, tf), raw in sorted(bars_by_key.items()):
        df = normalize_bars(raw)
        df = df[df["time"].dt.date <= date.fromisoformat(target_date)].reset_index(drop=True)
        if len(df) < 120:
            continue
        _result, _events, signals, shadow = run_group_f(
            code, tf, df, config=cfg, variant="F2")
        for sig in signals:
            if str(sig.confirm_time)[:10] != target_date:
                continue
            status = "pending" if tf == EXEC_TIMEFRAME else "recorded"
            sid = store.insert_signal({
                "signal_date": target_date, "code": code, "timeframe": tf,
                "direction": sig.action, "reason": sig.reason,
                "veto_reason": None, "reference_price": sig.anchor_price,
                "stop_price": sig.structure_stop, "status": status,
                "event_key": sig.event_key, "confirm_time": sig.confirm_time,
            })
            if sid is None:
                stats["duplicates"] += 1
            elif status == "pending":
                stats["signals"] += 1
            else:
                stats["recorded"] += 1
        for rec in shadow:
            if str(rec["confirm_time"])[:10] != target_date:
                continue
            sid = store.insert_signal({
                "signal_date": target_date, "code": code, "timeframe": tf,
                "direction": "buy", "reason": "f2_veto",
                "veto_reason": rec["filter_reason"],
                "reference_price": rec["anchor_price"], "stop_price": None,
                "status": "vetoed",
                "event_key": f"F2|veto|{rec['confirm_time']}",
                "confirm_time": rec["confirm_time"],
            })
            if sid is None:
                stats["duplicates"] += 1
            else:
                stats["vetoed"] += 1
    return stats


def execute_pending(store, bars_by_key: dict, cfg: BacktestConfig | None = None) -> dict:
    """执行已到次一交易日开盘的 pending 信号（2H），虚拟成交记账。

    执行价 = 信号日之后第一根 2H bar 开盘价 ± 滑点；手续费 0.05%。
    一代码一仓位：已有持仓的 buy、空仓的 sell 直接过期。
    止损检查：持仓收盘跌破止损位 → 生成次日开盘卖出（与回测口径一致），
    由本函数在下一交易日 bar 出现时执行，exit_reason=stop_loss。
    """
    cfg = cfg or _f2_config()
    stats = {"executed": 0, "expired": 0, "waiting": 0, "stop_loss": 0}
    for sig in store.pending_signals():
        code, tf = sig["code"], sig["timeframe"]
        raw = bars_by_key.get((code, tf))
        if raw is None:
            stats["waiting"] += 1
            continue
        df = normalize_bars(raw)
        sig_date = date.fromisoformat(str(sig["signal_date"])[:10])
        later = df[df["time"].dt.date > sig_date]
        if later.empty:
            stats["waiting"] += 1
            continue
        bar = later.iloc[0]
        pos = store.get_position(code, tf)
        slip = cfg.slippage_for(code)
        if sig["direction"] == "buy":
            if pos:
                store.update_signal_status(sig["id"], "expired")
                stats["expired"] += 1
                continue
            price = float(bar["open"]) * (1 + slip)
            fee = price * cfg.shares * cfg.fee_rate
            stop = sig.get("stop_price")
            cap = price * (1 - cfg.stop_cap_pct)
            stop_price = max(float(stop), cap) if stop else cap
            tid = store.insert_trade({
                "signal_id": sig["id"], "code": code, "timeframe": tf,
                "direction": "buy", "quantity": cfg.shares, "price": price,
                "trade_time": str(bar["time"]), "fee": fee,
                "realized_pnl": None, "exit_reason": None,
                "idempotency_key": f"dryrun|{sig['id']}|buy",
            })
            if tid is not None:
                store.upsert_position({
                    "code": code, "timeframe": tf, "quantity": cfg.shares,
                    "cost_price": price, "entry_signal_id": sig["id"],
                    "stop_price": stop_price,
                    "entry_date": str(bar["time"])[:10],
                })
                stats["executed"] += 1
            store.update_signal_status(sig["id"], "executed")
        else:  # sell
            if not pos:
                store.update_signal_status(sig["id"], "expired")
                stats["expired"] += 1
                continue
            price = float(bar["open"]) * (1 - slip)
            fee = price * cfg.shares * cfg.fee_rate
            cost = float(pos["cost_price"])
            realized = (price - cost) * cfg.shares - fee - cost * cfg.shares * cfg.fee_rate
            tid = store.insert_trade({
                "signal_id": sig["id"], "code": code, "timeframe": tf,
                "direction": "sell", "quantity": cfg.shares, "price": price,
                "trade_time": str(bar["time"]), "fee": fee,
                "realized_pnl": realized,
                "exit_reason": sig.get("reason") or "signal_sell",
                "idempotency_key": f"dryrun|{sig['id']}|sell",
            })
            if tid is not None:
                store.delete_position(code, tf)
                stats["executed"] += 1
            store.update_signal_status(sig["id"], "executed")
    return stats


def check_stop_loss(store, bars_by_key: dict, cfg: BacktestConfig | None = None) -> int:
    """持仓最新收盘跌破止损位 → 落一条 pending 卖出信号（次日开盘执行）。"""
    cfg = cfg or _f2_config()
    created = 0
    for pos in store.all_positions():
        raw = bars_by_key.get((pos["code"], pos["timeframe"]))
        if raw is None or not pos.get("stop_price"):
            continue
        df = normalize_bars(raw)
        last = df.iloc[-1]
        if float(last["close"]) < float(pos["stop_price"]):
            sid = store.insert_signal({
                "signal_date": str(last["time"])[:10], "code": pos["code"],
                "timeframe": pos["timeframe"], "direction": "sell",
                "reason": "stop_loss", "veto_reason": None,
                "reference_price": float(last["close"]),
                "stop_price": float(pos["stop_price"]), "status": "pending",
                "event_key": f"stop|{pos['code']}|{pos['entry_date']}",
                "confirm_time": str(last["time"]),
            })
            if sid is not None:
                created += 1
    return created


def update_pnl(store, bars_by_key: dict, target_date: str) -> int:
    """按 target_date 收盘更新持仓浮动盈亏与累计已实现。"""
    n = 0
    for pos in store.all_positions():
        raw = bars_by_key.get((pos["code"], pos["timeframe"]))
        if raw is None:
            continue
        df = normalize_bars(raw)
        day = df[df["time"].dt.date <= date.fromisoformat(target_date)]
        if day.empty:
            continue
        close = float(day.iloc[-1]["close"])
        floating = (close - float(pos["cost_price"])) * int(pos["quantity"])
        store.upsert_pnl({
            "pnl_date": target_date, "code": pos["code"],
            "timeframe": pos["timeframe"], "close_price": close,
            "floating_pnl": floating,
            "cumulative_realized_pnl": store.cumulative_realized(
                pos["code"], pos["timeframe"]),
        })
        n += 1
    return n


def build_report(store, target_date: str, scan_stats: dict, exec_stats: dict) -> str:
    signals = store.signals_on(target_date)
    trades = store.trades_on(target_date)
    positions = store.all_positions()
    vetoed = [s for s in signals if s["status"] == "vetoed"]
    lines = [f"dry-run 日报 {target_date}（B+F2，2H 执行 / 1H 记录）",
             f"新信号 {scan_stats.get('signals', 0)}，1H 记录 {scan_stats.get('recorded', 0)}，"
             f"F2 否决 {scan_stats.get('vetoed', 0)}，执行成交 {exec_stats.get('executed', 0)}，"
             f"过期 {exec_stats.get('expired', 0)}，待执行 {exec_stats.get('waiting', 0)}"]
    if signals:
        lines.append("— 信号 —")
        for s in signals:
            ct = s.get("confirm_time")
            ct_str = ct.strftime("%H:%M") if hasattr(ct, "strftime") else str(ct or "")[11:16]
            lines.append(f"{s['code']} {s['timeframe']} {s['direction']} "
                         f"{s['status']} {s.get('reason') or ''}"
                         f"{' ' + ct_str if ct_str else ''}"
                         f"{' 否决:' + s['veto_reason'] if s.get('veto_reason') else ''}")
    if trades:
        lines.append("— 成交 —")
        for t in trades:
            pnl = t.get("realized_pnl")
            lines.append(f"{t['code']} {t['direction']} {t['quantity']}股 "
                         f"@{float(t['price']):.2f}"
                         f"{f' 已实现 {float(pnl):+.2f}' if pnl is not None else ''}")
    lines.append(f"— 持仓 {len(positions)} 只 —")
    for p in positions:
        lines.append(f"{p['code']} {p['timeframe']} {p['quantity']}股 "
                     f"成本 {float(p['cost_price']):.2f} 止损 {float(p['stop_price'] or 0):.2f} "
                     f"入场 {p['entry_date']}")
    if vetoed:
        lines.append(f"F2 否决 {len(vetoed)} 个（中枢上沿压力），影子跟踪见周度回顾。")
    return "\n".join(lines)


def send_report(text: str, target_date: str) -> dict:
    """复用现有 discord_notify / email_notify；任一失败不阻断另一渠道。"""
    result = {}
    try:
        from discord_notify import send_discord_message
        send_discord_message(text)
        result["discord"] = "ok"
    except Exception as e:  # noqa: BLE001
        result["discord"] = f"error: {e}"
    try:
        from email_notify import send_email
        send_email(f"dry-run 日报 {target_date}", text)
        result["email"] = "ok"
    except Exception as e:  # noqa: BLE001
        result["email"] = f"error: {e}"
    return result


def load_bars(symbols: list[str]) -> dict:
    """经现有 kline_loader 读 VPS 本地 Supabase kline 表。"""
    from kline_loader import load_kline_df
    bars = {}
    for code in symbols:
        for tf in RECORD_TIMEFRAMES:
            try:
                df = load_kline_df(code, tf)
                if df is not None and len(df):
                    bars[(code, tf)] = df
            except Exception as e:  # noqa: BLE001
                print(f"[dryrun] {code} {tf} 读数失败跳过: {e}")
    return bars


def run_dryrun(target_date: str, switches: DryRunSwitches | None = None,
               store=None, bars_by_key: dict | None = None,
               symbols: list[str] | None = None,
               notify_fn: Callable[[str, str], dict] | None = None) -> dict:
    switches = switches or DryRunSwitches()
    store = store or PgStore()
    bars = bars_by_key if bars_by_key is not None else load_bars(symbols or DEFAULT_SYMBOLS)
    # target 为自然日时对齐到 kline 最新交易日（周一早上 target=周日 -> 上周五）
    _dates = [str(df["time"].max())[:10] for df in bars.values()
              if df is not None and len(df) and "time" in df]
    _le = [d for d in _dates if d <= target_date]
    if _le:
        target_date = max(_le)
    scan_stats = {"signals": 0, "vetoed": 0, "recorded": 0, "duplicates": 0}
    exec_stats = {"executed": 0, "expired": 0, "waiting": 0, "stop_loss": 0}
    if switches.scan:
        scan_stats = scan_signals(store, bars, target_date)
        exec_stats["stop_loss"] = check_stop_loss(store, bars)
    if switches.execute:
        exec_stats.update(execute_pending(store, bars))
    update_pnl(store, bars, target_date)
    report = build_report(store, target_date, scan_stats, exec_stats)
    notify_result = None
    if switches.notify:
        # 重复扫描同一交易日（如周六已扫周五、周一 target 对齐回周五）：
        # 本次无新信号、无成交、无新止损时不重复发日报，记账幂等不受影响。
        # 零信号日无重复标记，仍会发日报（与首次零信号日报无法区分）。
        _new = (scan_stats.get("signals", 0) + scan_stats.get("recorded", 0)
                + scan_stats.get("vetoed", 0))
        if (_new == 0 and scan_stats.get("duplicates", 0) > 0
                and exec_stats.get("executed", 0) == 0
                and exec_stats.get("stop_loss", 0) == 0):
            notify_result = {"skipped": "duplicate_target", "date": target_date}
        else:
            notify_result = (notify_fn or send_report)(report, target_date)
    return {"date": target_date, "scan": scan_stats, "execute": exec_stats,
            "report": report, "notify": notify_result}


def main():
    p = argparse.ArgumentParser(description="期三 dry-run（B+F2，2H 执行/1H 记录）")
    p.add_argument("--date", default=(date.today() - timedelta(days=1)).isoformat(),
                   help="扫描的美股交易日 YYYY-MM-DD，默认昨天")
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    p.add_argument("--no-scan", action="store_true")
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--no-execute", action="store_true")
    args = p.parse_args()
    switches = DryRunSwitches(scan=not args.no_scan, notify=not args.no_notify,
                              execute=not args.no_execute)
    out = run_dryrun(args.date, switches=switches,
                     symbols=[s.strip().upper() for s in args.symbols.split(",") if s.strip()])
    print(out["report"])
    print(f"[dryrun] scan={out['scan']} execute={out['execute']} notify={out['notify']}")


if __name__ == "__main__":
    main()
