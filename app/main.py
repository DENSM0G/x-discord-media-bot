from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import time
from pathlib import Path

import uvicorn

from app.admin_web import AdminContext, create_admin_app
from app.config import Config
from app.config_manager import ConfigManager
from app.controller import BotController
from app.cookies import CookiePool
from app.extractor import create_cdn_session
from app.storage import StorageManager
from app.telemetry import LogRingBufferHandler, TelemetryManager
from app.web import create_web_app


def _setup_logging() -> LogRingBufferHandler:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("discord.gateway").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    ring_handler = LogRingBufferHandler()
    logging.getLogger().addHandler(ring_handler)
    return ring_handler


def _unescape_mount_path(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _detect_mount_fstype(target_path: Path) -> tuple[str, str] | None:
    """Finds the most specific mountpoint and filesystem type for target_path from /proc/mounts."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.is_file():
        return None

    try:
        resolved = target_path.resolve()
    except OSError:
        resolved = target_path

    best_match: tuple[int, str, str] | None = None
    try:
        with mounts_file.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point = _unescape_mount_path(parts[1])
                fstype = parts[2]
                mp_path = Path(mount_point)
                if resolved == mp_path or resolved.is_relative_to(mp_path):
                    score = len(mount_point)
                    if best_match is None or score > best_match[0]:
                        best_match = (score, mount_point, fstype)
    except OSError:
        return None

    if best_match is None:
        return None
    return best_match[1], best_match[2]


def _check_temp_dir_filesystem(temp_dir: Path, data_dir: Path, logger: logging.Logger) -> None:
    try:
        if temp_dir.resolve().is_relative_to(data_dir.resolve()):
            logger.warning(
                "TEMP_DIR (%s) is inside DATA_DIR (%s) — StorageManager audit/FIFO cleanup may remove it! "
                "Set TEMP_DIR=./tmp in .env.",
                temp_dir,
                data_dir,
            )
    except OSError:
        pass

    mount_info = _detect_mount_fstype(temp_dir)
    if mount_info is not None:
        mount_point, fstype = mount_info
        if fstype.lower() in {"tmpfs", "ramfs"}:
            logger.warning(
                "TEMP_DIR (%s) is mounted on %s (%s), which uses RAM! "
                "Switch TEMP_DIR=./tmp (disk-backed directory outside data/) in .env to prevent RAM exhaustion.",
                temp_dir,
                fstype,
                mount_point,
            )


async def _run_services(log_buffer: LogRingBufferHandler) -> None:
    logger = logging.getLogger("app.main")
    service_started_at = time.time()

    config_manager = ConfigManager(require_token=False)
    config = config_manager.current

    if not config.admin_enabled and not config.has_valid_discord_token:
        raise ValueError("DISCORD_TOKEN is missing or left as placeholder in .env (and ADMIN_ENABLED=0)")

    # Clean up leftover temp files from any previous crashed run
    if config.temp_dir.exists():
        shutil.rmtree(config.temp_dir, ignore_errors=True)
    config.temp_dir.mkdir(parents=True, exist_ok=True)
    _check_temp_dir_filesystem(config.temp_dir, config.data_dir, logger)

    storage = StorageManager(
        data_dir=config.data_dir,
        min_free_space_bytes=config.min_free_space_bytes,
    )
    storage.audit_and_rebuild_index()

    cookie_pool = CookiePool(
        cookies_dir=config.cookies_dir,
        cooldown_sec=config.cookie_cooldown_sec,
        allow_anonymous_fallback=config.allow_anonymous_fallback,
        legacy_cookies_file=config.legacy_cookies_file,
    )
    cookie_pool.initialize()

    cdn_session, cdn_http_proxy = create_cdn_session(config)

    telemetry = TelemetryManager(data_dir=config.data_dir)

    controller = BotController(
        config_manager=config_manager,
        storage=storage,
        cookie_pool=cookie_pool,
        cdn_session=cdn_session,
        cdn_http_proxy=cdn_http_proxy,
        telemetry=telemetry,
    )

    def _on_config_changed(new_cfg: Config, changed_keys: set[str]) -> None:
        if "MIN_FREE_SPACE_GB" in changed_keys:
            storage.update_min_free_space(new_cfg.min_free_space_bytes)
        if changed_keys & {"COOKIE_COOLDOWN_SEC", "ALLOW_ANONYMOUS_FALLBACK"}:
            cookie_pool.update_settings(
                cooldown_sec=new_cfg.cookie_cooldown_sec,
                allow_anonymous_fallback=new_cfg.allow_anonymous_fallback,
            )
        controller.on_config_updated(new_cfg, changed_keys)

    config_manager.subscribe(_on_config_changed)

    restart_event = asyncio.Event()

    def _request_restart() -> None:
        if not restart_event.is_set():
            logger.info("Initiating graceful shutdown for systemd restart...")
            restart_event.set()

    # Public Gallery Server (WEB_PORT — zero admin routes)
    public_app = create_web_app(config=config, storage=storage, config_manager=config_manager)
    public_server = uvicorn.Server(
        uvicorn.Config(
            app=public_app,
            host=config.web_host,
            port=config.web_port,
            log_level="info",
            access_log=False,
        )
    )

    servers: list[uvicorn.Server] = [public_server]
    tasks: set[asyncio.Task[object]] = {
        asyncio.create_task(public_server.serve(), name="uvicorn-public"),
        asyncio.create_task(restart_event.wait(), name="restart-signal"),
    }

    # Admin Web Panel Server (ADMIN_PORT — isolated behind NPM + Authelia)
    if config.admin_enabled:
        admin_ctx = AdminContext(
            config_manager=config_manager,
            storage=storage,
            cookie_pool=cookie_pool,
            controller=controller,
            request_restart=_request_restart,
            service_started_at=service_started_at,
            telemetry=telemetry,
            log_buffer=log_buffer,
        )
        admin_app = create_admin_app(admin_ctx)
        admin_server = uvicorn.Server(
            uvicorn.Config(
                app=admin_app,
                host=config.admin_host,
                port=config.admin_port,
                log_level="info",
                access_log=False,
            )
        )
        servers.append(admin_server)
        tasks.add(asyncio.create_task(admin_server.serve(), name="uvicorn-admin"))

    await controller.start_initial()
    telemetry.start_collector(storage=storage, cookie_pool=cookie_pool, controller=controller)

    logger.info(
        "Starting services (public=%s:%d, admin=%s, bot_mode=%s, codec=%s, preset=%s, view=%s, "
        "max_jobs=%d, max_encodes=%d, min_ram=%dMB, temp_dir=%s)...",
        config.web_host,
        config.web_port,
        f"{config.admin_host}:{config.admin_port}" if config.admin_enabled else "disabled",
        controller.mode.value,
        config.video_codec,
        config.video_preset,
        config.default_view_mode,
        config.max_concurrent_jobs,
        config.max_concurrent_encodes,
        config.min_free_ram_mb,
        config.temp_dir,
    )

    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                logger.error("Service task '%s' crashed: %s", task.get_name(), exc)

        for srv in servers:
            srv.should_exit = True
        await controller.shutdown()

        for task in pending:
            if task.get_name() == "restart-signal":
                task.cancel()
                continue
            try:
                await asyncio.wait_for(task, timeout=10.0)
            except asyncio.TimeoutError:
                task.cancel()
            except asyncio.CancelledError:
                pass
    except asyncio.CancelledError:
        for srv in servers:
            srv.should_exit = True
        await controller.shutdown()
        raise
    finally:
        await telemetry.stop_collector()
        telemetry.close()
        if not cdn_session.closed:
            await cdn_session.close()


def main() -> None:
    log_buffer = _setup_logging()
    try:
        asyncio.run(_run_services(log_buffer))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
