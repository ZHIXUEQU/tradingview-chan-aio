"""数据库集成测试：需要一个已执行过 realtime_analyze_schema.sql 的 PostgreSQL。

    TEST_DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/postgres uv run pytest tests/test_integration.py

没有设置 TEST_DATABASE_URL 时整个文件自动跳过。测试用随机股票代码，结束时只清理自己产生的行。
"""

import asyncio
import json
import os
import uuid

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from realtime_analyze_api import notifier
from realtime_analyze_api.app import create_app
from realtime_analyze_api.config import load_settings
from realtime_analyze_api.samples import BiSpec, BspSpec, make_raw, story
from realtime_analyze_api.snapshot import trim_snapshot
from realtime_analyze_api.store_db import cleanup_old_snapshots, create_pool, process_snapshot

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="未设置 TEST_DATABASE_URL")


def settings_for(server_id="srvA", telegram=False, **extra):
    env = {
        "DATABASE_URL": URL, "ANALYZE_SHARED_SECRET": "s3cret", "SERVER_ID": server_id,
        "TELEGRAM_ENABLED": "true" if telegram else "false",
        "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN", "TELEGRAM_CHAT_ID": "42", **extra,
    }
    return load_settings(env)


@pytest.fixture
def symbol():
    sym = "T" + uuid.uuid4().hex[:8].upper()
    yield sym
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DELETE FROM ra_event WHERE symbol = %s", (sym,))
        conn.execute("DELETE FROM ra_snapshot WHERE symbol = %s", (sym,))
        conn.execute("DELETE FROM ra_symbol_state WHERE symbol = %s", (sym,))


def q(sql, params=()):
    with psycopg.connect(URL, autocommit=True) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []


async def with_pool(settings, coro_fn):
    pool = create_pool(settings)
    await pool.open(wait=True, timeout=15)
    try:
        return await coro_fn(pool)
    finally:
        await pool.close()


def trimmed(story_step):
    return trim_snapshot(story_step[1])


# ---------------------------------------------------------------- 入库流程
def test_story_flow_dry_run(symbol):
    settings = settings_for()

    async def go(pool):
        out = []
        for step in story(symbol):
            out.append(await process_snapshot(pool, settings, trimmed(step)))
        return out

    results = asyncio.run(with_pool(settings, go))
    assert results[0]["mode"] == "baseline" and results[0]["notifications"] == []
    flat = [(i, n["ntype"], n["status"]) for i, r in enumerate(results) for n in r["notifications"]]
    assert flat == [
        (1, "confirmed", "dry_run"),   # 向下笔确认 + 向上笔开始
        (3, "warning", "dry_run"),     # 二买预警（连续 2 次）
        (4, "confirmed", "dry_run"),   # 二买确认
        (6, "warning", "dry_run"),     # 三卖预警
        (7, "cancelled", "dry_run"),   # 三卖撤销
    ]
    rows = q("SELECT kind, state FROM ra_event WHERE symbol=%s ORDER BY kind, event_key", (symbol,))
    assert ("bsp", "confirmed") in rows and ("bsp", "cancelled") in rows
    assert q("SELECT count(*) FROM ra_snapshot WHERE symbol=%s", (symbol,))[0][0] == 8
    texts = [r[0] for r in q(
        "SELECT n.text FROM ra_notification n JOIN ra_event e ON e.id=n.event_id WHERE e.symbol=%s", (symbol,))]
    assert all(t.startswith("【缠论实时】") for t in texts)


def test_telegram_enabled_creates_pending(symbol):
    settings = settings_for(telegram=True)

    async def go(pool):
        for step in story(symbol)[:2]:
            await process_snapshot(pool, settings, trimmed(step))

    asyncio.run(with_pool(settings, go))
    rows = q("SELECT n.status FROM ra_notification n JOIN ra_event e ON e.id=n.event_id WHERE e.symbol=%s", (symbol,))
    assert rows == [("pending",)]


