"""数据库层：把一份快照按规则（rules.plan_snapshot）落库，并生成待发送的消息。

连接池兼容性（Supabase pooler 事务模式）：
  - 连接参数 prepare_threshold=None：不使用服务端预处理语句；
  - 每份快照一个短事务，用完立即归还连接；
  - 批量写入用 jsonb_to_recordset，一条语句写多行，减少往返次数（数据库在远程，每次往返约 0.2 秒）；
  - 去重靠唯一约束 + ON CONFLICT DO NOTHING + 条件更新，两台服务器同时处理也不会重复通知。
只读写 ra_ 开头的 4 张表。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import rules
from .config import Settings
from .rules import EventRow, NotifyIntent, Plan, RuleConfig, SymbolStateRow
from .snapshot import last_bar_at as snapshot_last_bar_at

log = logging.getLogger("realtime_analyze.store")

STATE_SQL = """
SELECT now() AS db_now, s.source, s.last_received_at, s.last_bar_at
FROM (SELECT 1) AS x
LEFT JOIN ra_symbol_state s ON s.symbol = %s AND s.level = %s
"""

EXISTING_SQL = """
SELECT e.id, e.kind, e.event_key, e.state, e.owner_source, e.is_baseline, e.seen_count, e.payload,
       EXISTS (SELECT 1 FROM ra_notification n
               WHERE n.event_id = e.id AND n.ntype = 'warning'
                 AND n.status IN ('pending', 'sent', 'dry_run')) AS warned
FROM ra_event e
WHERE e.symbol = %s AND e.level = %s
  AND ( (e.kind IN ('bi', 'bi_warn') AND e.event_key = ANY(%s::text[]))
     OR (e.kind = 'bsp' AND (e.event_key = ANY(%s::text[]) OR e.state IN ('candidate', 'warning'))) )
"""

INSERT_SNAPSHOT_SQL = """
INSERT INTO ra_snapshot (source, symbol, level, version, last_bar_et, last_bar_at, payload)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""

INSERT_EVENTS_SQL = """
INSERT INTO ra_event (symbol, level, kind, event_key, state, owner_source, is_baseline,
                      seen_count, formed_et, formed_at, confirmed_at, payload)
SELECT %s, %s, x.kind, x.event_key, x.state, %s, x.is_baseline, x.seen_count,
       x.formed_et, x.formed_at,
       CASE WHEN x.state = 'confirmed' THEN now() END,
       x.payload
FROM jsonb_to_recordset(%s::jsonb) AS x(kind text, event_key text, state text, is_baseline boolean,
                                        seen_count int, formed_et text, formed_at timestamptz, payload jsonb)
ON CONFLICT (symbol, level, kind, event_key) DO NOTHING
RETURNING id, kind, event_key
"""

UPDATE_EVENTS_SQL = """
UPDATE ra_event e SET
    state        = u.state,
    owner_source = COALESCE(u.owner_source, e.owner_source),
    seen_count   = COALESCE(u.seen_count, e.seen_count),
    payload      = COALESCE(u.payload, e.payload),
    confirmed_at = CASE WHEN u.state = 'confirmed' THEN now() ELSE e.confirmed_at END,
    cancelled_at = CASE WHEN u.state = 'cancelled' THEN now() ELSE e.cancelled_at END,
    expired_at   = CASE WHEN u.state = 'expired'   THEN now() ELSE e.expired_at   END,
    last_seen_at = now(),
    updated_at   = now()
FROM jsonb_to_recordset(%s::jsonb) AS u(id bigint, expect_state text, state text, owner_source text,
                                        seen_count int, payload jsonb)
WHERE e.id = u.id AND e.state = u.expect_state
RETURNING e.id
"""

INSERT_NOTIFICATIONS_SQL = """
INSERT INTO ra_notification (event_id, ntype, status, skip_reason, text)
SELECT x.event_id, x.ntype, x.status, x.skip_reason, x.text
FROM jsonb_to_recordset(%s::jsonb) AS x(event_id bigint, ntype text, status text, skip_reason text, text text)
ON CONFLICT (event_id, ntype) DO NOTHING
RETURNING event_id, ntype, status
"""

UPSERT_STATE_SQL = """
INSERT INTO ra_symbol_state (source, symbol, level, last_received_at, last_bar_at, baselined, updated_at)
VALUES (%s, %s, %s, %s, %s, true, now())
ON CONFLICT (source, symbol, level) DO UPDATE SET
    last_received_at = EXCLUDED.last_received_at,
    last_bar_at      = GREATEST(ra_symbol_state.last_bar_at, EXCLUDED.last_bar_at),
    baselined        = true,
    updated_at       = now()
"""


def rule_config(settings: Settings) -> RuleConfig:
    return RuleConfig(
        source=settings.server_id,
        warn_confirm_pushes=settings.warn_confirm_pushes,
        stale_minutes=settings.stale_minutes,
        resync_gap_minutes=settings.resync_gap_minutes,
        prefix=settings.message_prefix,
        extra_tz=settings.display_extra_tz,
        bi_warn_enabled=settings.bi_warn_enabled,
    )


def create_pool(settings: Settings) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.pool_min,
        max_size=settings.pool_max,
        kwargs={"prepare_threshold": None, "connect_timeout": 10},
        check=AsyncConnectionPool.check_connection,  # 取出连接时检查，防止连接池把空闲连接断掉
        open=False,
        name="realtime_analyze",
    )


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _notification_row(event_id: int, intent: NotifyIntent, telegram_enabled: bool) -> dict[str, Any]:
    if intent.skip_reason:
        status = "skipped"
    else:
        status = "pending" if telegram_enabled else "dry_run"
    return {
        "event_id": event_id,
        "ntype": intent.ntype,
        "status": status,
        "skip_reason": intent.skip_reason,
        "text": intent.text,
    }


