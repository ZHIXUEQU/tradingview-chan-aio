# -*- coding: utf-8 -*-
"""dry-run 存储层：Postgres（DATABASE_URL 环境变量，与 db.py 同名）/ 内存模拟。

幂等靠唯一键：signal_log(signal_date,code,timeframe,direction,event_key)、
dryrun_trades.idempotency_key、dryrun_pnl_daily 主键。重复补跑不重复记账。
不记录任何凭据；连接串只从环境变量读。
"""
from __future__ import annotations

import os
from typing import Any, Optional


class MemoryStore:
    """自检/无数据库时用，语义与 PgStore 一致。"""

    def __init__(self):
        self.signals: list[dict] = []
        self.trades: list[dict] = []
        self.positions: dict[tuple, dict] = {}
        self.pnl: dict[tuple, dict] = {}
        self._sid = 0
        self._tid = 0

    def insert_signal(self, row: dict) -> Optional[int]:
        key = (row["signal_date"], row["code"], row["timeframe"],
               row["direction"], row["event_key"])
        for s in self.signals:
            if (s["signal_date"], s["code"], s["timeframe"],
                    s["direction"], s["event_key"]) == key:
                return None
        self._sid += 1
        self.signals.append({**row, "id": self._sid})
        return self._sid

    def update_signal_status(self, signal_id: int, status: str):
        for s in self.signals:
            if s["id"] == signal_id:
                s["status"] = status

    def pending_signals(self) -> list[dict]:
        return [s for s in self.signals if s["status"] == "pending"]

    def insert_trade(self, row: dict) -> Optional[int]:
        if any(t["idempotency_key"] == row["idempotency_key"] for t in self.trades):
            return None
        self._tid += 1
        self.trades.append({**row, "id": self._tid})
        return self._tid

    def upsert_position(self, row: dict):
        self.positions[(row["code"], row["timeframe"])] = dict(row)

    def delete_position(self, code: str, timeframe: str):
        self.positions.pop((code, timeframe), None)

    def get_position(self, code: str, timeframe: str) -> Optional[dict]:
        return self.positions.get((code, timeframe))

    def all_positions(self) -> list[dict]:
        return list(self.positions.values())

    def upsert_pnl(self, row: dict):
        self.pnl[(row["pnl_date"], row["code"], row["timeframe"])] = dict(row)

    def cumulative_realized(self, code: str, timeframe: str) -> float:
        return sum(float(t.get("realized_pnl") or 0) for t in self.trades
                   if t["code"] == code and t["timeframe"] == timeframe)

    def trades_on(self, date_str: str) -> list[dict]:
        return [t for t in self.trades if str(t["trade_time"])[:10] == date_str]

    def signals_on(self, date_str: str) -> list[dict]:
        return [s for s in self.signals if str(s["signal_date"]) == date_str]


class PgStore:
    """Postgres 实现；sqlalchemy 与 db.py 同栈，DATABASE_URL 同名环境变量。"""

    def __init__(self, database_url: str | None = None):
        from sqlalchemy import create_engine
        url = database_url or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("环境变量 DATABASE_URL 未定义")
        self.engine = create_engine(url, pool_pre_ping=True, future=True,
                                    connect_args={"connect_timeout": 5,
                                                  "prepare_threshold": None})

    def _exec(self, sql: str, params: dict):
        from sqlalchemy import text
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), params)
            return [dict(r._mapping) for r in result] if result.returns_rows else []

    def _query(self, sql: str, params: dict) -> list[dict]:
        from sqlalchemy import text
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(text(sql), params)]

    def insert_signal(self, row: dict) -> Optional[int]:
        rows = self._exec(
            """INSERT INTO public.signal_log
               (signal_date,code,timeframe,direction,reason,veto_reason,
                reference_price,stop_price,status,event_key,confirm_time)
               VALUES (:signal_date,:code,:timeframe,:direction,:reason,:veto_reason,
                :reference_price,:stop_price,:status,:event_key,:confirm_time)
               ON CONFLICT (signal_date,code,timeframe,direction,event_key)
               DO NOTHING RETURNING id""", row)
        return rows[0]["id"] if rows else None

    def update_signal_status(self, signal_id: int, status: str):
        self._exec("UPDATE public.signal_log SET status=:s WHERE id=:i",
                   {"s": status, "i": signal_id})

    def pending_signals(self) -> list[dict]:
        return self._query(
            "SELECT * FROM public.signal_log WHERE status='pending' ORDER BY id", {})

    def insert_trade(self, row: dict) -> Optional[int]:
        rows = self._exec(
            """INSERT INTO public.dryrun_trades
               (signal_id,code,timeframe,direction,quantity,price,trade_time,
                fee,realized_pnl,exit_reason,idempotency_key)
               VALUES (:signal_id,:code,:timeframe,:direction,:quantity,:price,
                :trade_time,:fee,:realized_pnl,:exit_reason,:idempotency_key)
               ON CONFLICT (idempotency_key) DO NOTHING RETURNING id""", row)
        return rows[0]["id"] if rows else None

    def upsert_position(self, row: dict):
        self._exec(
            """INSERT INTO public.dryrun_positions
               (code,timeframe,quantity,cost_price,entry_signal_id,stop_price,entry_date)
               VALUES (:code,:timeframe,:quantity,:cost_price,:entry_signal_id,
                :stop_price,:entry_date)
               ON CONFLICT (code,timeframe) DO UPDATE SET
                quantity=EXCLUDED.quantity, cost_price=EXCLUDED.cost_price,
                entry_signal_id=EXCLUDED.entry_signal_id,
                stop_price=EXCLUDED.stop_price, entry_date=EXCLUDED.entry_date,
                updated_at=now()""", row)

    def delete_position(self, code: str, timeframe: str):
        self._exec("DELETE FROM public.dryrun_positions WHERE code=:c AND timeframe=:t",
                   {"c": code, "t": timeframe})

    def get_position(self, code: str, timeframe: str) -> Optional[dict]:
        rows = self._query(
            "SELECT * FROM public.dryrun_positions WHERE code=:c AND timeframe=:t",
            {"c": code, "t": timeframe})
        return rows[0] if rows else None

    def all_positions(self) -> list[dict]:
        return self._query("SELECT * FROM public.dryrun_positions ORDER BY code", {})

    def upsert_pnl(self, row: dict):
        self._exec(
            """INSERT INTO public.dryrun_pnl_daily
               (pnl_date,code,timeframe,close_price,floating_pnl,cumulative_realized_pnl)
               VALUES (:pnl_date,:code,:timeframe,:close_price,:floating_pnl,
                :cumulative_realized_pnl)
               ON CONFLICT (pnl_date,code,timeframe) DO UPDATE SET
                close_price=EXCLUDED.close_price,
                floating_pnl=EXCLUDED.floating_pnl,
                cumulative_realized_pnl=EXCLUDED.cumulative_realized_pnl""", row)

    def cumulative_realized(self, code: str, timeframe: str) -> float:
        rows = self._query(
            """SELECT COALESCE(SUM(realized_pnl),0) AS s FROM public.dryrun_trades
               WHERE code=:c AND timeframe=:t""", {"c": code, "t": timeframe})
        return float(rows[0]["s"]) if rows else 0.0

    def trades_on(self, date_str: str) -> list[dict]:
        return self._query(
            "SELECT * FROM public.dryrun_trades WHERE trade_time::date=:d ORDER BY id",
            {"d": date_str})

    def signals_on(self, date_str: str) -> list[dict]:
        return self._query(
            "SELECT * FROM public.signal_log WHERE signal_date=:d ORDER BY id",
            {"d": date_str})
