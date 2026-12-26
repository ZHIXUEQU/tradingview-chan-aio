from datetime import datetime, timedelta, timezone

import pytest

from realtime_analyze_api import messages
from realtime_analyze_api.rules import RuleConfig
from realtime_analyze_api.samples import BiSpec, BspSpec, make_raw
from realtime_analyze_api.snapshot import SnapshotError, norm_dir, trim_snapshot
from realtime_analyze_api.store_mem import MemStore

A, B = "srvA", "srvB"
T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)

D0 = BiSpec("Down", "09:30", "09:45", 105.0, 100.0, True)
U1 = BiSpec("Up", "09:45", "09:57", 100.0, 104.0, True)
D2_UNSURE = BiSpec("Down", "09:57", "10:00", 104.0, 102.0, False)
D2_SURE = BiSpec("Down", "09:57", "10:03", 104.0, 101.0, True)
U3_UNSURE = BiSpec("Up", "10:03", "10:06", 101.0, 102.0, False)
BUY_T2_UNSURE = BspSpec(2, "10:03", 101.0, ("T2",), True, False)
BUY_T2_SURE = BspSpec(2, "10:03", 101.0, ("T2",), True, True)


def cfg(source=A, **kw):
    return RuleConfig(source=source, **kw)


def snap(last, bis, bsps=(), **kw):
    return trim_snapshot(make_raw(last=last, bis=tuple(bis), bsps=tuple(bsps), **kw))


class Clock:
    """每份快照间隔 3 分钟。"""

    def __init__(self, start=T0):
        self.now = start

    def tick(self, minutes=3):
        self.now += timedelta(minutes=minutes)
        return self.now


def run(store, s, c=None, clock=None):
    clock = clock or RUN_CLOCK
    return store.run(s, c or cfg(), clock.tick())


RUN_CLOCK = Clock()


@pytest.fixture(autouse=True)
def fresh_clock():
    global RUN_CLOCK
    RUN_CLOCK = Clock()


def texts(store):
    return [n.text for n in store.sent()]


# ---------------------------------------------------------------- 快照裁剪
def test_norm_dir_accepts_rust_values():
    assert norm_dir("Up") == "up" and norm_dir("DOWN") == "down" and norm_dir(None) is None


def test_trim_inlines_bi_into_bsp_and_skips_orphans():
    raw = make_raw(bis=(D0, U1, D2_SURE), bsps=(BUY_T2_SURE, BspSpec(99, "10:00", 1.0, ("T1",), True, True)))
    t = trim_snapshot(raw, tail_bi=2)  # 只保留最近 2 笔，但买卖点仍能拿到所属笔(idx 2)
    assert len(t["bi"]) == 2 and len(t["bsp"]) == 1  # 找不到所属笔(99)的被丢弃
    assert t["bsp"][0]["bi_begin_time"] == "2026/12/10 09:57" and t["bsp"][0]["bi_dir"] == "down"


def test_trim_rejects_bad_snapshots():
    with pytest.raises(SnapshotError):
        trim_snapshot({"symbol": "QQQ"})
    bad = make_raw()
    bad["raw_kline_list"][-1]["time"] = "garbage"
    with pytest.raises(SnapshotError):
        trim_snapshot(bad)


def test_trim_tolerates_nulls():
    raw = make_raw(bis=(D0,), bsps=(BspSpec(0, "09:45", 1.0, ("T1",), True, None),))
    raw["bi_list"][0]["begin_price"] = None
    raw["bsp_list"][0]["price"] = None
    t = trim_snapshot(raw)
    assert t["bsp"][0]["is_sure"] is None and t["bsp"][0]["price"] is None


# ---------------------------------------------------------------- 笔
def test_cold_start_is_baseline_and_silent():
    store = MemStore()
    plan = run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    assert plan.mode == "baseline"
    assert len(plan.new_events) == 3 and all(e.is_baseline for e in plan.new_events)  # 2 笔确认 + 1 虚笔预警（基线静默）
    assert store.notifications == []


def test_new_confirmed_bi_merges_next_bi_start():
    store = MemStore()
    run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    plan = run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))
    assert plan.mode == "normal" and len(plan.new_events) == 2  # 笔确认 + 新虚笔预警
    text, warn_text = texts(store)
    assert "向下笔确认" in text and "向上笔开始（未确认）" in text
    assert "虚笔预警（未确认）" in warn_text
    assert "【缠论实时】QQQ 3m" in text and "美东" in text and "北京" in text


