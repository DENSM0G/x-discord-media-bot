from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from app.admin_web import AdminAPIError, get_admin_context, get_admin_user, record_audit
from app.config import (
    DEFAULT_VIDEO_PRESETS,
    SUPPORTED_VIDEO_CODECS,
    VALID_VIEW_MODES,
)
from app.config_manager import CONFIG_SCHEMA
from app.storage import FOLDER_NAME_RE, format_deletion_reason

logger = logging.getLogger(__name__)

VIDEO_PRESET_CHOICES: dict[str, list[str]] = {
    "libsvtav1": [str(i) for i in range(0, 14)],
    "libvpx-vp9": [str(i) for i in range(0, 6)],
    "libx265": [
        "veryslow", "slower", "slow", "medium",
        "fast", "faster", "veryfast", "superfast", "ultrafast",
    ],
}


class SettingsPatchRequest(BaseModel):
    updates: dict[str, Any]


def _build_settings_schema_hint() -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, meta in CONFIG_SCHEMA.items():
        if meta.secret:
            continue
        fields[key] = {
            "type": meta.value_type,
            "hot_reloadable": meta.hot_reloadable,
            "requires_restart": meta.requires_restart,
            "min": meta.min_val,
            "max": meta.max_val,
            "choices": list(meta.choices) if meta.choices else None,
            "allow_empty": meta.allow_empty,
        }
    return {
        "fields": fields,
        "video_codecs": list(SUPPORTED_VIDEO_CODECS),
        "video_presets": VIDEO_PRESET_CHOICES,
        "default_video_presets": dict(DEFAULT_VIDEO_PRESETS),
        "view_modes": list(VALID_VIEW_MODES),
    }


