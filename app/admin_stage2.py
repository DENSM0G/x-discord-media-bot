from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.admin_web import AdminAPIError, get_admin_context, get_admin_user, record_audit
from app.config import is_discord_token_configured, mask_secret
from app.extractor import X_URL_REGEX, normalize_x_url, probe_single_cookie

logger = logging.getLogger(__name__)

DISCORD_API_ME_URL = "https://discord.com/api/v10/users/@me"


class SaveCookieRequest(BaseModel):
    filename: str
    content: str
    overwrite: bool = False


class TestCookieRequest(BaseModel):
    url: str | None = None
    apply_to_pool: bool = False
    save_as_default_url: bool = False


class UpdateTokenRequest(BaseModel):
    token: str
    auto_reconnect: bool = True


async def verify_discord_token(
    token: str,
    proxy_url: str | None,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """
    Pre-flight check against Discord API (/users/@me) using the configured proxy.
    Never logs or leaks the candidate token string.
    """
    connector: aiohttp.BaseConnector
    http_proxy: str | None = None

    if proxy_url and proxy_url.lower().startswith(("socks4://", "socks5://", "socks5h://")):
        from aiohttp_socks import ProxyConnector

        normalized = proxy_url.replace("socks5h://", "socks5://", 1)
        connector = ProxyConnector.from_url(normalized, rdns=True)
    else:
        connector = aiohttp.TCPConnector()
        if proxy_url:
            http_proxy = proxy_url

    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=min(10.0, timeout))
    req_kwargs: dict[str, Any] = {}
    if http_proxy:
        req_kwargs["proxy"] = http_proxy

    try:
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=client_timeout,
            headers={
                "Authorization": f"Bot {token}",
                "User-Agent": "x-discord-media-bot-admin (https://github.com/DENSM0G/x-discord-media-bot, 1.2.0)",
                "Accept": "application/json",
            },
        ) as session:
            async with session.get(DISCORD_API_ME_URL, **req_kwargs) as resp:
                if resp.status == 401:
                    raise AdminAPIError(
                        400,
                        "DISCORD_TOKEN_INVALID",
                        "Discord rejected this token (HTTP 401 Unauthorized). Existing token was NOT modified.",
                    )

                if resp.status == 429:
                    raise AdminAPIError(
                        429,
                        "DISCORD_API_RATE_LIMITED",
                        "Discord API rate-limited token verification (HTTP 429). Try again shortly.",
                    )

                if resp.status != 200:
                    raise AdminAPIError(
                        502,
                        "DISCORD_API_UNREACHABLE",
                        f"Unexpected Discord API status during token verification: HTTP {resp.status}.",
                    )

                try:
                    data = await resp.json()
                except Exception as exc:
                    raise AdminAPIError(
                        502,
                        "DISCORD_API_UNREACHABLE",
                        "Discord API returned invalid JSON during token verification.",
                    ) from exc

                if not isinstance(data, dict) or not data.get("bot"):
                    raise AdminAPIError(
                        400,
                        "DISCORD_USER_TOKEN_REJECTED",
                        "Provided token does not belong to a Discord Bot account.",
                    )

                return {
                    "id": str(data.get("id") or ""),
                    "username": str(data.get("username") or ""),
                    "discriminator": str(data.get("discriminator") or "0"),
                    "global_name": data.get("global_name"),
                    "avatar": data.get("avatar"),
                }
    except AdminAPIError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        logger.warning("Discord token verification network/proxy error: %s", type(exc).__name__)
        raise AdminAPIError(
            502,
            "DISCORD_API_UNREACHABLE",
            f"Could not reach Discord API via configured network/proxy ({type(exc).__name__}).",
        ) from exc


