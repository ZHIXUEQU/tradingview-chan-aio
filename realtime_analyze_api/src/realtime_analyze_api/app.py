"""FastAPI 应用：POST /ingest 接收快照，GET /health 健康检查。"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Settings, load_settings, validate_for_serve
from .notifier import cleanup_loop, notifier_loop
from .snapshot import SnapshotError, trim_snapshot
from .store_db import create_pool, process_snapshot

log = logging.getLogger("realtime_analyze.app")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    validate_for_serve(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = create_pool(settings)
        await pool.open(wait=False)  # 数据库暂时连不上也让服务先起来，/health 会如实反映
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(notifier_loop(pool, settings, stop), name="notifier"),
            asyncio.create_task(cleanup_loop(pool, settings, stop), name="cleanup"),
        ]
        app.state.pool = pool
        log.info(
            "启动完成 server_id=%s telegram_enabled=%s discord_enabled=%s levels=%s",
            settings.server_id, settings.telegram_enabled, settings.discord_enabled, ",".join(settings.levels),
        )
        try:
            yield
        finally:
            stop.set()
            await asyncio.wait(tasks, timeout=10)
            await pool.close()

    app = FastAPI(title="realtime_analyze_api", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.started = time.time()
    app.state.locks = {}
    app.state.last_ingest = {}

    def authorized(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            token.strip().encode(), settings.shared_secret.encode()
        )

    @app.get("/health")
    async def health() -> JSONResponse:
        db = "ok"
        try:
            async with app.state.pool.connection(timeout=3) as conn:
                await conn.execute("SELECT 1")
        except Exception as error:  # noqa: BLE001
            db = f"error: {type(error).__name__}"
        body = {
            "status": "ok" if db == "ok" else "degraded",
            "db": db,
            "server_id": settings.server_id,
            "telegram_enabled": settings.telegram_enabled,
            "discord_enabled": settings.discord_enabled,
            "levels": list(settings.levels),
            "uptime_s": int(time.time() - app.state.started),
            "last_ingest": app.state.last_ingest,
        }
        return JSONResponse(body, status_code=200 if db == "ok" else 503)

    @app.post("/ingest")
    async def ingest(request: Request) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        limit = settings.max_body_mb * 1024 * 1024
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        body = await request.body()
        if len(body) > limit:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        try:
            raw = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        try:
            snap = trim_snapshot(
                raw, tail_bars=settings.tail_bars, tail_bi=settings.tail_bi, tail_bsp=settings.tail_bsp
            )
        except SnapshotError as error:
            return JSONResponse({"error": f"invalid snapshot: {error}"}, status_code=422)
        if snap["level"] not in settings.levels:
            return JSONResponse({"status": "ignored", "reason": f"level {snap['level']} not enabled"})

        key = (snap["symbol"], snap["level"])
        lock = app.state.locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:  # 同一个股票的快照串行处理
                started = time.perf_counter()
                summary = await process_snapshot(app.state.pool, settings, snap)
                elapsed_ms = int((time.perf_counter() - started) * 1000)
        except Exception:  # noqa: BLE001
            log.exception("处理快照失败 symbol=%s level=%s", *key)
            return JSONResponse({"error": "storage error"}, status_code=503)

        app.state.last_ingest[f"{key[0]}:{key[1]}"] = {"at": int(time.time()), "last_bar": snap["last_bar_et"]}
        log.info(
            "ingest %s %s last_bar=%s mode=%s new=%s(baseline %s) updated=%s notifications=%s %sms",
            key[0], key[1], snap["last_bar_et"], summary["mode"], summary["new_events"],
            summary["baseline_events"], summary["updated_events"],
            [f"{n['ntype']}/{n['status']}" for n in summary["notifications"]], elapsed_ms,
        )
        return JSONResponse({"status": "ok", "elapsed_ms": elapsed_ms, **summary})

    return app