def create_stage3_router() -> APIRouter:
    router = APIRouter(prefix="/api", tags=["stage3"])

    # ------------------------------------------------------------------
    # Settings (.env hot-reload + restart-required tracking)
    # ------------------------------------------------------------------

    @router.get("/settings")
    async def api_get_settings(request: Request) -> JSONResponse:
        ctx = get_admin_context(request)
        payload = ctx.config_manager.export_safe_dict()
        payload["ok"] = True
        payload["schema"] = _build_settings_schema_hint()
        return JSONResponse(payload)

    @router.patch("/settings")
    async def api_patch_settings(request: Request, body: SettingsPatchRequest) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)

        # allow_secrets=False guarantees DISCORD_TOKEN can only be changed via /api/bot/token
        result = ctx.config_manager.update(body.updates, allow_secrets=False)
        changed_sorted = sorted(result.changed_keys)

        if changed_sorted:
            logger.info(
                "Admin '%s' updated settings: %s (restart_required=%s).",
                admin_user,
                ", ".join(changed_sorted),
                result.restart_required,
            )
            await record_audit(
                request,
                "settings.update",
                target=",".join(changed_sorted[:6]),
                details={"changed_keys": changed_sorted, "restart_required": result.restart_required},
            )

        payload = ctx.config_manager.export_safe_dict()
        payload["ok"] = True
        payload["changed_keys"] = changed_sorted
        payload["schema"] = _build_settings_schema_hint()
        return JSONResponse(payload)

    # ------------------------------------------------------------------
    # Live Processing Queue (Active + queue.json)
    # ------------------------------------------------------------------

    @router.get("/queue")
    async def api_get_queue(request: Request) -> JSONResponse:
        ctx = get_admin_context(request)
        now_ts = int(time.time())

        raw_active = ctx.controller.get_active_jobs()
        active_items: list[dict[str, Any]] = []
        active_ids: set[int] = set()
        for item in raw_active:
            mid = int(item["message_id"])
            active_ids.add(mid)
            started = int(item.get("started_at_ts") or now_ts)
            enriched = dict(item)
            enriched["elapsed_sec"] = max(0, now_ts - started)
            active_items.append(enriched)

        all_queued = ctx.storage.list_queued_jobs()
        pending_items: list[dict[str, Any]] = []
        for job in all_queued:
            if job.message_id in active_ids:
                continue
            d = job.to_dict()
            d["wait_sec"] = max(0, now_ts - int(job.created_at_ts))
            pending_items.append(d)

        return JSONResponse({
            "ok": True,
            "mode": ctx.controller.mode.value,
            "active": active_items,
            "pending": pending_items,
            "counts": {
                "active": len(active_items),
                "pending": len(pending_items),
                "total": len(active_items) + len(pending_items),
            },
        })

    @router.delete("/queue/{message_id}")
    async def api_delete_queue_job(request: Request, message_id: int) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)

        active_ids = {int(j["message_id"]) for j in ctx.controller.get_active_jobs()}
        if message_id in active_ids:
            raise AdminAPIError(
                409,
                "JOB_ALREADY_ACTIVE",
                f"Job {message_id} is currently executing and cannot be removed from queue.",
            )

        if not ctx.storage.has_queued_job(message_id):
            raise AdminAPIError(
                404,
                "QUEUE_JOB_NOT_FOUND",
                f"Queued job {message_id} was not found in queue.json.",
            )

        ctx.storage.dequeue_job(message_id)
        logger.info("Admin '%s' removed queued job %d from queue.json.", admin_user, message_id)
        await record_audit(request, "queue.remove_job", target=str(message_id))
        return JSONResponse({
            "ok": True,
            "removed_message_id": message_id,
            "pending_count": ctx.storage.get_pending_queue_count(),
        })

    @router.delete("/queue")
    async def api_clear_queue(request: Request) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)

        active_ids = {int(j["message_id"]) for j in ctx.controller.get_active_jobs()}
        removed = ctx.storage.clear_pending_jobs(exclude_message_ids=active_ids)
        logger.info("Admin '%s' cleared %d pending job(s) from queue.json.", admin_user, removed)
        await record_audit(request, "queue.clear", target="queue.json", details={"removed_count": removed})
        return JSONResponse({
            "ok": True,
            "removed_count": removed,
            "pending_count": ctx.storage.get_pending_queue_count(),
        })

    # ------------------------------------------------------------------
    # Archived Posts Browser, Thumbnails & Two-Mode Deletion
    # ------------------------------------------------------------------

    @router.get("/posts")
    async def api_list_posts(
        request: Request,
        search: str = Query(default=""),
        sort: str = Query(default="newest"),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=24, ge=1, le=100),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        cfg = ctx.config_manager.current
        result = await asyncio.to_thread(
            ctx.storage.list_posts,
            search=search,
            sort=sort,
            page=page,
            per_page=per_page,
            public_base_url=cfg.public_base_url,
        )
        return JSONResponse({"ok": True, **result})

    @router.get("/posts/{folder_name}/thumb")
    async def api_post_thumbnail(request: Request, folder_name: str) -> FileResponse:
        ctx = get_admin_context(request)
        thumb_path = await asyncio.to_thread(ctx.storage.resolve_admin_thumbnail, folder_name)
        if thumb_path is None:
            raise AdminAPIError(404, "POST_THUMB_NOT_FOUND", "Thumbnail not found for this post.")
        return FileResponse(
            path=str(thumb_path),
            headers={"Cache-Control": "private, max-age=300"},
        )

    @router.delete("/posts/{folder_name}")
    async def api_delete_post(
        request: Request,
        folder_name: str,
        mode: str = Query(default="disk_only"),
    ) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)

        cleaned = str(folder_name or "").strip()
        if not cleaned or ".." in cleaned or not FOLDER_NAME_RE.match(cleaned):
            raise AdminAPIError(400, "INVALID_POST_FOLDER", "Invalid post folder name.")

        delete_mode = str(mode or "disk_only").strip().lower()
        if delete_mode not in {"disk_only", "full_retract"}:
            raise AdminAPIError(
                400,
                "INVALID_DELETE_MODE",
                "Delete mode must be 'disk_only' or 'full_retract'.",
            )

        if ctx.storage.is_folder_active(cleaned):
            raise AdminAPIError(
                409,
                "POST_ACTIVE_IN_USE",
                f"Post '{cleaned}' is currently being processed and cannot be deleted yet.",
            )

        meta = await asyncio.to_thread(ctx.storage.load_meta, cleaned)
        if meta is None:
            raise AdminAPIError(404, "POST_NOT_FOUND", f"Post '{cleaned}' was not found.")

        discord_result: dict[str, Any] = {}

        if delete_mode == "full_retract":
            discord_result = await ctx.controller.retract_post_messages(meta)
            await asyncio.to_thread(ctx.storage.delete_post, cleaned, None)
        else:
            now_ts = int(time.time())
            notice = await asyncio.to_thread(
                ctx.storage.delete_post,
                cleaned,
                format_deletion_reason(now_ts),
            )
            if notice is not None:
                discord_result = await ctx.controller.apply_deleted_notices([notice])
            else:
                discord_result = {"applied": False, "queued_for_reconnect": False}

        disk = await asyncio.to_thread(ctx.storage.get_disk_summary)
        logger.info(
            "Admin '%s' deleted archived post '%s' (mode=%s, discord=%s).",
            admin_user,
            cleaned,
            delete_mode,
            discord_result,
        )
        await record_audit(
            request,
            "post.delete",
            target=cleaned,
            details={"mode": delete_mode, "discord_result": discord_result},
        )

        return JSONResponse({
            "ok": True,
            "deleted": cleaned,
            "mode": delete_mode,
            "discord_result": discord_result,
            "disk": disk,
        })

    return router
