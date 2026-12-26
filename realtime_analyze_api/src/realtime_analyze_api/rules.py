"""规则核心：输入“一份快照 + 已有事件状态”，输出“该写什么、该通知什么”（Plan）。

纯函数，不碰数据库、不发消息：
  - 线上由 store_db 读出已有事件 -> 调用 plan_snapshot -> 把 Plan 写回数据库；
  - 回放 / 单元测试由 store_mem 做同样的事，规则代码完全一样。

事件
  笔（bi）：只对 is_sure=True 的笔生成事件，键 = 方向|起点时间。每确认一笔发一条消息，
            消息里合并“下一笔开始”。已确认的笔后面永远跟着一根未确认的笔，所以不需要防抖。
  虚笔预警（bi_warn）：快照尾部未确认笔首次出现（起点分型开始形成）时推一条预警，
            键同笔（方向|起点时间）；同一虚笔只推一次，端点延伸不重复推；
            虚笔消失不补发撤销，转确认走 bi 的确认消息；新起点的新虚笔可再推。
  买卖点（bsp）：键 = 买卖|所属笔方向|所属笔起点时间（不含价格、不含类型）。
            candidate(连续出现不足) -> warning(预警) -> confirmed(确认) / cancelled(撤销)
            类型或价格变化只更新 payload，不当作新事件。
            已撤销 / 已过期的事件重新出现时保持沉默，直到被确认；候选阶段消失(dropped)的可以重新计数。

降噪
  - 冷启动 / 与上一份快照间隔太久（重新同步）：新出现的元素只记为“已见过”，不通知。
  - 形成时间距最新 K 线超过 STALE_MINUTES：只记库，通知标记为 skipped(stale)。
  - 预警需要连续 WARN_CONFIRM_PUSHES 份快照都还在才发。
  - 起初就是“基线”的未确认买卖点永远不发预警；之后如果确认了，且还新鲜，才发确认。

两台服务器
  - 未决事件（candidate / warning）归“创建它的那台”（owner）管，只有 owner 能判断撤销。
  - 如果 owner 那台已经超过 RESYNC_GAP_MINUTES 没有推快照，它的未决事件在另一台处理快照时直接过期。
  - 确认可以由任何一台判断（事件表的唯一约束 + 条件更新保证只通知一次）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import messages
from .snapshot import last_bar_at as snapshot_last_bar_at
from .timeutil import parse_et

PENDING_STATES = ("candidate", "warning")


@dataclass(frozen=True)
class RuleConfig:
    source: str
    warn_confirm_pushes: int = 2
    stale_minutes: int = 45
    resync_gap_minutes: int = 10
    prefix: str = "【缠论实时】"
    extra_tz: str = "Asia/Shanghai"
    bi_warn_enabled: bool = True  # 虚笔预警开关，默认开


@dataclass
class SymbolStateRow:
    last_received_at: datetime
    last_bar_at: datetime | None = None


@dataclass
class EventRow:
    """数据库里已有的事件（只带规则需要的字段）。"""

    id: int | None
    kind: str
    key: str
    state: str
    owner: str
    is_baseline: bool
    seen_count: int
    payload: dict[str, Any]
    warned: bool = False  # 是否已经有（或将有）预警消息


@dataclass
class NotifyIntent:
    ntype: str  # warning / confirmed / cancelled
    text: str
    skip_reason: str | None = None  # 非空：不发送，只留一条 skipped 记录（如 stale）


@dataclass
class NewEvent:
    kind: str
    key: str
    state: str
    is_baseline: bool
    seen_count: int
    formed_et: str | None
    formed_at: datetime | None
    payload: dict[str, Any]
    notify: NotifyIntent | None = None


@dataclass
class EventUpdate:
    kind: str
    key: str
    id: int | None
    expect_state: str  # 条件更新：数据库里的状态仍是它才更新（防两台同时改）
    state: str
    owner: str | None = None  # None = 不改 owner
    seen_count: int | None = None
    payload: dict[str, Any] | None = None
    notify: NotifyIntent | None = None


@dataclass
class Plan:
    mode: str = "normal"  # normal / baseline / skip_older
    new_events: list[NewEvent] = field(default_factory=list)
    updates: list[EventUpdate] = field(default_factory=list)


def bi_key(bi: dict[str, Any]) -> str | None:
    if not bi.get("dir") or not bi.get("begin_time"):
        return None
    return f"{bi['dir']}|{bi['begin_time']}"


def bsp_key(bsp: dict[str, Any]) -> str | None:
    if not bsp.get("bi_dir") or not bsp.get("bi_begin_time"):
        return None
    side = "buy" if bsp.get("is_buy") else "sell"
    return f"{side}|{bsp['bi_dir']}|{bsp['bi_begin_time']}"


def bsp_is_sure(bsp: dict[str, Any]) -> bool:
    value = bsp.get("is_sure")
    return bool(bsp.get("bi_is_sure")) if value is None else bool(value)


def keys_in_snapshot(snap: dict[str, Any]) -> tuple[list[str], list[str]]:
    """快照里出现的（笔键, 买卖点键），store 用它去库里查已有事件。"""
    bi_keys = [k for b in snap["bi"] if b.get("is_sure") and (k := bi_key(b))]
    if snap["bi"] and not snap["bi"][-1].get("is_sure") and (k := bi_key(snap["bi"][-1])):
        bi_keys.append(k)  # 尾部虚笔的键，store 用它查 bi_warn 已有事件去重
    bsp_keys = [k for b in snap["bsp"] if (k := bsp_key(b))]
    return bi_keys, bsp_keys


def _bi_payload(bi: dict[str, Any], nxt: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "dir": bi["dir"],
        "begin_time": bi["begin_time"],
        "end_time": bi["end_time"],
        "begin_price": bi["begin_price"],
        "end_price": bi["end_price"],
        "next": (
            {
                "dir": nxt.get("dir"),
                "begin_time": nxt.get("begin_time"),
                "begin_price": nxt.get("begin_price"),
                "is_sure": nxt.get("is_sure"),
            }
            if nxt
            else None
        ),
    }


def _bsp_payload(bsp: dict[str, Any]) -> dict[str, Any]:
    return {
        "is_buy": bsp["is_buy"],
        "types": bsp["types"],
        "time": bsp["time"],
        "price": bsp["price"],
        "bi_dir": bsp["bi_dir"],
        "bi_begin_time": bsp["bi_begin_time"],
        "bi_end_time": bsp["bi_end_time"],
    }


def plan_snapshot(
    snap: dict[str, Any],
    *,
    cfg: RuleConfig,
    own_state: SymbolStateRow | None,
    peers: dict[str, datetime],
    existing: dict[tuple[str, str], EventRow],
    now: datetime,
) -> Plan:
    """peers：其他来源 -> 它最近一次推快照的时间；existing：(kind, key) -> 已有事件。"""
    plan = Plan()
    bar_at = snapshot_last_bar_at(snap)

    if own_state is not None and own_state.last_bar_at is not None and bar_at < own_state.last_bar_at:
        plan.mode = "skip_older"  # 比上一份还旧（乱序 / 重复推送），不改变任何事件
        return plan

    gap = timedelta(minutes=cfg.resync_gap_minutes)
    resync = own_state is None or (now - own_state.last_received_at) > gap
    if resync:
        plan.mode = "baseline"
    stale = timedelta(minutes=cfg.stale_minutes)

    def fresh(formed: datetime | None) -> bool:
        return formed is not None and (bar_at - formed) <= stale

    def peer_active(source: str) -> bool:
        seen = peers.get(source)
        return seen is not None and (now - seen) <= gap

    _plan_bi(snap, cfg, existing, plan, resync, fresh)
    if cfg.bi_warn_enabled:
        _plan_bi_warn(snap, cfg, existing, plan, resync, fresh)
    _plan_bsp(snap, cfg, existing, plan, resync, fresh, peer_active)
    return plan


# ----------------------------------------------------------------------
# 笔
# ----------------------------------------------------------------------
def _plan_bi(snap, cfg: RuleConfig, existing, plan: Plan, resync: bool, fresh) -> None:
    bis = snap["bi"]
    notify_items: list[tuple[NewEvent, dict, dict | None]] = []
    stale_items: list[tuple[NewEvent, dict, dict | None]] = []
    for i, bi in enumerate(bis):
        key = bi_key(bi)
        if not bi.get("is_sure") or key is None or ("bi", key) in existing:
            continue
        nxt = bis[i + 1] if i + 1 < len(bis) else None
        formed = parse_et(bi.get("end_time"))
        event = NewEvent(
            kind="bi",
            key=key,
            state="confirmed",
            is_baseline=resync,
            seen_count=1,
            formed_et=bi.get("end_time"),
            formed_at=formed,
            payload=_bi_payload(bi, nxt),
        )
        plan.new_events.append(event)
        if not resync:
            (notify_items if fresh(formed) else stale_items).append((event, bi, nxt))

    if notify_items:
        text = messages.bi_message(cfg.prefix, cfg.extra_tz, snap, [(b, n) for _e, b, n in notify_items])
        notify_items[-1][0].notify = NotifyIntent("confirmed", text)
    if stale_items:  # 过时的只留一条 skipped 记录，便于干跑时调阈值
        text = messages.bi_message(cfg.prefix, cfg.extra_tz, snap, [(b, n) for _e, b, n in stale_items])
        stale_items[-1][0].notify = NotifyIntent("confirmed", text, skip_reason="stale")


def _plan_bi_warn(snap, cfg: RuleConfig, existing, plan: Plan, resync: bool, fresh) -> None:
    """虚笔预警：尾部未确认笔首次出现推一次；已有事件（延伸/重现同起点）不重复推。"""
    if not snap["bi"]:
        return
    bi = snap["bi"][-1]
    key = bi_key(bi)
    if bi.get("is_sure") or key is None or ("bi_warn", key) in existing:
        return
    formed = parse_et(bi.get("begin_time"))
    event = NewEvent(
        kind="bi_warn",
        key=key,
        state="warning",
        is_baseline=resync,
        seen_count=1,
        formed_et=bi.get("begin_time"),
        formed_at=formed,
        payload=_bi_payload(bi, None),
    )
    if not resync:
        text = messages.bi_warn_message(cfg.prefix, cfg.extra_tz, snap, bi)
        event.notify = NotifyIntent("warning", text, None if fresh(formed) else "stale")
    plan.new_events.append(event)


# ----------------------------------------------------------------------
# 买卖点
# ----------------------------------------------------------------------
def _plan_bsp(snap, cfg: RuleConfig, existing, plan: Plan, resync: bool, fresh, peer_active) -> None:
    present: dict[str, dict[str, Any]] = {}
    for bsp in snap["bsp"]:
        key = bsp_key(bsp)
        if key is not None:
            present[key] = bsp

    def text(ntype: str, payload: dict[str, Any], warned: bool = False) -> str:
        return messages.bsp_message(cfg.prefix, cfg.extra_tz, snap, ntype, payload, warned=warned)

    def confirm_intent(payload: dict[str, Any], formed: datetime | None, warned: bool) -> NotifyIntent:
        body = text("confirmed", payload, warned)
        return NotifyIntent("confirmed", body, None if fresh(formed) else "stale")

    needed = cfg.warn_confirm_pushes
    for key, bsp in present.items():
        payload = _bsp_payload(bsp)
        formed = parse_et(bsp.get("time"))
        sure = bsp_is_sure(bsp)
        event = existing.get(("bsp", key))

        if event is None:  # ---- 第一次见到
            if sure:
                new = NewEvent("bsp", key, "confirmed", resync, 1, bsp.get("time"), formed, payload)
                if not resync:
                    new.notify = confirm_intent(payload, formed, warned=False)
            else:
                state, notify = "candidate", None
                if not resync and needed <= 1 and fresh(formed):
                    state, notify = "warning", NotifyIntent("warning", text("warning", payload))
                new = NewEvent("bsp", key, state, resync, 1, bsp.get("time"), formed, payload, notify)
            plan.new_events.append(new)
            continue

        if event.state == "confirmed":
            continue  # 已确认的买卖点不再变化

        if sure:  # ---- 已有事件，现在确认了（任何来源都可以确认）
            plan.updates.append(
                EventUpdate(
                    "bsp", key, event.id, event.state, "confirmed", payload=payload,
                    notify=confirm_intent(payload, formed, warned=event.warned),
                )
            )
            continue

        if event.state in PENDING_STATES:  # ---- 仍然未确认
            if event.owner == cfg.source:
                seen = 1 if resync else event.seen_count + 1
                state, notify = event.state, None
                if (
                    state == "candidate" and not resync and not event.is_baseline
                    and seen >= needed and fresh(formed)
                ):
                    state, notify = "warning", NotifyIntent("warning", text("warning", payload))
                plan.updates.append(
                    EventUpdate("bsp", key, event.id, event.state, state, seen_count=seen, payload=payload, notify=notify)
                )
            elif not peer_active(event.owner):
                # 原来跟踪它的那台服务器已经不推快照了：直接过期
                plan.updates.append(EventUpdate("bsp", key, event.id, event.state, "expired"))
            # else：另一台还在跟踪，这里不插手
        elif event.state == "dropped":
            # 候选阶段消失过（从没通知过）：重新出现就重新开始计数
            plan.updates.append(
                EventUpdate("bsp", key, event.id, event.state, "candidate",
                            owner=cfg.source, seen_count=1, payload=payload)
            )
        # cancelled / expired：已经通知过撤销（或已过期）的事件重新出现时保持沉默，
        # 避免“预警-撤销-预警”来回刷屏；直到它被确认才通知。

    # ---- 未确认的事件这次没有出现 = 消失了
    for (kind, key), event in existing.items():
        if kind != "bsp" or event.state not in PENDING_STATES or key in present:
            continue
        if event.owner == cfg.source:
            if event.state == "candidate":
                plan.updates.append(EventUpdate("bsp", key, event.id, "candidate", "dropped"))
            else:
                plan.updates.append(
                    EventUpdate("bsp", key, event.id, "warning", "cancelled",
                                notify=NotifyIntent("cancelled", text("cancelled", event.payload)))
                )
        elif not peer_active(event.owner):
            plan.updates.append(EventUpdate("bsp", key, event.id, event.state, "expired"))
