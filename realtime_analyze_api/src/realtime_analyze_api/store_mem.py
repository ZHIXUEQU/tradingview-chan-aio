"""内存版“数据库”：回放（replay）和单元测试用，规则代码和线上完全一样。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import rules
from .rules import EventRow, NotifyIntent, Plan, RuleConfig, SymbolStateRow
from .snapshot import last_bar_at as snapshot_last_bar_at


@dataclass
class Notification:
    at: datetime
    ntype: str
    text: str
    status: str  # would_send / skipped
    skip_reason: str | None
    event_key: str
    kind: str


@dataclass
class MemStore:
    events: dict[tuple[str, str, str, str], EventRow] = field(default_factory=dict)  # (symbol, level, kind, key)
    states: dict[tuple[str, str, str], SymbolStateRow] = field(default_factory=dict)  # (source, symbol, level)
    notifications: list[Notification] = field(default_factory=list)
    _next_id: int = 1

    def run(self, snap: dict[str, Any], cfg: RuleConfig, now: datetime) -> Plan:
        symbol, level = snap["symbol"], snap["level"]
        own = self.states.get((cfg.source, symbol, level))
        peers = {
            src: st.last_received_at
            for (src, sym, lvl), st in self.states.items()
            if sym == symbol and lvl == level and src != cfg.source
        }
        bi_keys, bsp_keys = rules.keys_in_snapshot(snap)
        existing = {
            (kind, key): ev
            for (sym, lvl, kind, key), ev in self.events.items()
            if sym == symbol and lvl == level
            and (
                (kind in ("bi", "bi_warn") and key in bi_keys)
                or (kind == "bsp" and (key in bsp_keys or ev.state in rules.PENDING_STATES))
            )
        }
        plan = rules.plan_snapshot(snap, cfg=cfg, own_state=own, peers=peers, existing=existing, now=now)

        for new in plan.new_events:
            row = EventRow(self._next_id, new.kind, new.key, new.state, cfg.source,
                           new.is_baseline, new.seen_count, new.payload)
            self._next_id += 1
            self.events[(symbol, level, new.kind, new.key)] = row
            self._notify(row, new.notify, now)
        for upd in plan.updates:
            row = self.events[(symbol, level, upd.kind, upd.key)]
            if row.state != upd.expect_state:
                continue  # 条件更新失败（被别的来源先改了）
            row.state = upd.state
            if upd.owner is not None:
                row.owner = upd.owner
            if upd.seen_count is not None:
                row.seen_count = upd.seen_count
            if upd.payload is not None:
                row.payload = upd.payload
            self._notify(row, upd.notify, now)

        bar_at = snapshot_last_bar_at(snap)
        previous = own.last_bar_at if own else None
        self.states[(cfg.source, symbol, level)] = SymbolStateRow(
            now, max(bar_at, previous) if previous else bar_at
        )
        return plan

    def _notify(self, row: EventRow, intent: NotifyIntent | None, now: datetime) -> None:
        if intent is None:
            return
        status = "skipped" if intent.skip_reason else "would_send"
        if status == "would_send" and intent.ntype == "warning":
            row.warned = True
        self.notifications.append(
            Notification(now, intent.ntype, intent.text, status, intent.skip_reason, row.key, row.kind)
        )

    def sent(self) -> list[Notification]:
        return [n for n in self.notifications if n.status == "would_send"]