def create_stage2_router() -> APIRouter:
    router = APIRouter(prefix="/api", tags=["stage2"])
    cookie_test_sem = asyncio.Semaphore(1)

    # ------------------------------------------------------------------
    # Cookies Pool Management
    # ------------------------------------------------------------------

    @router.get("/cookies")
    async def api_list_cookies(request: Request) -> JSONResponse:
        ctx = get_admin_context(request)
        cfg = ctx.config_manager.current
        listing = await ctx.cookie_pool.list_entries()
        return JSONResponse({
            "ok": True,
            "items": listing["items"],
            "skipped": listing["skipped"],
            "summary": listing["summary"],
            "default_test_url": cfg.cookie_test_url,
            "cooldown_sec": cfg.cookie_cooldown_sec,
        })

    @router.post("/cookies")
    async def api_save_cookie(request: Request, body: SaveCookieRequest) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)
        saved = await ctx.cookie_pool.save_cookie_file(
            filename=body.filename,
            content=body.content,
            overwrite=body.overwrite,
        )
        logger.info(
            "Admin '%s' saved cookie '%s' (overwrite=%s, warnings=%s).",
            admin_user,
            saved["item"]["name"],
            body.overwrite,
            saved["warnings"],
        )
        await record_audit(
            request,
            "cookie.save",
            target=saved["item"]["name"],
            details={"overwrite": body.overwrite, "warnings": saved["warnings"]},
        )
        return JSONResponse({
            "ok": True,
            "item": saved["item"],
            "warnings": saved["warnings"],
            "summary": saved["summary"],
        })

    @router.delete("/cookies/{filename}")
    async def api_delete_cookie(request: Request, filename: str) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)
        result = await ctx.cookie_pool.delete_cookie_file(filename)
        logger.info("Admin '%s' deleted cookie '%s'.", admin_user, result["deleted"])
        await record_audit(request, "cookie.delete", target=result["deleted"])
        return JSONResponse({
            "ok": True,
            "deleted": result["deleted"],
            "summary": result["summary"],
        })

    @router.post("/cookies/{filename}/reset")
    async def api_reset_cookie(request: Request, filename: str) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)
        result = await ctx.cookie_pool.reset_cookie_status(filename)
        logger.info("Admin '%s' reset status for cookie '%s'.", admin_user, result["item"]["name"])
        await record_audit(request, "cookie.reset", target=result["item"]["name"])
        return JSONResponse({
            "ok": True,
            "item": result["item"],
            "summary": result["summary"],
        })

    @router.post("/cookies/{filename}/test")
    async def api_test_cookie(request: Request, filename: str, body: TestCookieRequest) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)
        cfg = ctx.config_manager.current

        cookie_path = await ctx.cookie_pool.resolve_cookie_file(filename)

        target_url = (body.url or "").strip() or cfg.cookie_test_url.strip()
        if not target_url:
            raise AdminAPIError(
                400,
                "TEST_URL_REQUIRED",
                "Enter an X post URL to test (or set a default COOKIE_TEST_URL).",
            )

        if not X_URL_REGEX.search(target_url):
            raise AdminAPIError(
                400,
                "INVALID_TEST_URL",
                "Test URL must be a valid X/Twitter status link (e.g. https://x.com/user/status/123456).",
            )

        canonical_url = normalize_x_url(target_url)

        if body.save_as_default_url:
            ctx.config_manager.update({"COOKIE_TEST_URL": canonical_url})
            cfg = ctx.config_manager.current

        async with cookie_test_sem:
            test_result = await probe_single_cookie(
                canonical_url,
                cfg,
                cookie_path,
                timeout=30.0,
            )

        if body.apply_to_pool:
            snapshot = await ctx.cookie_pool.apply_test_outcome(
                cookie_path.name,
                test_result.status,
                reason=test_result.error_message,
                wait_seconds=test_result.retry_after_sec,
            )
        else:
            snapshot = await ctx.cookie_pool.get_entry_snapshot(cookie_path.name)

        logger.info(
            "Admin '%s' tested cookie '%s' on %s -> status=%s (%dms, apply=%s).",
            admin_user,
            cookie_path.name,
            canonical_url,
            test_result.status,
            test_result.elapsed_ms,
            body.apply_to_pool,
        )

        await record_audit(
            request,
            "cookie.test",
            target=cookie_path.name,
            details={
                "status": test_result.status,
                "elapsed_ms": test_result.elapsed_ms,
                "apply_to_pool": body.apply_to_pool,
            },
        )
        return JSONResponse({
            "ok": True,
            "filename": cookie_path.name,
            "result": test_result.to_dict(),
            "applied_to_pool": body.apply_to_pool,
            "item": snapshot["item"],
            "summary": snapshot["summary"],
            "default_test_url": ctx.config_manager.current.cookie_test_url,
        })

    # ------------------------------------------------------------------
    # Discord Bot Token (Write-Only + Pre-Flight Verification)
    # ------------------------------------------------------------------

    @router.get("/bot/token")
    async def api_get_token_status(request: Request) -> JSONResponse:
        ctx = get_admin_context(request)
        cfg = ctx.config_manager.current
        bot_status = ctx.controller.get_status()
        return JSONResponse({
            "ok": True,
            "configured": is_discord_token_configured(cfg.discord_token),
            "masked": mask_secret(cfg.discord_token),
            "bot_user": bot_status["bot_user"],
            "bot_user_id": bot_status["bot_user_id"],
            "connected": bot_status["connected"],
            "mode": bot_status["mode"],
        })

    @router.post("/bot/token")
    async def api_update_token(request: Request, body: UpdateTokenRequest) -> JSONResponse:
        ctx = get_admin_context(request)
        admin_user = get_admin_user(request)

        candidate = str(body.token or "").strip()
        if (
            not is_discord_token_configured(candidate)
            or any(ch.isspace() for ch in candidate)
            or len(candidate) < 20
        ):
            raise AdminAPIError(
                400,
                "DISCORD_TOKEN_MALFORMED",
                "Discord bot token is empty, placeholder, or contains invalid whitespace.",
            )

        cfg = ctx.config_manager.current
        verified_bot = await verify_discord_token(candidate, cfg.proxy_url, timeout=15.0)

        ctx.config_manager.update({"DISCORD_TOKEN": candidate}, allow_secrets=True)
        logger.info(
            "Admin '%s' verified and saved new DISCORD_TOKEN for bot '%s' (id=%s).",
            admin_user,
            verified_bot["username"],
            verified_bot["id"],
        )

        reconnected = False
        if body.auto_reconnect:
            await ctx.controller.reload_bot(updated_by=admin_user, start_if_stopped=True)
            reconnected = True

        await record_audit(
            request,
            "bot.token_update",
            target=verified_bot["username"],
            details={"bot_id": verified_bot["id"], "reconnected": reconnected},
        )
        return JSONResponse({
            "ok": True,
            "configured": True,
            "masked": mask_secret(candidate),
            "verified_bot": verified_bot,
            "reconnected": reconnected,
            "bot": ctx.controller.get_status(),
        })

    return router
