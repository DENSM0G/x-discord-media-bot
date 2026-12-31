from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from app.admin_web import AdminAPIError, get_admin_context
from app.telemetry import LEVEL_ORDER, RANGE_SECONDS

logger = logging.getLogger(__name__)


def create_stage4_router() -> APIRouter:
    router = APIRouter(prefix="/api", tags=["stage4"])

    # ------------------------------------------------------------------
    # Container & Bot Monitoring Metrics
    # ------------------------------------------------------------------

    @router.get("/monitoring/metrics")
    async def api_monitoring_metrics(
        request: Request,
        range: str = Query(default="1h"),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        if ctx.telemetry is None:
            raise AdminAPIError(503, "TELEMETRY_UNAVAILABLE", "Telemetry service is not initialized.")

        range_key = str(range or "1h").strip().lower()
        if range_key not in RANGE_SECONDS:
            range_key = "1h"

        cookie_summary = await ctx.cookie_pool.get_summary()
        live_snap = await asyncio.to_thread(
            ctx.telemetry.collect_live_snapshot_sync,
            storage=ctx.storage,
            controller=ctx.controller,
            active_cookies=int(cookie_summary.get("active", 0)),
        )
        data = await asyncio.to_thread(
            ctx.telemetry.get_metrics,
            range_key=range_key,
            live_snapshot=live_snap,
        )
        return JSONResponse({"ok": True, **data})

    # ------------------------------------------------------------------
    # Users / Clients Consumption Statistics (+ Priority Groundwork)
    # ------------------------------------------------------------------

    @router.get("/users")
    async def api_list_users(
        request: Request,
        search: str = Query(default=""),
        guild_id: str = Query(default=""),
        sort: str = Query(default="bytes"),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=50, ge=1, le=100),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        if ctx.telemetry is None:
            raise AdminAPIError(503, "TELEMETRY_UNAVAILABLE", "Telemetry service is not initialized.")

        parsed_guild: int | None = None
        if guild_id and guild_id.strip():
            try:
                parsed_guild = int(guild_id.strip())
            except ValueError as exc:
                raise AdminAPIError(400, "INVALID_GUILD_ID", "guild_id must be an integer.") from exc

        disk_map = await asyncio.to_thread(ctx.storage.get_user_disk_usage_map)
        result = await asyncio.to_thread(
            ctx.telemetry.list_users,
            disk_usage_by_user=disk_map,
            search=search,
            guild_id=parsed_guild,
            sort=sort,
            page=page,
            per_page=per_page,
        )
        return JSONResponse({"ok": True, **result})

    # ------------------------------------------------------------------
    # Live Logs (Initial Query, Download & SSE Stream)
    # ------------------------------------------------------------------

    @router.get("/logs")
    async def api_get_logs(
        request: Request,
        level: str = Query(default="INFO"),
        module: str = Query(default=""),
        search: str = Query(default=""),
        limit: int = Query(default=300, ge=1, le=2000),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        if ctx.log_buffer is None:
            return JSONResponse({"ok": True, "items": []})
        items = ctx.log_buffer.query(level=level, module=module, search=search, limit=limit)
        return JSONResponse({"ok": True, "items": items})

    @router.get("/logs/download")
    async def api_download_logs(
        request: Request,
        level: str = Query(default="DEBUG"),
        module: str = Query(default=""),
        search: str = Query(default=""),
    ) -> PlainTextResponse:
        ctx = get_admin_context(request)
        text = (
            ctx.log_buffer.format_as_text(level=level, module=module, search=search)
            if ctx.log_buffer is not None
            else ""
        )
        return PlainTextResponse(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="xbot-logs.log"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/logs/stream")
    async def api_stream_logs(
        request: Request,
        level: str = Query(default="INFO"),
        module: str = Query(default=""),
    ) -> StreamingResponse:
        ctx = get_admin_context(request)
        if ctx.log_buffer is None:
            raise AdminAPIError(503, "LOGS_UNAVAILABLE", "Log buffer is not initialized.")

        min_levelno = LEVEL_ORDER.get(str(level or "INFO").strip().upper(), logging.INFO)
        mod_filter = str(module or "").strip().lower()
        log_buffer = ctx.log_buffer

        async def _event_generator() -> AsyncIterator[str]:
            sub = log_buffer.subscribe()
            _, queue = sub
            try:
                yield "event: connected\ndata: {\"ok\":true}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue

                    if entry["levelno"] < min_levelno:
                        continue
                    if mod_filter and mod_filter not in entry["logger"].lower():
                        continue
                    payload = json.dumps(entry, ensure_ascii=False)
                    yield f"id: {entry['seq']}\nevent: log\ndata: {payload}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                log_buffer.unsubscribe(sub)

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------
    # Administrator Audit Log
    # ------------------------------------------------------------------

    @router.get("/audit")
    async def api_list_audit(
        request: Request,
        search: str = Query(default=""),
        action: str = Query(default=""),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=50, ge=1, le=100),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        if ctx.telemetry is None:
            raise AdminAPIError(503, "TELEMETRY_UNAVAILABLE", "Telemetry service is not initialized.")

        result = await asyncio.to_thread(
            ctx.telemetry.list_audit,
            search=search,
            action=action,
            page=page,
            per_page=per_page,
        )
        return JSONResponse({"ok": True, **result})

    return router
