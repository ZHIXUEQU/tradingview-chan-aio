"""消息发送与后台清理任务。

发送器：
  - 只在 TELEGRAM_ENABLED=true 时运行；干跑时消息在入库时就是 dry_run，这里什么都不做。
  - 从 ra_notification 里按创建时间取一条 pending / failed（FOR UPDATE SKIP LOCKED），
    两台服务器的发送器不会拿到同一条，所以不会重复发送。
  - 确认 / 撤销消息会回复对应的预警消息（用预警发出后记下的 telegram_message_id）。
  - 失败重试（指数退避，最多 MAX_ATTEMPTS 次）；超过 TOO_OLD_MINUTES 的积压消息直接标记 skipped，
    避免长时间故障恢复后一次性补发一堆过时消息。
  - 每条之间间隔 ~1.1 秒，遵守 Telegram 的发送频率限制。

Discord（Webhook）渠道：内容和 Telegram 完全一样。
  - 配置了 DISCORD_WEBHOOK_URL 即开启（DISCORD_ENABLED=false 可暂时关闭）。
  - Telegram 和 Discord 同时开启时并发发送，互不影响；Discord 只在这条消息第一次处理时发，
    Telegram 因失败重试时不会重复发 Discord；Discord 自己在这一次里最多尝试 3 次（尊重 429 的等待时间）。
  - 只开 Discord 时，Discord 就是唯一渠道，按行状态正常重试。
  - Webhook 不支持“回复”，所以确认 / 撤销消息的正文里已经写明“此前已预警”。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, NamedTuple

import httpx
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import Settings
from .store_db import cleanup_old_snapshots

log = logging.getLogger("realtime_analyze.notifier")

MAX_ATTEMPTS = 5
TOO_OLD_MINUTES = 60
SEND_INTERVAL_S = 1.1
IDLE_POLL_S = 3.0

PICK_SQL = """
SELECT n.id, n.event_id, n.ntype, n.text, n.attempts,
       EXTRACT(EPOCH FROM (now() - n.created_at)) / 60.0 AS age_min,
       (SELECT w.telegram_message_id FROM ra_notification w
         WHERE w.event_id = n.event_id AND w.ntype = 'warning' AND w.status = 'sent'
           AND n.ntype <> 'warning') AS reply_to
FROM ra_notification n
WHERE n.status IN ('pending', 'failed') AND n.attempts < %s AND n.id <> ALL(%s::bigint[])
ORDER BY n.created_at, n.id
LIMIT 1
FOR UPDATE OF n SKIP LOCKED
"""


async def telegram_send(
    http: httpx.AsyncClient, token: str, chat_id: str, text: str, reply_to: int | None
) -> tuple[bool, int | None, str | None, float]:
    """返回 (是否成功, message_id, 错误信息, 建议等待秒数)。错误信息里不会出现 token。"""
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    try:
        response = await http.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
    except httpx.HTTPError as error:
        return False, None, f"{type(error).__name__}: {error}".replace(token, "***"), 0.0
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code == 200 and data.get("ok"):
        return True, data["result"]["message_id"], None, 0.0
    retry_after = float((data.get("parameters") or {}).get("retry_after") or 0)
    description = str(data.get("description") or response.text[:200]).replace(token, "***")
    return False, None, f"HTTP {response.status_code}: {description}", retry_after


# ---------------------------------------------------------------------------
# Discord（Webhook）
# ---------------------------------------------------------------------------
DISCORD_TRIES = 3
DISCORD_RETRY_BASE_S = 1.0
DISCORD_MAX_WAIT_S = 10.0


class DiscordResult(NamedTuple):
    ok: bool
    error: str | None
    retry_after: float
    retryable: bool


def discord_escape(text: str) -> str:
    """Discord 会把 * _ ~ ` | 当成 Markdown 语法；加反斜杠让它们按原样显示。"""
    for ch in ("\\", "*", "_", "~", "`", "|"):
        text = text.replace(ch, "\\" + ch)
    return text


async def discord_send(http: httpx.AsyncClient, url: str, text: str) -> DiscordResult:
    """向 Webhook 发一条消息。错误信息里不会出现 Webhook 地址（它等同于密码）。"""
    payload = {
        "content": discord_escape(text)[:2000],  # Discord 单条上限 2000 字符
        "allowed_mentions": {"parse": []},  # 不触发任何 @提及
    }
    try:
        response = await http.post(url, json=payload)
    except httpx.HTTPError as error:
        return DiscordResult(False, f"{type(error).__name__}: {error}".replace(url, "***"), 0.0, True)
    if response.status_code in (200, 204):
        return DiscordResult(True, None, 0.0, False)
    retry_after = 0.0
    if response.status_code == 429:
        try:
            retry_after = float(response.json().get("retry_after") or response.headers.get("Retry-After") or 1)
        except (ValueError, TypeError):
            retry_after = 1.0
    detail = response.text[:200].replace(url, "***")
    # 429 和 5xx 值得重试；其它 4xx（地址失效、请求格式错）重试也没用
    retryable = response.status_code == 429 or response.status_code >= 500
    return DiscordResult(False, f"HTTP {response.status_code}: {detail}", retry_after, retryable)