def test_same_snapshot_twice_is_not_renotified():
    store = MemStore()
    run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))
    assert len(store.sent()) == 2  # 笔确认 + 虚笔预警，各一条不重复


def test_several_new_bi_in_one_snapshot_become_one_message():
    store = MemStore()
    run(store, snap("09:45", (D0,)))
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))  # 一次补出 2 笔
    assert len(store.sent()) == 2  # 2 笔确认合并一条 + 虚笔预警一条
    text = texts(store)[0]
    assert text.count("笔确认") == 2 and text.count("笔开始") == 1


def test_stale_bi_is_recorded_as_skipped_not_sent():
    store = MemStore()
    run(store, snap("09:45", (D0,)))
    # 最新 K 线是 11:30，而新确认的笔 10:03 结束 -> 超过 45 分钟，过时
    plan = run(store, snap("11:30", (D0, U1, D2_SURE, U3_UNSURE)))
    assert store.sent() == []
    assert any(n.status == "skipped" and n.skip_reason == "stale" for n in store.notifications)
    assert len(plan.new_events) == 3  # 2 笔确认 + 1 虚笔预警（均 stale 跳过）


def test_resync_after_long_gap_is_baseline_again():
    store = MemStore()
    run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    clock = RUN_CLOCK
    clock.tick(30)  # 30 分钟没有快照（页面关了）
    plan = run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))
    assert plan.mode == "baseline" and store.notifications == []


def test_older_snapshot_is_ignored():
    store = MemStore()
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)))
    plan = run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    assert plan.mode == "skip_older" and not plan.new_events and not plan.updates


# ---------------------------------------------------------------- 买卖点
def base(store, last="10:03"):
    run(store, snap("10:00", (D0, U1, D2_UNSURE)))
    run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE)))
    store.notifications.clear()


def test_warning_needs_two_consecutive_pushes():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    assert store.sent() == []  # 第 1 次：只是候选
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    [text] = texts(store)
    assert "预警（未确认）二买 (T2)" in text and "距形成" in text


def test_warn_pushes_can_be_one():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)), cfg(warn_confirm_pushes=1))
    assert len(store.sent()) == 1


def test_candidate_that_vanishes_is_dropped_silently():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE)))
    assert store.notifications == []
    assert store.events[("QQQ", "3m", "bsp", "buy|down|2026/12/10 09:57")].state == "dropped"


def test_flicker_never_alerts():
    store = MemStore()
    base(store)
    for i, present in enumerate([True, False, True, False, True]):
        s = snap(f"10:{6 + 3 * i:02d}", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,) if present else ())
        run(store, s)
    assert store.sent() == []  # 从没连续 2 次


def test_warning_then_confirmed_flags_previous_warning():
    store = MemStore()
    base(store)
    for last in ("10:06", "10:09"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    run(store, snap("10:12", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)))
    kinds = [n.ntype for n in store.sent()]
    assert kinds == ["warning", "confirmed"] and "（此前已预警）" in texts(store)[1]


def test_warning_then_vanish_is_cancelled():
    store = MemStore()
    base(store)
    for last in ("10:06", "10:09"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    run(store, snap("10:12", (D0, U1, D2_SURE, U3_UNSURE)))
    assert [n.ntype for n in store.sent()] == ["warning", "cancelled"]
    assert "撤销" in texts(store)[1] and "二买" in texts(store)[1]


def test_type_and_price_change_updates_payload_without_new_event():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    changed = BspSpec(2, "10:06", 100.5, ("T2", "T3B"), True, False)
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE), (changed,)))
    [text] = texts(store)  # 第 2 次出现 -> 预警，且用的是最新类型
    assert "二买+三买 (T2,T3B)" in text
    assert len([e for e in store.events.values() if e.kind == "bsp"]) == 1


def test_bsp_already_sure_when_first_seen_is_confirmed_standalone():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)))
    [n] = store.sent()
    assert n.ntype == "confirmed" and "此前已预警" not in n.text