def test_two_servers_same_snapshots_notify_once(symbol):
    sa, sb = settings_for("srvA"), settings_for("srvB")

    async def go(pool_a):
        pool_b = create_pool(sb)
        await pool_b.open(wait=True, timeout=15)
        try:
            for step in story(symbol):
                snap = trimmed(step)
                # 两台“同时”处理同一份快照
                await asyncio.gather(process_snapshot(pool_a, sa, snap), process_snapshot(pool_b, sb, snap))
        finally:
            await pool_b.close()

    asyncio.run(with_pool(sa, go))
    rows = q(
        "SELECT n.ntype, count(*) FROM ra_notification n JOIN ra_event e ON e.id=n.event_id "
        "WHERE e.symbol=%s GROUP BY n.ntype ORDER BY n.ntype", (symbol,))
    # 每类事件只通知一次：笔确认 1 + 买卖点确认 1 = confirmed 2，预警 2，撤销 1
    assert dict(rows) == {"confirmed": 2, "warning": 2, "cancelled": 1}


def test_older_snapshot_does_not_change_events(symbol):
    settings = settings_for()
    steps = story(symbol)

    async def go(pool):
        await process_snapshot(pool, settings, trimmed(steps[1]))
        return await process_snapshot(pool, settings, trimmed(steps[0]))  # 更旧的

    result = asyncio.run(with_pool(settings, go))
    assert result["mode"] == "skip_older" and result["new_events"] == 0


def test_cleanup_only_old_snapshots(symbol):
    settings = settings_for()

    async def go(pool):
        await process_snapshot(pool, settings, trimmed(story(symbol)[0]))
        q("UPDATE ra_snapshot SET received_at = now() - interval '40 days' WHERE symbol=%s", (symbol,))
        await process_snapshot(pool, settings, trimmed(story(symbol)[1]))
        return await cleanup_old_snapshots(pool, 30)

    deleted = asyncio.run(with_pool(settings, go))
    assert deleted >= 1
    assert q("SELECT count(*) FROM ra_snapshot WHERE symbol=%s", (symbol,))[0][0] == 1
    assert q("SELECT count(*) FROM ra_event WHERE symbol=%s", (symbol,))[0][0] > 0  # 事件表不受影响