async def discord_send_with_retry(http: httpx.AsyncClient, url: str, text: str) -> DiscordResult:
    result = DiscordResult(False, "未发送", 0.0, False)
    for attempt in range(1, DISCORD_TRIES + 1):
        result = await discord_send(http, url, text)
        if result.ok or not result.retryable or attempt == DISCORD_TRIES:
            return result
        await asyncio.sleep(min(DISCORD_MAX_WAIT_S, result.retry_after or DISCORD_RETRY_BASE_S * attempt))
    return result


async def send_one(
    pool: AsyncConnectionPool, http: httpx.AsyncClient, settings: Settings, backoff: dict[int, float]
) -> bool:
    """发送一条待发消息。返回是否处理了一条（False = 当前没有待发的）。"""
    if not settings.notify_enabled:
        return False
    now_m = time.monotonic()
    for key in [k for k, until in backoff.items() if until <= now_m]:
        del backoff[key]
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(PICK_SQL, (MAX_ATTEMPTS, list(backoff)))
                row = await cur.fetchone()
                if row is None:
                    return False
                if row["age_min"] > TOO_OLD_MINUTES:
                    await cur.execute(
                        "UPDATE ra_notification SET status='skipped', skip_reason='too_old' WHERE id=%s",
                        (row["id"],),
                    )
                    log.warning("消息积压超过 %s 分钟，跳过 id=%s", TOO_OLD_MINUTES, row["id"])
                    return True

                send_telegram = settings.telegram_enabled
                # Discord 只在第一次处理这条消息时发（Telegram 重试时不再重发，避免重复）；
                # 没开 Telegram 时 Discord 是唯一渠道，按行状态正常重试。
                send_discord = settings.discord_enabled and (row["attempts"] == 0 or not send_telegram)

                async def _telegram():
                    return await telegram_send(
                        http, settings.telegram_bot_token, settings.telegram_chat_id, row["text"], row["reply_to"]
                    )

                tg_result = dc_result = None
                if send_telegram and send_discord:
                    tg_result, dc_result = await asyncio.gather(
                        _telegram(), discord_send_with_retry(http, settings.discord_webhook_url, row["text"])
                    )
                elif send_telegram:
                    tg_result = await _telegram()
                else:
                    dc_result = await discord_send_with_retry(http, settings.discord_webhook_url, row["text"])

                if dc_result is not None:
                    if dc_result.ok:
                        log.info("Discord 已发送 id=%s ntype=%s", row["id"], row["ntype"])
                    else:
                        log.warning("Discord 发送失败 id=%s ntype=%s：%s", row["id"], row["ntype"], dc_result.error)

                if tg_result is not None:  # 行状态跟随 Telegram（和以前完全一样）
                    ok, message_id, error, retry_after = tg_result
                else:  # 只开了 Discord：行状态跟随 Discord
                    ok, message_id, error, retry_after = dc_result.ok, None, dc_result.error, dc_result.retry_after
                if ok:
                    await cur.execute(
                        "UPDATE ra_notification SET status='sent', telegram_message_id=%s, sent_at=now(), "
                        "attempts=attempts+1, last_error=NULL WHERE id=%s",
                        (message_id, row["id"]),
                    )
                    log.info("已发送 id=%s ntype=%s message_id=%s", row["id"], row["ntype"], message_id)
                else:
                    await cur.execute(
                        "UPDATE ra_notification SET status='failed', attempts=attempts+1, last_error=%s WHERE id=%s",
                        (error, row["id"]),
                    )
                    wait = max(retry_after, min(300.0, 10.0 * 2 ** row["attempts"]))
                    backoff[row["id"]] = time.monotonic() + wait
                    log.warning("发送失败 id=%s 第 %s 次：%s（%.0f 秒后重试）", row["id"], row["attempts"] + 1, error, wait)
                return True


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def notifier_loop(pool: AsyncConnectionPool, settings: Settings, stop: asyncio.Event) -> None:
    if not settings.notify_enabled:
        log.info("Telegram 和 Discord 都未开启：干跑模式，消息只写库和日志，不会发送")
        return
    channels = [name for name, on in (("Telegram", settings.telegram_enabled), ("Discord", settings.discord_enabled)) if on]
    log.info("发送器已启动，渠道：%s", " + ".join(channels))
    backoff: dict[int, float] = {}
    async with httpx.AsyncClient(timeout=15.0) as http:
        while not stop.is_set():
            try:
                worked = await send_one(pool, http, settings, backoff)
            except Exception:  # noqa: BLE001 - 发送器不能因为一次异常退出
                log.exception("发送器异常，5 秒后继续")
                await _sleep(stop, 5.0)
                continue
            await _sleep(stop, SEND_INTERVAL_S if worked else IDLE_POLL_S)


async def cleanup_loop(pool: AsyncConnectionPool, settings: Settings, stop: asyncio.Event) -> None:
    """每小时清理一次 ra_snapshot 里超过保留期的快照（只删这一张表）。"""
    await _sleep(stop, 60.0)
    while not stop.is_set():
        try:
            deleted = await cleanup_old_snapshots(pool, settings.snapshot_retention_days)
            log.info("清理 %s 天前的快照：删除 %s 行", settings.snapshot_retention_days, deleted)
        except Exception:  # noqa: BLE001
            log.exception("清理快照失败，下个周期重试")
        await _sleep(stop, 3600.0)