async def process_snapshot(pool: AsyncConnectionPool, settings: Settings, snap: dict[str, Any]) -> dict[str, Any]:
    """处理一份裁剪后的快照；整个过程在一个事务里，失败整体回滚。返回给调用方的摘要。"""
    cfg = rule_config(settings)
    symbol, level = snap["symbol"], snap["level"]
    bar_at = snapshot_last_bar_at(snap)
    bi_keys, bsp_keys = rules.keys_in_snapshot(snap)

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                # 1. 各来源的处理进度 + 数据库当前时间（两台服务器统一用数据库时间比较）
                await cur.execute(STATE_SQL, (symbol, level))
                state_rows = await cur.fetchall()
                db_now: datetime = state_rows[0]["db_now"]
                own_state: SymbolStateRow | None = None
                peers: dict[str, datetime] = {}
                for row in state_rows:
                    if row["source"] is None:
                        continue
                    if row["source"] == cfg.source:
                        own_state = SymbolStateRow(row["last_received_at"], row["last_bar_at"])
                    else:
                        peers[row["source"]] = row["last_received_at"]

                # 2. 已有事件
                await cur.execute(EXISTING_SQL, (symbol, level, bi_keys, bsp_keys))
                existing = {
                    (r["kind"], r["event_key"]): EventRow(
                        id=r["id"], kind=r["kind"], key=r["event_key"], state=r["state"],
                        owner=r["owner_source"], is_baseline=r["is_baseline"], seen_count=r["seen_count"],
                        payload=r["payload"] or {}, warned=r["warned"],
                    )
                    for r in await cur.fetchall()
                }

                # 3. 规则 -> Plan
                plan = rules.plan_snapshot(
                    snap, cfg=cfg, own_state=own_state, peers=peers, existing=existing, now=db_now
                )

                # 4. 保存快照（用于回放）
                await cur.execute(
                    INSERT_SNAPSHOT_SQL,
                    (cfg.source, symbol, level, snap.get("version"), snap.get("last_bar_et"),
                     bar_at, Jsonb(snap)),
                )

                # 5. 落库
                summary = await _apply_plan(cur, settings, cfg, plan, symbol, level)

                # 6. 更新处理进度
                await cur.execute(UPSERT_STATE_SQL, (cfg.source, symbol, level, db_now, bar_at))

    summary.update(mode=plan.mode, symbol=symbol, level=level, last_bar=snap.get("last_bar_et"))
    return summary


async def _apply_plan(cur, settings: Settings, cfg: RuleConfig, plan: Plan, symbol: str, level: str) -> dict[str, Any]:
    new_rows = [
        {
            "kind": ev.kind, "event_key": ev.key, "state": ev.state, "is_baseline": ev.is_baseline,
            "seen_count": ev.seen_count, "formed_et": ev.formed_et, "formed_at": _iso(ev.formed_at),
            "payload": ev.payload,
        }
        for ev in plan.new_events
    ]
    inserted: dict[tuple[str, str], int] = {}
    if new_rows:
        await cur.execute(INSERT_EVENTS_SQL, (symbol, level, cfg.source, Jsonb(new_rows)))
        inserted = {(r["kind"], r["event_key"]): r["id"] for r in await cur.fetchall()}

    notes: list[dict[str, Any]] = []
    for ev in plan.new_events:
        event_id = inserted.get((ev.kind, ev.key))
        if event_id is not None and ev.notify is not None:  # 没插进去 = 另一台抢先了，不重复通知
            notes.append(_notification_row(event_id, ev.notify, settings.notify_enabled))

    updated: set[int] = set()
    updates = [u for u in plan.updates if u.id is not None]
    if updates:
        await cur.execute(
            UPDATE_EVENTS_SQL,
            (Jsonb([
                {"id": u.id, "expect_state": u.expect_state, "state": u.state, "owner_source": u.owner,
                 "seen_count": u.seen_count, "payload": u.payload}
                for u in updates
            ]),),
        )
        updated = {r["id"] for r in await cur.fetchall()}  # 条件更新成功的才算
    for u in updates:
        if u.id in updated and u.notify is not None:
            notes.append(_notification_row(u.id, u.notify, settings.notify_enabled))

    created = []
    if notes:
        await cur.execute(INSERT_NOTIFICATIONS_SQL, (Jsonb(notes),))
        created = await cur.fetchall()
        by_key = {(n["event_id"], n["ntype"]): n for n in notes}
        for row in created:
            note = by_key[(row["event_id"], row["ntype"])]
            tag = {"dry_run": "[干跑，不发送]", "pending": "[待发送]", "skipped": f"[跳过:{note['skip_reason']}]"}[row["status"]]
            log.info("通知 %s %s\n%s", tag, row["ntype"], note["text"])

    return {
        "new_events": len(inserted),
        "baseline_events": sum(1 for ev in plan.new_events if ev.is_baseline and (ev.kind, ev.key) in inserted),
        "updated_events": len(updated),
        "notifications": [{"ntype": r["ntype"], "status": r["status"]} for r in created],
    }


async def cleanup_old_snapshots(pool: AsyncConnectionPool, days: int) -> int:
    """只删 ra_snapshot 里超过保留期的行。"""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM ra_snapshot WHERE received_at < now() - make_interval(days => %s)", (days,)
        )
        return cur.rowcount or 0
