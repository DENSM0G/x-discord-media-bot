from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import Config
from app.config_manager import ConfigManager, ConfigValidationError
from app.controller import BotController, BotControllerError
from app.cookies import CookieManagementError, CookiePool
from app.storage import StorageManager

if TYPE_CHECKING:
    from app.telemetry import LogRingBufferHandler, TelemetryManager

logger = logging.getLogger(__name__)

ADMIN_VERSION = "1.4.0-dev"
_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
    (
        b"content-security-policy",
        b"default-src 'self'; img-src 'self' data: https://cdn.discordapp.com; "
        b"style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
    ),
)


@dataclass
class AdminContext:
    """Shared service container stored on admin_app.state.ctx for Stage 1–4 routers."""
    config_manager: ConfigManager
    storage: StorageManager
    cookie_pool: CookiePool
    controller: BotController
    request_restart: Callable[[], None]
    service_started_at: float
    telemetry: TelemetryManager | None = None
    log_buffer: LogRingBufferHandler | None = None


class AdminAPIError(Exception):
    """Structured API error translated into localized JSON responses."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        detail: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.error_code = error_code
        self.detail = detail
        self.extra = extra or {}


def api_error_response(
    status_code: int,
    error_code: str,
    detail: str,
    **extra: Any,
) -> JSONResponse:
    payload: dict[str, Any] = {
        "ok": False,
        "error_code": error_code,
        "detail": detail,
    }
    if extra:
        payload.update(extra)
    return JSONResponse(status_code=status_code, content=payload)


def get_admin_context(request: Request) -> AdminContext:
    return request.app.state.ctx  # type: ignore[no-any-return]


def get_admin_user(request: Request) -> str:
    return str(getattr(request.state, "admin_user", "unknown"))


def get_client_ip(request: Request) -> str:
    headers = getattr(request, "headers", None)
    if headers is not None:
        real_ip = str(headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        xff = str(headers.get("x-forwarded-for") or "").strip()
        if xff:
            return xff.split(",", 1)[0].strip()
    client = getattr(request, "client", None)
    if client is not None and getattr(client, "host", None):
        return str(client.host)
    return "unknown"


async def record_audit(
    request: Request,
    action: str,
    target: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    ctx = get_admin_context(request)
    if ctx.telemetry is None:
        return
    try:
        await asyncio.to_thread(
            ctx.telemetry.log_audit,
            admin_user=get_admin_user(request),
            client_ip=get_client_ip(request),
            action=action,
            target=target,
            details=details,
        )
    except Exception:
        logger.debug("Audit log write failed for action=%s", action, exc_info=True)


# ----------------------------------------------------------------------
# Trusted Reverse Proxy, Auth Header & CSRF ASGI Middleware
# ----------------------------------------------------------------------

def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(raw.strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


def is_ip_trusted(client_ip: str | None, trusted_entries: tuple[str, ...]) -> bool:
    if not client_ip or not trusted_entries:
        return False
    addr = _parse_ip(client_ip)
    if addr is None:
        return False

    for entry in trusted_entries:
        item = entry.strip()
        if not item:
            continue
        if "/" in item:
            try:
                net = ipaddress.ip_network(item, strict=False)
                if addr in net:
                    return True
            except ValueError:
                continue
        else:
            trusted_addr = _parse_ip(item)
            if trusted_addr is not None and addr == trusted_addr:
                return True
    return False


def _extract_host_from_url(url_value: str) -> str:
    try:
        parsed = urlparse(url_value.strip())
        return (parsed.netloc or "").strip().lower()
    except ValueError:
        return ""


def _validate_csrf(headers: dict[str, str]) -> tuple[bool, str, str]:
    xrw = headers.get("x-requested-with", "").strip()
    if xrw.lower() != "xmlhttprequest":
        return False, "CSRF_HEADER_MISSING", "Missing required X-Requested-With: XMLHttpRequest header."

    expected_host = (
        headers.get("x-forwarded-host", "").split(",", 1)[0].strip().lower()
        or headers.get("host", "").strip().lower()
    )
    origin = headers.get("origin", "").strip()
    referer = headers.get("referer", "").strip()

    if not origin and not referer:
        return False, "CSRF_ORIGIN_MISSING", "Missing Origin or Referer header on state-changing request."

    source_host = _extract_host_from_url(origin) if origin else _extract_host_from_url(referer)
    if not source_host or (expected_host and source_host != expected_host):
        return (
            False,
            "CSRF_ORIGIN_MISMATCH",
            f"Origin host '{source_host or 'invalid'}' does not match target host '{expected_host}'.",
        )
    return True, "", ""


class TrustedProxyAuthMiddleware:
    """
    Pure ASGI middleware (compatible with future Stage 4 SSE streaming without buffering):
    1. Verifies client TCP peer IP against ADMIN_TRUSTED_PROXIES (fail-closed).
    2. Verifies Authelia/NPM auth header (ADMIN_AUTH_HEADER) and optional ADMIN_ALLOWED_USERS.
    3. Enforces CSRF checks (X-Requested-With + Origin/Referer match) on mutating HTTP methods.
    4. Attaches strict security headers (CSP, X-Frame-Options, nosniff, no-store) to all responses.
    """

    def __init__(self, app: Any, config_manager: ConfigManager) -> None:
        self.app = app
        self.config_manager = config_manager

    async def _send_forbidden(self, scope: dict[str, Any], send: Any, error_code: str, detail: str) -> None:
        path = str(scope.get("path") or "")
        body = json.dumps(
            {"ok": False, "error_code": error_code, "detail": detail},
            ensure_ascii=False,
        ).encode("utf-8")

        headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            *SECURITY_HEADERS,
        ]
        if not path.startswith("/api/"):
            # Keep JSON readable even on direct browser access for clear diagnostics
            pass

        await send({"type": "http.response.start", "status": 403, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        cfg: Config = self.config_manager.current
        client = scope.get("client")
        client_ip = client[0] if (isinstance(client, (tuple, list)) and client) else None

        if not is_ip_trusted(client_ip, cfg.admin_trusted_proxies):
            logger.warning(
                "Admin access denied from untrusted peer IP '%s' (path=%s).",
                client_ip,
                scope.get("path"),
            )
            await self._send_forbidden(
                scope,
                send,
                "UNTRUSTED_PROXY",
                "Direct access is forbidden. Connect through the trusted reverse proxy.",
            )
            return

        raw_headers = scope.get("headers") or []
        headers: dict[str, str] = {}
        for k, v in raw_headers:
            headers[k.decode("latin-1").lower()] = v.decode("latin-1")

        admin_user = "local-dev"
        if cfg.admin_auth_header:
            header_key = cfg.admin_auth_header.lower()
            user_val = headers.get(header_key, "").strip()
            if not user_val:
                logger.warning(
                    "Admin access denied: missing '%s' header from proxy %s.",
                    cfg.admin_auth_header,
                    client_ip,
                )
                await self._send_forbidden(
                    scope,
                    send,
                    "AUTH_HEADER_MISSING",
                    f"Required authentication header '{cfg.admin_auth_header}' is missing.",
                )
                return

            if cfg.admin_allowed_users and user_val not in cfg.admin_allowed_users:
                logger.warning("Admin access denied: user '%s' is not in ADMIN_ALLOWED_USERS.", user_val)
                await self._send_forbidden(
                    scope,
                    send,
                    "USER_NOT_ALLOWED",
                    f"User '{user_val}' is not authorized to access the admin panel.",
                )
                return
            admin_user = user_val

        method = str(scope.get("method") or "GET").upper()
        if method in _MUTATING_METHODS:
            ok, err_code, err_detail = _validate_csrf(headers)
            if not ok:
                logger.warning("Admin CSRF check failed (%s) for user '%s': %s", err_code, admin_user, err_detail)
                await self._send_forbidden(scope, send, err_code, err_detail)
                return

        state = scope.setdefault("state", {})
        state["admin_user"] = admin_user

        async def _send_with_security_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                existing = list(message.get("headers") or [])
                existing_keys = {k.lower() for k, _ in existing}
                for hk, hv in SECURITY_HEADERS:
                    if hk not in existing_keys:
                        existing.append((hk, hv))
                message = {**message, "headers": existing}
            await send(message)

        await self.app(scope, receive, _send_with_security_headers)


# ----------------------------------------------------------------------
# Request models & Stage 1 Admin App Factory
# ----------------------------------------------------------------------

class BotModeRequest(BaseModel):
    mode: str


async def _build_status_payload(ctx: AdminContext, admin_user: str) -> dict[str, Any]:
    bot_status = ctx.controller.get_status()
    cookies_summary = await ctx.cookie_pool.get_summary()
    disk_summary = await asyncio.to_thread(ctx.storage.get_disk_summary)
    pending_count = ctx.storage.get_pending_queue_count()
    active_count = ctx.controller.active_jobs_count

    system_live = ctx.telemetry.get_cached_live_snapshot() if ctx.telemetry is not None else None
    recent_errors = ctx.log_buffer.recent_warnings_or_errors(limit=5) if ctx.log_buffer is not None else []

    return {
        "ok": True,
        "bot": bot_status,
        "cookies": cookies_summary,
        "queue": {
            "pending_count": pending_count,
            "active_count": active_count,
            "active_encodes": ctx.controller.active_encodes_count,
        },
        "disk": disk_summary,
        "system": system_live,
        "recent_errors": recent_errors,
        "admin_user": admin_user,
        "restart_required": ctx.config_manager.restart_required,
        "pending_restart_keys": ctx.config_manager.pending_restart_keys,
        "service_uptime_sec": max(0, int(time.time() - ctx.service_started_at)),
        "version": ADMIN_VERSION,
    }


def create_admin_app(
    ctx: AdminContext,
    *,
    extra_routers: list[APIRouter] | None = None,
) -> FastAPI:
    app = FastAPI(title="x-discord-media-bot Admin", docs_url=None, redoc_url=None)
    app.state.ctx = ctx

    app.add_middleware(TrustedProxyAuthMiddleware, config_manager=ctx.config_manager)

    @app.exception_handler(AdminAPIError)
    async def _handle_admin_error(_request: Request, exc: AdminAPIError) -> JSONResponse:
        return api_error_response(exc.status_code, exc.error_code, exc.detail, **exc.extra)

    @app.exception_handler(BotControllerError)
    async def _handle_controller_error(_request: Request, exc: BotControllerError) -> JSONResponse:
        return api_error_response(exc.status_code, exc.error_code, exc.detail)

    @app.exception_handler(ConfigValidationError)
    async def _handle_config_error(_request: Request, exc: ConfigValidationError) -> JSONResponse:
        extra = {"field": exc.field} if exc.field else {}
        return api_error_response(400, exc.error_code, exc.detail, **extra)

    @app.exception_handler(CookieManagementError)
    async def _handle_cookie_error(_request: Request, exc: CookieManagementError) -> JSONResponse:
        return api_error_response(exc.status_code, exc.error_code, exc.detail)

    @app.exception_handler(HTTPException)
    async def _handle_http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        code = f"HTTP_{exc.status_code}"
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return api_error_response(exc.status_code, code, detail)

    admin_web_dir = ctx.config_manager.current.web_dir / "admin"
    if admin_web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(admin_web_dir)), name="admin-static")

    @app.get("/", include_in_schema=False)
    async def admin_index() -> FileResponse:
        index_path = admin_web_dir / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=500, detail="Admin UI files are missing (web/admin/index.html).")
        return FileResponse(path=str(index_path), media_type="text/html; charset=utf-8")

    @app.get("/api/status")
    async def api_status(request: Request) -> JSONResponse:
        payload = await _build_status_payload(ctx, get_admin_user(request))
        return JSONResponse(payload)

    @app.post("/api/bot/mode")
    async def api_set_bot_mode(request: Request, body: BotModeRequest) -> JSONResponse:
        admin_user = get_admin_user(request)
        prev_mode = ctx.controller.mode.value
        await ctx.controller.set_mode(body.mode, updated_by=admin_user)
        await record_audit(
            request,
            "bot.mode",
            target=ctx.controller.mode.value,
            details={"from": prev_mode, "to": ctx.controller.mode.value},
        )
        payload = await _build_status_payload(ctx, admin_user)
        return JSONResponse(payload)

    @app.post("/api/service/restart")
    async def api_restart_service(request: Request) -> JSONResponse:
        admin_user = get_admin_user(request)
        logger.warning("Service restart requested via Admin Panel by '%s'.", admin_user)
        await record_audit(request, "service.restart", target="x-discord-bot")
        loop = asyncio.get_running_loop()
        loop.call_later(0.35, ctx.request_restart)
        return JSONResponse(
            status_code=202,
            content={"ok": True, "restarting": True, "requested_by": admin_user},
        )

    from app.admin_stage2 import create_stage2_router
    from app.admin_stage3 import create_stage3_router
    from app.admin_stage4 import create_stage4_router

    app.include_router(create_stage2_router())
    app.include_router(create_stage3_router())
    app.include_router(create_stage4_router())

    if extra_routers:
        for router in extra_routers:
            app.include_router(router)

    return app
