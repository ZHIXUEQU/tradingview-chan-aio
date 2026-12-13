"""Discord 渠道的测试。前半部分不需要数据库；后半部分需要 TEST_DATABASE_URL（同 test_integration.py）。"""

import asyncio
import json
import os
import uuid

import httpx
import psycopg
import pytest

from realtime_analyze_api import notifier
from realtime_analyze_api.config import ConfigError, load_settings, validate_for_serve
from realtime_analyze_api.samples import story
from realtime_analyze_api.snapshot import trim_snapshot
from realtime_analyze_api.store_db import create_pool, process_snapshot

HOOK = "https://discord.com/api/webhooks/123456789/SECRET-TOKEN-xyz"
URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(notifier, "DISCORD_RETRY_BASE_S", 0.0)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------- 配置
def env(**kw):
    base = {"DATABASE_URL": "postgresql://u:p@h/db", "ANALYZE_SHARED_SECRET": "s"}
    return load_settings({**base, **kw})


def test_discord_enabled_only_when_webhook_is_set():
    assert env().discord_enabled is False and env().notify_enabled is False
    on = env(DISCORD_WEBHOOK_URL=HOOK)
    assert on.discord_enabled and on.notify_enabled and not on.telegram_enabled
    assert env(DISCORD_WEBHOOK_URL=HOOK, DISCORD_ENABLED="false").discord_enabled is False
    assert env(TELEGRAM_ENABLED="true").notify_enabled is True


def test_discord_url_is_validated():
    validate_for_serve(env(DISCORD_WEBHOOK_URL=HOOK))  # 不抛异常
    with pytest.raises(ConfigError, match="DISCORD_WEBHOOK_URL"):
        validate_for_serve(env(DISCORD_WEBHOOK_URL="not-a-url"))
    validate_for_serve(env(DISCORD_WEBHOOK_URL="not-a-url", DISCORD_ENABLED="false"))  # 关闭时不检查


# ---------------------------------------------------------------- 发送
def test_escape_markdown_characters():
    assert notifier.discord_escape("a_b*c~d`e|f\\g") == "a\\_b\\*c\\~d\\`e\\|f\\\\g"
    assert notifier.discord_escape("【缠论实时】QQQ 3m ▲ 641.76 → 640.84 (T2,T3B)") == "【缠论实时】QQQ 3m ▲ 641.76 → 640.84 (T2,T3B)"


def test_discord_send_payload_and_success():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(204)

    async def go():
        async with client(handler) as http:
            return await notifier.discord_send(http, HOOK, "第一行\n第二行 x_y")

    result = asyncio.run(go())
    assert result.ok and seen[0]["content"] == "第一行\n第二行 x\\_y"
    assert seen[0]["allowed_mentions"] == {"parse": []}


def test_discord_content_is_truncated_to_2000():
    seen = []

    async def go():
        async with client(lambda r: (seen.append(json.loads(r.content)), httpx.Response(204))[1]) as http:
            await notifier.discord_send(http, HOOK, "x" * 5000)

    asyncio.run(go())
    assert len(seen[0]["content"]) == 2000


def test_retry_on_429_then_success():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"message": "rate limited", "retry_after": 0.01, "global": False})
        return httpx.Response(204)

    async def go():
        async with client(handler) as http:
            return await notifier.discord_send_with_retry(http, HOOK, "hi")

    assert asyncio.run(go()).ok and len(calls) == 2


def test_5xx_retried_three_times_then_gives_up():
    calls = []

    async def go():
        async with client(lambda r: (calls.append(1), httpx.Response(502, text="bad gateway"))[1]) as http:
            return await notifier.discord_send_with_retry(http, HOOK, "hi")

    result = asyncio.run(go())
    assert not result.ok and len(calls) == 3 and "502" in result.error


def test_4xx_is_not_retried_and_url_never_leaks():
    calls = []

    async def go():
        body = f"Unknown Webhook {HOOK}"
        async with client(lambda r: (calls.append(1), httpx.Response(404, text=body))[1]) as http:
            return await notifier.discord_send_with_retry(http, HOOK, "hi")

    result = asyncio.run(go())
    assert not result.ok and len(calls) == 1
    assert "SECRET-TOKEN" not in result.error and "***" in result.error


def test_network_error_message_hides_url():
    def handler(request):
        raise httpx.ConnectError(f"cannot connect to {HOOK}")

    async def go():
        async with client(handler) as http:
            return await notifier.discord_send(http, HOOK, "hi")

    result = asyncio.run(go())
    assert not result.ok and result.retryable and "SECRET-TOKEN" not in result.error


# ---------------------------------------------------------------- 与数据库一起（需要 TEST_DATABASE_URL）
needs_db = pytest.mark.skipif(not URL, reason="未设置 TEST_DATABASE_URL")


def settings_for(*, telegram=False, discord=False, **extra):
    e = {
        "DATABASE_URL": URL or "postgresql://x", "ANALYZE_SHARED_SECRET": "s", "SERVER_ID": "srvA",
        "TELEGRAM_ENABLED": "true" if telegram else "false",
        "TELEGRAM_BOT_TOKEN": "123:TESTTOKEN", "TELEGRAM_CHAT_ID": "42", **extra,
    }
    if discord:
        e["DISCORD_WEBHOOK_URL"] = HOOK
    return load_settings(e)


@pytest.fixture
def symbol():
    sym = "D" + uuid.uuid4().hex[:8].upper()
    yield sym
    if URL:
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute("DELETE FROM ra_event WHERE symbol = %s", (sym,))
            conn.execute("DELETE FROM ra_snapshot WHERE symbol = %s", (sym,))
            conn.execute("DELETE FROM ra_symbol_state WHERE symbol = %s", (sym,))