# ---------------------------------------------------------------- Telegram 发送器
def telegram_mock(calls, fail_first=0):
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((str(request.url), body))
        state["n"] += 1
        if state["n"] <= fail_first:
            return httpx.Response(429, json={"ok": False, "description": "Too Many Requests",
                                             "parameters": {"retry_after": 1}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1000 + state["n"]}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_sender_replies_to_warning(symbol):
    settings = settings_for(telegram=True)
    calls = []

    async def go(pool):
        for step in story(symbol)[:5]:  # 含预警 + 确认
            await process_snapshot(pool, settings, trimmed(step))
        async with telegram_mock(calls) as http:
            backoff = {}
            while await notifier.send_one(pool, http, settings, backoff):
                pass

    asyncio.run(with_pool(settings, go))
    assert len(calls) == 3  # 笔确认、预警、买卖点确认
    assert calls[0][1].get("reply_to_message_id") is None
    assert calls[2][1]["reply_to_message_id"] == 1002  # 确认回复预警（预警是第 2 条发出的）
    assert all("TESTTOKEN" in url for url, _ in calls) and calls[0][1]["chat_id"] == "42"
    statuses = q("SELECT n.status FROM ra_notification n JOIN ra_event e ON e.id=n.event_id WHERE e.symbol=%s", (symbol,))
    assert set(statuses) == {("sent",)}


def test_sender_failure_marks_failed_and_backs_off(symbol):
    settings = settings_for(telegram=True)
    calls = []

    async def go(pool):
        await process_snapshot(pool, settings, trimmed(story(symbol)[0]))
        await process_snapshot(pool, settings, trimmed(story(symbol)[1]))
        async with telegram_mock(calls, fail_first=1) as http:
            backoff = {}
            assert await notifier.send_one(pool, http, settings, backoff) is True   # 失败一次
            assert await notifier.send_one(pool, http, settings, backoff) is False  # 退避中，不重复打
            return backoff

    backoff = asyncio.run(with_pool(settings, go))
    assert len(calls) == 1 and len(backoff) == 1
    row = q("SELECT n.status, n.attempts, n.last_error FROM ra_notification n JOIN ra_event e ON e.id=n.event_id "
            "WHERE e.symbol=%s", (symbol,))[0]
    assert row[0] == "failed" and row[1] == 1 and "429" in row[2] and "TESTTOKEN" not in row[2]


def test_two_senders_never_double_send(symbol):
    settings = settings_for(telegram=True)
    calls = []

    async def go(pool):
        for step in story(symbol):
            await process_snapshot(pool, settings, trimmed(step))
        pool2 = create_pool(settings)
        await pool2.open(wait=True, timeout=15)
        try:
            async with telegram_mock(calls) as http1, telegram_mock(calls) as http2:
                async def worker(p, http):
                    backoff = {}
                    while await notifier.send_one(p, http, settings, backoff):
                        pass
                await asyncio.gather(worker(pool, http1), worker(pool2, http2))
        finally:
            await pool2.close()

    asyncio.run(with_pool(settings, go))
    texts = [body["text"] for _, body in calls]
    assert len(texts) == len(set(texts)) == 5  # 5 条各发一次，没有重复


def test_old_backlog_is_skipped_not_sent(symbol):
    settings = settings_for(telegram=True)
    calls = []

    async def go(pool):
        await process_snapshot(pool, settings, trimmed(story(symbol)[0]))
        await process_snapshot(pool, settings, trimmed(story(symbol)[1]))
        q("UPDATE ra_notification SET created_at = now() - interval '3 hours' WHERE event_id IN "
          "(SELECT id FROM ra_event WHERE symbol=%s)", (symbol,))
        async with telegram_mock(calls) as http:
            await notifier.send_one(pool, http, settings, {})

    asyncio.run(with_pool(settings, go))
    assert calls == []
    assert q("SELECT n.status, n.skip_reason FROM ra_notification n JOIN ra_event e ON e.id=n.event_id "
             "WHERE e.symbol=%s", (symbol,)) == [("skipped", "too_old")]


# ---------------------------------------------------------------- HTTP 接口
def test_http_endpoints(symbol):
    settings = settings_for()
    good = {"Authorization": "Bearer s3cret"}
    with TestClient(create_app(settings)) as client:
        health = client.get("/health")
        assert health.status_code == 200 and health.json()["db"] == "ok"
        assert health.json()["telegram_enabled"] is False

        raw = story(symbol)[0][1]
        assert client.post("/ingest", json=raw).status_code == 401
        assert client.post("/ingest", json=raw, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/ingest", content=b"{not json", headers=good).status_code == 400
        assert client.post("/ingest", json={"symbol": "X"}, headers=good).status_code == 422
        ignored = client.post("/ingest", json={**raw, "resolution": "5m"}, headers=good)
        assert ignored.json()["status"] == "ignored"

        ok = client.post("/ingest", json=raw, headers=good)
        assert ok.status_code == 200 and ok.json()["mode"] == "baseline"
        second = client.post("/ingest", json=story(symbol)[1][1], headers=good).json()
        assert [n["ntype"] for n in second["notifications"]] == ["confirmed"]
        assert f"{symbol}:3m" in client.get("/health").json()["last_ingest"]


def test_http_rejects_oversized_body(symbol):
    settings = settings_for(MAX_BODY_MB="1")
    with TestClient(create_app(settings)) as client:
        big = make_raw(symbol=symbol, last="15:57")
        big["padding"] = "x" * (1024 * 1024 + 10)
        response = client.post("/ingest", json=big, headers={"Authorization": "Bearer s3cret"})
        assert response.status_code == 413