def test_baseline_unsure_bsp_never_warns_but_confirmation_is_sent():
    store = MemStore()
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))  # 冷启动时就已存在
    for last in ("10:06", "10:09", "10:12"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    assert store.notifications == []  # 基线里的未确认买卖点：永远不预警
    run(store, snap("10:15", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)))
    assert [n.ntype for n in store.sent()] == ["confirmed"]


def test_dropped_candidate_can_be_counted_again():
    store = MemStore()
    base(store)
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))  # 候选
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE)))  # 消失 -> dropped（从没通知过）
    for last in ("10:12", "10:15"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    assert [n.ntype for n in store.sent()] == ["warning"]  # 重新连续出现 2 次才预警


def test_cancelled_event_reappearing_is_silent_until_confirmed():
    store = MemStore()
    base(store)
    for last in ("10:06", "10:09"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    run(store, snap("10:12", (D0, U1, D2_SURE, U3_UNSURE)))  # 撤销
    for last in ("10:15", "10:18", "10:21"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)))
    assert [n.ntype for n in store.sent()] == ["warning", "cancelled"]  # 不再预警-撤销-预警地刷屏
    run(store, snap("10:24", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)))
    assert [n.ntype for n in store.sent()] == ["warning", "cancelled", "confirmed"]


# ---------------------------------------------------------------- 两台服务器
def test_other_active_server_pending_event_is_left_alone():
    store = MemStore()
    for c in (cfg(A), cfg(B)):  # 两台都有状态，且都在推
        run(store, snap("10:00", (D0, U1, D2_UNSURE)), c)
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)), cfg(A))
    run(store, snap("10:06", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)), cfg(A))
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)), cfg(A))  # A 预警
    assert [n.ntype for n in store.sent()] == ["confirmed", "warning", "warning"]  # 笔确认+虚笔预警+买卖点预警
    # B（A 仍活跃）收到一份“买卖点不在了”的快照：B 不能撤销 A 的预警
    run(store, snap("10:09", (D0, U1, D2_SURE, U3_UNSURE)), cfg(B))
    assert [n.ntype for n in store.sent()] == ["confirmed", "warning", "warning"]  # 笔确认+虚笔预警+买卖点预警


def test_pending_event_of_inactive_server_expires_on_the_other():
    store = MemStore()
    run(store, snap("10:00", (D0, U1, D2_UNSURE)), cfg(A))
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)), cfg(A))
    for last in ("10:06", "10:09"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)), cfg(A))
    RUN_CLOCK.tick(30)  # A 停止推送 30 分钟
    run(store, snap("10:30", (D0, U1, D2_SURE, U3_UNSURE)), cfg(B))  # B 冷启动
    key = ("QQQ", "3m", "bsp", "buy|down|2026/12/10 09:57")
    assert store.events[key].state == "expired"
    assert [n.ntype for n in store.sent()] == ["confirmed", "warning", "warning"]  # 笔确认+虚笔预警+买卖点预警  # 过期不发撤销


def test_confirmation_by_other_server_still_notifies_once():
    store = MemStore()
    run(store, snap("10:00", (D0, U1, D2_UNSURE)), cfg(A))
    run(store, snap("10:03", (D0, U1, D2_SURE, U3_UNSURE)), cfg(A))
    for last in ("10:06", "10:09"):
        run(store, snap(last, (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_UNSURE,)), cfg(A))
    run(store, snap("10:09", (D0, U1, D2_UNSURE)), cfg(B))
    run(store, snap("10:12", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)), cfg(B))
    run(store, snap("10:12", (D0, U1, D2_SURE, U3_UNSURE), (BUY_T2_SURE,)), cfg(A))
    assert [n.ntype for n in store.sent()].count("confirmed") == 2  # 1 次笔确认 + 1 次买卖点确认


# ---------------------------------------------------------------- 消息
def test_bsp_label_mapping():
    assert messages.bsp_label(["T1"], True) == "一买 (T1)"
    assert messages.bsp_label(["T3A"], False) == "三卖 (T3A)"
    assert messages.bsp_label(["T3A", "T3B"], True) == "三买 (T3A,T3B)"
    assert messages.bsp_label(["T2", "T3B"], True) == "二买+三买 (T2,T3B)"
    assert messages.bsp_label(["T1P"], False) == "T1P卖 (T1P)"  # 没见过的类型原样显示