def q(sql, params=()):
    with psycopg.connect(URL, autocommit=True) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []


def statuses(symbol):
    return q("SELECT n.ntype, n.status, n.attempts, n.telegram_message_id, n.last_error FROM ra_notification n "
             "JOIN ra_event e ON e.id=n.event_id WHERE e.symbol=%s ORDER BY n.id", (symbol,))


async def feed(settings, symbol, steps=2):
    pool = create_pool(settings)
    await pool.open(wait=True, timeout=15)
    try:
        for _title, raw in story(symbol)[:steps]:
            await process_snapshot(pool, settings, trim_snapshot(raw))
        return pool
    except Exception:
        await pool.close()
        raise


def router(telegram_handler, discord_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        return (telegram_handler if request.url.host == "api.telegram.org" else discord_handler)(request)
    return handler


@needs_db
def test_only_discord_enabled_creates_pending_not_dry_run(symbol):
    settings = settings_for(discord=True)

    async def go():
        pool = await feed(settings, symbol)
        await pool.close()

    asyncio.run(go())
    assert [(r[0], r[1]) for r in statuses(symbol)] == [("confirmed", "pending")]


@needs_db
def test_nothing_enabled_is_still_dry_run(symbol):
    settings = settings_for()

    async def go():
        pool = await feed(settings, symbol)
        await pool.close()

    asyncio.run(go())
    assert [(r[0], r[1]) for r in statuses(symbol)] == [("confirmed", "dry_run")]


@needs_db
def test_both_channels_get_identical_text_and_row_is_sent(symbol):
    settings = settings_for(telegram=True, discord=True)
    tg, dc = [], []

    def tg_handler(request):
        tg.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

    def dc_handler(request):
        dc.append(json.loads(request.content))
        return httpx.Response(204)

    async def go():
        pool = await feed(settings, symbol)
        try:
            async with client(router(tg_handler, dc_handler)) as http:
                while await notifier.send_one(pool, http, settings, {}):
                    pass
        finally:
            await pool.close()

    asyncio.run(go())
    assert len(tg) == len(dc) == 1
    assert dc[0]["content"] == notifier.discord_escape(tg[0]["text"])  # 内容一致（仅 Markdown 转义不同）
    assert statuses(symbol)[0][:4] == ("confirmed", "sent", 1, 777)


@needs_db
def test_telegram_retry_does_not_resend_discord(symbol):
    settings = settings_for(telegram=True, discord=True)
    tg_calls, dc_calls = [], []

    def tg_handler(request):
        tg_calls.append(1)
        if len(tg_calls) == 1:
            return httpx.Response(429, json={"ok": False, "description": "slow down", "parameters": {"retry_after": 1}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    def dc_handler(request):
        dc_calls.append(1)
        return httpx.Response(204)

    async def go():
        pool = await feed(settings, symbol)
        try:
            async with client(router(tg_handler, dc_handler)) as http:
                await notifier.send_one(pool, http, settings, {})   # Telegram 失败，Discord 成功
                assert statuses(symbol)[0][1] == "failed"
                await notifier.send_one(pool, http, settings, {})   # 重试：Telegram 成功，Discord 不再发
        finally:
            await pool.close()

    asyncio.run(go())
    assert len(tg_calls) == 2 and len(dc_calls) == 1
    assert statuses(symbol)[0][:3] == ("confirmed", "sent", 2)


@needs_db
def test_discord_down_does_not_affect_telegram(symbol):
    settings = settings_for(telegram=True, discord=True)
    dc_calls = []

    def dc_handler(request):
        dc_calls.append(1)
        return httpx.Response(500, text="boom")

    def tg_handler(request):
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})

    async def go():
        pool = await feed(settings, symbol)
        try:
            async with client(router(tg_handler, dc_handler)) as http:
                await notifier.send_one(pool, http, settings, {})
        finally:
            await pool.close()

    asyncio.run(go())
    assert len(dc_calls) == 3  # Discord 自己尝试了 3 次
    assert statuses(symbol)[0][:4] == ("confirmed", "sent", 1, 9)  # Telegram 照常成功，行状态不受影响


@needs_db
def test_discord_only_success_and_failure(symbol):
    settings = settings_for(discord=True)
    mode = {"fail": True}

    def dc_handler(request):
        return httpx.Response(500, text=f"boom {HOOK}") if mode["fail"] else httpx.Response(204)

    async def go():
        pool = await feed(settings, symbol)
        try:
            async with client(router(lambda r: pytest.fail("不应调用 Telegram"), dc_handler)) as http:
                await notifier.send_one(pool, http, settings, {})   # 全部失败 -> failed
                first = statuses(symbol)[0]
                mode["fail"] = False
                await notifier.send_one(pool, http, settings, {})   # 重试成功 -> sent
                return first
        finally:
            await pool.close()

    first = asyncio.run(go())
    assert first[1] == "failed" and first[2] == 1 and "SECRET-TOKEN" not in first[4]
    assert statuses(symbol)[0][:4] == ("confirmed", "sent", 2, None)  # 没有 telegram_message_id


@needs_db
def test_send_one_is_noop_when_no_channel_enabled(symbol):
    settings = settings_for()

    async def go():
        pool = await feed(settings, symbol)
        try:
            async with client(lambda r: pytest.fail("不应发送")) as http:
                return await notifier.send_one(pool, http, settings, {})
        finally:
            await pool.close()

    assert asyncio.run(go()) is False
