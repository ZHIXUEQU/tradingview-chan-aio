# -*- coding: utf-8 -*-
"""dry-run：M_ma60 虚笔存在+存活1根+阳K蓝梯子金叉规则（2027-01-02 定版）。

- 入场：底分型中1锚点+2起无上限、向上虚笔存在期间的触发根
  记入场信号，后续+1根不消失且期间收盘不破锚点低点才确认
  （确认根=出现根+2，成交确认次一交易日开盘；虚笔消失/破锚点
  放弃，无满足根放弃）；入场K线另须阳K
  （close>=open）、收盘>=蓝下沿、蓝整体在黄上方
  （blue_lower>yellow_upper），不判 MA60/F2；
  止损窗口：锚点+2/+3/+4 内收盘破中1低点即止损，+5 起失效；
  离场任一触发：严定义死叉（蓝上沿跌破黄下沿边沿）、向下虚笔
  candidate 且蓝下沿在黄下沿下方、止损窗口内破锚点；
  向下笔确认/破蓝梯子下方/神奇九转只留7/顶分型锚点+2..+4窗口内
  向下虚笔首次出现，只记录预警不离场。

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
from .strategy_b_v8 import prepare_indicators
from .strategy_m import run_m_ma60

EXEC_TIMEFRAME = "2H"
# M_ma60 新规则信号 reason 白名单；不在名单内的 pending 为旧规则信号
M_MA60_REASONS = {"bottom_fractal_virtualbi_nowindow_survive1_yang_blue", "exit_death_cross",
                  "exit_down_virtual_blue_below", "stop_window_low"}
RECORD_TIMEFRAMES = ["2H", "1H"]


@dataclass
class DryRunSwitches:
    scan: bool = True
    notify: bool = True
    execute: bool = True


def _f2_config() -> BacktestConfig:
    cfg = BacktestConfig()
    cfg.f1_enabled = False   # F1 负增量，砍
    cfg.f2_enabled = False   # 存活1根版无 F2 否决
    cfg.f3_enabled = False   # F3 负增量，砍
    return cfg


def scan_signals(store, bars_by_key: dict, target_date: str,
                 cfg: BacktestConfig | None = None) -> dict:
    """扫描 target_date（美股交易日）确认的 M_ma60 信号/预警/否决，落 signal_log。

    bars_by_key: {(code, timeframe): df}，df 含 time/open/high/low/close。
    2H 信号 status=pending 待执行；1H status=recorded 只记录；
    预警 status=recorded 只记录不成交；否决 status=vetoed。
    """
    cfg = cfg or _f2_config()
    stats = {"signals": 0, "vetoed": 0, "recorded": 0, "warnings": 0, "duplicates": 0}
    for (code, tf), raw in sorted(bars_by_key.items()):
        df = normalize_bars(raw)
        df = df[df["time"].dt.date <= date.fromisoformat(target_date)].reset_index(drop=True)
        if len(df) < 120:
            continue
        signals, warnings, shadow = run_m_ma60(code, tf, df)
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
        for w in warnings:
            if str(w["confirm_time"])[:10] != target_date:
                continue
            sid = store.insert_signal({
                "signal_date": target_date, "code": code, "timeframe": tf,
                "direction": "sell", "reason": w["reason"],
                "veto_reason": None, "reference_price": w["reference_price"],
                "stop_price": None, "status": "recorded",
                "event_key": w["event_key"], "confirm_time": w["confirm_time"],
            })
            if sid is None:
                stats["duplicates"] += 1
            else:
                stats["warnings"] += 1
        for rec in shadow:
            if str(rec["confirm_time"])[:10] != target_date:
                continue
            sid = store.insert_signal({
                "signal_date": target_date, "code": code, "timeframe": tf,
                "direction": "buy", "reason": "f2_veto",
                "veto_reason": rec["filter_reason"],
                "reference_price": rec["anchor_price"], "stop_price": None,
                "status": "vetoed",
                "event_key": rec["event_key"],
                "confirm_time": rec["confirm_time"],
            })
            if sid is None:
                stats["duplicates"] += 1
            else:
                stats["vetoed"] += 1
    return stats


def expire_legacy_pending(store) -> int:
    """规则切换：旧规则生成的 pending 信号作废（标记 expired，不成交）。

    现有持仓不受影响，离场由 check_stop_loss 按新规则状态机重新判定
    （策略段仍持仓则继续持有，已离场则落 pending 卖出）。
    返回作废条数，>0 时日报注明且不走 duplicate_target 跳过。
    """
    n = 0
    for sig in store.pending_signals():
        if sig.get("reason") not in M_MA60_REASONS:
            store.update_signal_status(sig["id"], "expired")
            n += 1
    return n


def execute_pending(store, bars_by_key: dict, cfg: BacktestConfig | None = None) -> dict:
    """执行已到次一交易日开盘的 pending 信号（2H），虚拟成交记账。

    执行价 = 信号日之后第一根 2H bar 开盘价 ± 滑点；手续费 0.05%。
    一代码一仓位：已有持仓的 buy、空仓的 sell 直接过期。
    离场信号由 scan_signals / check_stop_loss 落 pending，本函数在
    下一交易日 bar 出现时按开盘价执行。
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
            if sig.get("reason") == "bottom_fractal_virtualbi_nowindow_survive1_yang_blue" and stop:
                stop_price = float(stop)  # 中1锚点止损原样（回测无止损上限）
            else:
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
    """实际持仓离场检查（存活1根版）：用策略状态机全历史重放重新判定。

    策略段仍持仓（最后一信号为 buy）→ 继续持有，不生成卖出；
    策略已离场（最后一信号为 sell 且不早于持仓入场日）而实际持仓
    还在（如切换规则前的旧持仓、或离场日扫描漏落）→ 落一条 pending
    卖出次日开盘执行。event_key 与 scan_signals 同格式，唯一键去重，
    不重复记账。无信号时保持持仓不动。
    """
    created = 0
    pending_sell = {(s["code"], s["timeframe"]) for s in store.pending_signals()
                    if s["direction"] == "sell"}
    for pos in store.all_positions():
        if (pos["code"], pos["timeframe"]) in pending_sell:
            continue
        raw = bars_by_key.get((pos["code"], pos["timeframe"]))
        if raw is None:
            continue
        df = normalize_bars(raw)
        if len(df) < 120:
            continue
        signals, _warnings, _vetoed = run_m_ma60(
            pos["code"], pos["timeframe"], df)
        if not signals or signals[-1].action != "sell":
            continue
        last_sell = signals[-1]
        if str(last_sell.confirm_time)[:10] < str(pos.get("entry_date") or "")[:10]:
            continue
        sid = store.insert_signal({
            "signal_date": str(last_sell.confirm_time)[:10],
            "code": pos["code"], "timeframe": pos["timeframe"],
            "direction": "sell", "reason": last_sell.reason,
            "veto_reason": None, "reference_price": last_sell.anchor_price,
            "stop_price": float(pos["stop_price"]) if pos.get("stop_price") else None,
            "status": "pending", "event_key": last_sell.event_key,
            "confirm_time": last_sell.confirm_time,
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
    lines = [f"dry-run 日报 {target_date}（M_ma60 虚笔存在+存活1根+阳K蓝梯子金叉，2H 执行 / 1H 记录）",
             f"新信号 {scan_stats.get('signals', 0)}，1H 记录 {scan_stats.get('recorded', 0)}，"
             f"预警 {scan_stats.get('warnings', 0)}，"
             f"执行成交 {exec_stats.get('executed', 0)}，"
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
        lines.append(f"否决 {len(vetoed)} 个。")
    if scan_stats.get("legacy_expired"):
        lines.append(f"规则切换 M_ma60 去窗口上限+虚笔存在+存活1根+阳K蓝梯子金叉（底分型+2起无上限、向上虚笔存在期间的触发根记信号且该根阳K/收盘>=蓝下沿/蓝整体在黄上方、+1根不消失确认成交、止损窗口+2..+4、严定义死叉/向下虚笔离场、九转只留7+顶分型预警）：旧规则 pending 作废 {scan_stats['legacy_expired']} 条，"
                     "现有持仓按新规则重新判定。")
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
    scan_stats = {"signals": 0, "vetoed": 0, "recorded": 0, "warnings": 0,
                  "legacy_expired": 0, "duplicates": 0}
    exec_stats = {"executed": 0, "expired": 0, "waiting": 0, "stop_loss": 0}
    if switches.scan:
        scan_stats["legacy_expired"] = expire_legacy_pending(store)
        scan_stats.update(scan_signals(store, bars, target_date))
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
                + scan_stats.get("warnings", 0) + scan_stats.get("vetoed", 0)
                + scan_stats.get("legacy_expired", 0))
        if (_new == 0 and scan_stats.get("duplicates", 0) > 0
                and exec_stats.get("executed", 0) == 0
                and exec_stats.get("stop_loss", 0) == 0):
            notify_result = {"skipped": "duplicate_target", "date": target_date}
        else:
            notify_result = (notify_fn or send_report)(report, target_date)
    return {"date": target_date, "scan": scan_stats, "execute": exec_stats,
            "report": report, "notify": notify_result}


def main():
    p = argparse.ArgumentParser(description="dry-run（M_ma60，2H 执行/1H 记录）")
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
