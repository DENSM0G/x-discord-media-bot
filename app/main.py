from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from pathlib import Path

import aiohttp
import uvicorn

from app.bot import XMediaBot
from app.config import Config, load_config
from app.cookies import CookiePool
from app.extractor import create_cdn_session
from app.storage import StorageManager
from app.web import create_web_app


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("discord.gateway").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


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


def _create_discord_bot(
    config: Config,
    storage: StorageManager,
    cookie_pool: CookiePool,
    *,
    cdn_session: aiohttp.ClientSession,
    cdn_http_proxy: str | None,
) -> XMediaBot:
    connector = None
    http_proxy: str | None = None

    if config.proxy_url:
        if config.proxy_url.lower().startswith(("socks4://", "socks5://", "socks5h://")):
            from aiohttp_socks import ProxyConnector

            # Use rdns=True so DNS queries for Discord also tunnel through SOCKS5/Xray
            normalized = config.proxy_url.replace("socks5h://", "socks5://", 1)
            connector = ProxyConnector.from_url(normalized, rdns=True)
            logging.getLogger(__name__).info("Discord client using SOCKS proxy: %s", config.proxy_url)
        else:
            http_proxy = config.proxy_url
            logging.getLogger(__name__).info("Discord client using HTTP proxy: %s", config.proxy_url)

    return XMediaBot(
        config=config,
        storage=storage,
        cookie_pool=cookie_pool,
        connector=connector,
        proxy=http_proxy,
        cdn_session=cdn_session,
        cdn_http_proxy=cdn_http_proxy,
    )


async def _run_services() -> None:
    logger = logging.getLogger("app.main")
    config = load_config()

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

    web_app = create_web_app(config=config, storage=storage)
    uvicorn_config = uvicorn.Config(
        app=web_app,
        host=config.web_host,
        port=config.web_port,
        log_level="info",
        access_log=False,
    )
    web_server = uvicorn.Server(uvicorn_config)

    bot = _create_discord_bot(
        config,
        storage,
        cookie_pool,
        cdn_session=cdn_session,
        cdn_http_proxy=cdn_http_proxy,
    )

    async def _run_bot() -> None:
        try:
            await bot.start(config.discord_token)
        finally:
            if not bot.is_closed():
                await bot.close()

    logger.info(
        "Starting services (web=%s:%d, codec=%s, preset=%s, view=%s, max_jobs=%d, max_encodes=%d, min_ram=%dMB, temp_dir=%s)...",
        config.web_host,
        config.web_port,
        config.video_codec,
        config.video_preset,
        config.default_view_mode,
        config.max_concurrent_jobs,
        config.max_concurrent_encodes,
        config.min_free_ram_mb,
        config.temp_dir,
    )

    web_task = asyncio.create_task(web_server.serve(), name="uvicorn")
    bot_task = asyncio.create_task(_run_bot(), name="discord-bot")

    try:
        done, pending = await asyncio.wait(
            {web_task, bot_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            exc = task.exception()
            if exc is not None:
                logger.error("Service '%s' crashed: %s", task.get_name(), exc)
        web_server.should_exit = True
        if not bot.is_closed():
            await bot.close()
        for task in pending:
            try:
                await asyncio.wait_for(task, timeout=10.0)
            except asyncio.TimeoutError:
                task.cancel()
    except asyncio.CancelledError:
        web_server.should_exit = True
        if not bot.is_closed():
            await bot.close()
        raise
    finally:
        if not cdn_session.closed:
            await cdn_session.close()


def main() -> None:
    _setup_logging()
    try:
        asyncio.run(_run_services())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()