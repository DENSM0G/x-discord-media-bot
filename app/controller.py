from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import discord

from app.config import Config
from app.config_manager import ConfigManager
from app.cookies import CookiePool
from app.storage import DeletedPostNotice, StorageManager

if TYPE_CHECKING:
    from app.bot import XMediaBot
    from app.telemetry import TelemetryManager

logger = logging.getLogger(__name__)


class BotMode(str, Enum):
    RUNNING = "RUNNING"
    PAUSED_QUEUE = "PAUSED_QUEUE"
    PAUSED_IGNORE = "PAUSED_IGNORE"
    STOPPED = "STOPPED"


class BotControllerError(RuntimeError):
    """Domain error raised by BotController with a machine-readable error_code."""

    def __init__(self, error_code: str, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail
        self.status_code = status_code


class BotController:
    """
    Manages the independent lifecycle of XMediaBot (start/stop/reload/4 modes)
    decoupled from the public and admin uvicorn web servers, persisting mode state
    in data/admin_state.json.
    """

    def __init__(
        self,
        config_manager: ConfigManager,
        storage: StorageManager,
        cookie_pool: CookiePool,
        *,
        cdn_session: aiohttp.ClientSession,
        cdn_http_proxy: str | None,
        telemetry: TelemetryManager | None = None,
    ) -> None:
        self.config_manager = config_manager
        self.storage = storage
        self.cookie_pool = cookie_pool
        self._cdn_session = cdn_session
        self._cdn_http_proxy = cdn_http_proxy
        self._telemetry = telemetry

        self.state_file: Path = self.config_manager.current.data_dir / "admin_state.json"
        self._lifecycle_lock = asyncio.Lock()

        self._mode: BotMode = BotMode.RUNNING
        self._bot: XMediaBot | None = None
        self._bot_task: asyncio.Task[None] | None = None
        self._intentional_stop: bool = False
        self._last_error: str | None = None
        self._bot_started_at: float | None = None
        self._state_updated_at: int = int(time.time())
        self._state_updated_by: str = "system"

    # ------------------------------------------------------------------
    # Properties & read-only accessors (for API and Stages 2–4)
    # ------------------------------------------------------------------

    @property
    def mode(self) -> BotMode:
        return self._mode

    @property
    def bot(self) -> XMediaBot | None:
        return self._bot

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def is_connected(self) -> bool:
        bot = self._bot
        return bool(bot is not None and not bot.is_closed() and bot.is_ready())

    @property
    def active_jobs_count(self) -> int:
        bot = self._bot
        return bot.active_jobs_count if bot is not None else 0

    @property
    def active_encodes_count(self) -> int:
        bot = self._bot
        return bot.active_encodes_count if bot is not None else 0

    def get_active_jobs(self) -> list[dict[str, Any]]:
        bot = self._bot
        return bot.get_active_jobs() if bot is not None else []

    def get_status(self) -> dict[str, Any]:
        bot = self._bot
        connected = bool(bot is not None and not bot.is_closed() and bot.is_ready())
        connecting = bool(
            bot is not None
            and not bot.is_closed()
            and not bot.is_ready()
            and self._bot_task is not None
            and not self._bot_task.done()
        )

        bot_user: str | None = None
        bot_user_id: int | None = None
        latency_ms: int | None = None
        guilds_count: int = 0

        if bot is not None and not bot.is_closed():
            if bot.user is not None:
                bot_user = str(bot.user)
                bot_user_id = int(bot.user.id)
            raw_lat = getattr(bot, "latency", None)
            if isinstance(raw_lat, (int, float)) and raw_lat == raw_lat and raw_lat >= 0:
                latency_ms = int(round(raw_lat * 1000.0))
            guilds_count = len(getattr(bot, "guilds", []) or [])

        uptime_sec: int | None = None
        if self._bot_started_at is not None and (connected or connecting):
            uptime_sec = max(0, int(time.time() - self._bot_started_at))

        return {
            "mode": self._mode.value,
            "connected": connected,
            "connecting": connecting,
            "bot_user": bot_user,
            "bot_user_id": bot_user_id,
            "latency_ms": latency_ms,
            "guilds_count": guilds_count,
            "last_error": self._last_error,
            "uptime_sec": uptime_sec,
            "token_configured": self.config_manager.current.has_valid_discord_token,
            "state_updated_at_ts": self._state_updated_at,
            "state_updated_by": self._state_updated_by,
        }

    # ------------------------------------------------------------------
    # State persistence (data/admin_state.json)
    # ------------------------------------------------------------------

    def _load_persisted_state(self) -> BotMode:
        if not self.state_file.is_file():
            return BotMode.RUNNING
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_mode = str(data.get("mode") or "RUNNING").strip().upper()
                self._state_updated_at = int(data.get("updated_at_ts") or int(time.time()))
                self._state_updated_by = str(data.get("updated_by") or "system")
                return BotMode(raw_mode)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read %s (%s) — defaulting bot mode to RUNNING.", self.state_file, exc)
        return BotMode.RUNNING

    def _persist_state(self, mode: BotMode, updated_by: str = "system") -> None:
        now_ts = int(time.time())
        self._state_updated_at = now_ts
        self._state_updated_by = updated_by
        payload = {
            "version": 1,
            "mode": mode.value,
            "updated_at_ts": now_ts,
            "updated_by": updated_by,
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_file.with_suffix(".json.tmp")
            with tmp_path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.state_file)
        except OSError as exc:
            logger.warning("Could not persist admin state to %s: %s", self.state_file, exc)

    # ------------------------------------------------------------------
    # Bot factory & lifecycle internals
    # ------------------------------------------------------------------

    def _build_bot(self, cfg: Config) -> XMediaBot:
        from app.bot import XMediaBot

        connector: Any | None = None
        http_proxy: str | None = None

        if cfg.proxy_url:
            if cfg.proxy_url.lower().startswith(("socks4://", "socks5://", "socks5h://")):
                from aiohttp_socks import ProxyConnector

                normalized = cfg.proxy_url.replace("socks5h://", "socks5://", 1)
                connector = ProxyConnector.from_url(normalized, rdns=True)
                logger.info("Discord client using SOCKS proxy: %s", cfg.proxy_url)
            else:
                http_proxy = cfg.proxy_url
                logger.info("Discord client using HTTP proxy: %s", cfg.proxy_url)

        return XMediaBot(
            config=cfg,
            storage=self.storage,
            cookie_pool=self.cookie_pool,
            config_manager=self.config_manager,
            get_mode=lambda: self._mode,
            telemetry=self._telemetry,
            connector=connector,
            proxy=http_proxy,
            cdn_session=self._cdn_session,
            cdn_http_proxy=self._cdn_http_proxy,
        )

    async def _run_bot_task(self, bot: XMediaBot, token: str) -> None:
        try:
            await bot.start(token)
        except discord.LoginFailure as exc:
            logger.error("Discord LoginFailure: %s — switching controller to STOPPED.", exc)
            self._last_error = f"Discord login failed: {exc}"
            self._mode = BotMode.STOPPED
            self._persist_state(BotMode.STOPPED, updated_by="system:login_failure")
        except discord.PrivilegedIntentsRequired as exc:
            logger.error("Discord PrivilegedIntentsRequired: %s — switching controller to STOPPED.", exc)
            self._last_error = f"Missing Discord privileged intents: {exc}"
            self._mode = BotMode.STOPPED
            self._persist_state(BotMode.STOPPED, updated_by="system:intents_error")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._intentional_stop:
                logger.exception("Discord bot stopped unexpectedly: %s", exc)
                self._last_error = f"Discord client error: {exc}"
                self._mode = BotMode.STOPPED
        finally:
            if not bot.is_closed():
                try:
                    await bot.close()
                except Exception:
                    pass
            if self._bot is bot:
                self._bot = None
                self._bot_started_at = None

    async def _start_bot_locked(self) -> None:
        cfg = self.config_manager.current
        if not cfg.has_valid_discord_token:
            raise BotControllerError(
                "DISCORD_TOKEN_MISSING",
                "DISCORD_TOKEN is missing or set to placeholder in .env.",
                status_code=400,
            )

        if self._bot is not None and not self._bot.is_closed() and self._bot_task and not self._bot_task.done():
            return

        self._intentional_stop = False
        self._last_error = None
        bot = self._build_bot(cfg)
        self._bot = bot
        self._bot_started_at = time.time()
        self._bot_task = asyncio.create_task(
            self._run_bot_task(bot, cfg.discord_token),
            name="discord-bot",
        )
        logger.info("BotController started Discord client task (mode=%s).", self._mode.value)

    async def _stop_bot_locked(self, timeout: float = 15.0) -> None:
        self._intentional_stop = True
        bot = self._bot
        task = self._bot_task

        if bot is not None and not bot.is_closed():
            try:
                await bot.close()
            except Exception as exc:
                logger.warning("Error closing Discord bot: %s", exc)

        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for Discord bot task to stop; cancelling.")
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        self._bot = None
        self._bot_task = None
        self._bot_started_at = None

    # ------------------------------------------------------------------
    # Public control operations
    # ------------------------------------------------------------------

    async def start_initial(self) -> None:
        """Restores persisted mode from admin_state.json and launches Discord client if online."""
        async with self._lifecycle_lock:
            persisted_mode = self._load_persisted_state()
            self._mode = persisted_mode
            if not self.state_file.is_file():
                self._persist_state(self._mode, updated_by="system")

            if self._mode == BotMode.STOPPED:
                logger.info("BotController restored persisted mode=STOPPED; Discord client stays offline.")
                return

            if not self.config_manager.current.has_valid_discord_token:
                self._last_error = "DISCORD_TOKEN is missing or not configured in .env."
                self._mode = BotMode.STOPPED
                logger.warning(
                    "DISCORD_TOKEN is not configured — keeping Discord client STOPPED; "
                    "configure a valid token in Admin Panel or .env."
                )
                return

            await self._start_bot_locked()

    async def set_mode(self, new_mode: BotMode | str, *, updated_by: str = "admin") -> dict[str, Any]:
        """Transitions bot between RUNNING, PAUSED_QUEUE, PAUSED_IGNORE, and STOPPED."""
        try:
            target = new_mode if isinstance(new_mode, BotMode) else BotMode(str(new_mode).strip().upper())
        except ValueError as exc:
            raise BotControllerError(
                "INVALID_BOT_MODE",
                f"Unsupported bot mode: {new_mode}. Allowed: RUNNING, PAUSED_QUEUE, PAUSED_IGNORE, STOPPED.",
                status_code=400,
            ) from exc

        async with self._lifecycle_lock:
            prev_mode = self._mode

            if target == BotMode.STOPPED:
                self._mode = BotMode.STOPPED
                self._persist_state(BotMode.STOPPED, updated_by=updated_by)
                await self._stop_bot_locked()
                logger.info("Bot mode changed: %s -> STOPPED (by %s)", prev_mode.value, updated_by)
                return self.get_status()

            # Target is an online mode (RUNNING / PAUSED_QUEUE / PAUSED_IGNORE)
            if not self.config_manager.current.has_valid_discord_token:
                raise BotControllerError(
                    "DISCORD_TOKEN_MISSING",
                    "Cannot start Discord bot: DISCORD_TOKEN is not configured.",
                    status_code=400,
                )

            self._mode = target
            self._last_error = None
            self._persist_state(target, updated_by=updated_by)

            bot_running = (
                self._bot is not None
                and not self._bot.is_closed()
                and self._bot_task is not None
                and not self._bot_task.done()
            )
            if not bot_running:
                await self._start_bot_locked()
            elif self._bot is not None:
                await self._bot.on_mode_changed(target)

            logger.info("Bot mode changed: %s -> %s (by %s)", prev_mode.value, target.value, updated_by)
            return self.get_status()

    async def reload_bot(
        self,
        *,
        updated_by: str = "admin",
        start_if_stopped: bool = False,
    ) -> dict[str, Any]:
        """
        Cleanly reconnects XMediaBot using the latest ConfigManager values
        (used by Stage 2 after updating DISCORD_TOKEN without restarting uvicorn).
        """
        async with self._lifecycle_lock:
            await self._stop_bot_locked()
            if self._mode == BotMode.STOPPED:
                if not start_if_stopped:
                    return self.get_status()
                self._mode = BotMode.RUNNING
                self._persist_state(self._mode, updated_by=updated_by)

            await self._start_bot_locked()
            logger.info("BotController reloaded Discord client (mode=%s, by %s).", self._mode.value, updated_by)
            return self.get_status()

    def on_config_updated(self, new_config: Config, changed_keys: set[str]) -> None:
        """Hot-reloads concurrency semaphores on the active XMediaBot instance."""
        bot = self._bot
        if bot is not None and not bot.is_closed():
            bot.apply_config_update(new_config, changed_keys)

    async def apply_deleted_notices(self, notices: list[DeletedPostNotice]) -> dict[str, Any]:
        """Applies FIFO/admin deletion markers in Discord immediately or queues until reconnect."""
        if not notices:
            return {"applied": True, "queued_for_reconnect": False}
        bot = self._bot
        if bot is not None and not bot.is_closed() and bot.is_ready():
            await bot.apply_deleted_notices(notices)
            return {"applied": True, "queued_for_reconnect": False}
        self.storage.pending_discord_notices.extend(notices)
        return {"applied": False, "queued_for_reconnect": True}

    async def retract_post_messages(self, meta: dict[str, Any]) -> dict[str, Any]:
        """Deletes Discord messages for a post when the bot client is connected."""
        bot = self._bot
        if bot is not None and not bot.is_closed() and bot.is_ready():
            res = await bot.retract_post_messages(meta)
            return {"bot_online": True, **res}
        return {"bot_online": False, "deleted_messages": 0, "failed_messages": 0}

    async def shutdown(self) -> None:
        """Gracefully disconnects Discord client on service exit without altering persisted mode."""
        async with self._lifecycle_lock:
            await self._stop_bot_locked()
