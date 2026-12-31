from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import (
    SUPPORTED_VIDEO_CODECS,
    VALID_VIEW_MODES,
    Config,
    is_discord_token_configured,
    load_config,
    mask_secret,
)

logger = logging.getLogger(__name__)

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_VALID_X265_PRESETS: tuple[str, ...] = (
    "ultrafast", "superfast", "veryfast", "faster",
    "fast", "medium", "slow", "slower", "veryslow",
)


class ConfigValidationError(ValueError):
    """Raised when a configuration update contains invalid keys or values."""

    def __init__(self, error_code: str, detail: str, field: str | None = None) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail
        self.field = field


@dataclass(frozen=True)
class ConfigKeyMeta:
    env_key: str
    attr_name: str
    value_type: str  # "str" | "int" | "float" | "bool" | "csv" | "secret"
    hot_reloadable: bool
    requires_restart: bool
    secret: bool = False
    min_val: float | None = None
    max_val: float | None = None
    choices: tuple[str, ...] | None = None
    allow_empty: bool = False


@dataclass(frozen=True)
class ConfigUpdateResult:
    config: Config
    changed_keys: frozenset[str]
    restart_required: bool
    pending_restart_keys: tuple[str, ...]


CONFIG_SCHEMA: dict[str, ConfigKeyMeta] = {
    # Secret (handled via dedicated token endpoint + BotController.reload_bot())
    "DISCORD_TOKEN": ConfigKeyMeta("DISCORD_TOKEN", "discord_token", "secret", False, False, secret=True),

    # Hot-reloadable runtime settings
    "PUBLIC_BASE_URL": ConfigKeyMeta("PUBLIC_BASE_URL", "public_base_url", "str", True, False),
    "COOKIE_COOLDOWN_SEC": ConfigKeyMeta("COOKIE_COOLDOWN_SEC", "cookie_cooldown_sec", "int", True, False, min_val=1, max_val=86400),
    "ALLOW_ANONYMOUS_FALLBACK": ConfigKeyMeta("ALLOW_ANONYMOUS_FALLBACK", "allow_anonymous_fallback", "bool", True, False),
    "COOKIE_TEST_URL": ConfigKeyMeta("COOKIE_TEST_URL", "cookie_test_url", "str", True, False, allow_empty=True),
    "MIN_FREE_SPACE_GB": ConfigKeyMeta("MIN_FREE_SPACE_GB", "min_free_space_gb", "float", True, False, min_val=0.0, max_val=10000.0),
    "MIN_FREE_RAM_MB": ConfigKeyMeta("MIN_FREE_RAM_MB", "min_free_ram_mb", "int", True, False, min_val=0, max_val=65536),
    "MAX_CONCURRENT_JOBS": ConfigKeyMeta("MAX_CONCURRENT_JOBS", "max_concurrent_jobs", "int", True, False, min_val=1, max_val=32),
    "MAX_CONCURRENT_ENCODES": ConfigKeyMeta("MAX_CONCURRENT_ENCODES", "max_concurrent_encodes", "int", True, False, min_val=1, max_val=16),
    "MAX_COMMENT_LENGTH": ConfigKeyMeta("MAX_COMMENT_LENGTH", "max_comment_length", "int", True, False, min_val=0, max_val=2000),
    "DEFAULT_VIEW_MODE": ConfigKeyMeta("DEFAULT_VIEW_MODE", "default_view_mode", "str", True, False, choices=VALID_VIEW_MODES),
    "VIDEO_CODEC": ConfigKeyMeta("VIDEO_CODEC", "video_codec", "str", True, False, choices=SUPPORTED_VIDEO_CODECS),
    "VIDEO_PRESET": ConfigKeyMeta("VIDEO_PRESET", "video_preset", "str", True, False),
    "PREVIEW_FORMAT": ConfigKeyMeta("PREVIEW_FORMAT", "preview_format", "str", True, False, choices=("webp",)),
    "PREVIEW_QUALITY": ConfigKeyMeta("PREVIEW_QUALITY", "preview_quality", "int", True, False, min_val=1, max_val=100),
    "DELETE_ORIGINAL_MESSAGE": ConfigKeyMeta("DELETE_ORIGINAL_MESSAGE", "delete_original_message", "bool", True, False),
    "ADD_DELETE_REACTION": ConfigKeyMeta("ADD_DELETE_REACTION", "add_delete_reaction", "bool", True, False),
    "ADD_LIKE_REACTION": ConfigKeyMeta("ADD_LIKE_REACTION", "add_like_reaction", "bool", True, False),
    "DELETE_FILES_ON_RETRACT": ConfigKeyMeta("DELETE_FILES_ON_RETRACT", "delete_files_on_retract", "bool", True, False),
    "BOT_IGNORE_NOTICE_TEXT": ConfigKeyMeta("BOT_IGNORE_NOTICE_TEXT", "bot_ignore_notice_text", "str", True, False),

    # Restart-required network / storage / security parameters
    "PROXY_URL": ConfigKeyMeta("PROXY_URL", "proxy_url", "str", False, True, allow_empty=True),
    "WEB_HOST": ConfigKeyMeta("WEB_HOST", "web_host", "str", False, True),
    "WEB_PORT": ConfigKeyMeta("WEB_PORT", "web_port", "int", False, True, min_val=1, max_val=65535),
    "DATA_DIR": ConfigKeyMeta("DATA_DIR", "data_dir", "str", False, True),
    "TEMP_DIR": ConfigKeyMeta("TEMP_DIR", "temp_dir", "str", False, True),
    "COOKIES_DIR": ConfigKeyMeta("COOKIES_DIR", "cookies_dir", "str", False, True),
    "ADMIN_ENABLED": ConfigKeyMeta("ADMIN_ENABLED", "admin_enabled", "bool", False, True),
    "ADMIN_HOST": ConfigKeyMeta("ADMIN_HOST", "admin_host", "str", False, True),
    "ADMIN_PORT": ConfigKeyMeta("ADMIN_PORT", "admin_port", "int", False, True, min_val=1, max_val=65535),
    "ADMIN_TRUSTED_PROXIES": ConfigKeyMeta("ADMIN_TRUSTED_PROXIES", "admin_trusted_proxies", "csv", False, True, allow_empty=True),
    "ADMIN_AUTH_HEADER": ConfigKeyMeta("ADMIN_AUTH_HEADER", "admin_auth_header", "str", False, True, allow_empty=True),
    "ADMIN_ALLOWED_USERS": ConfigKeyMeta("ADMIN_ALLOWED_USERS", "admin_allowed_users", "csv", False, True, allow_empty=True),
}

HOT_RELOAD_KEYS: frozenset[str] = frozenset(
    k for k, meta in CONFIG_SCHEMA.items() if meta.hot_reloadable
)
RESTART_REQUIRED_KEYS: frozenset[str] = frozenset(
    k for k, meta in CONFIG_SCHEMA.items() if meta.requires_restart
)
SECRET_KEYS: frozenset[str] = frozenset(
    k for k, meta in CONFIG_SCHEMA.items() if meta.secret
)


class ResizableSemaphore:
    """
    Asyncio semaphore whose concurrency limit can be changed dynamically at runtime.
    Increasing the limit wakes queued waiters immediately; decreasing it allows
    currently running holders to finish gracefully before enforcing the lower cap.
    """

    def __init__(self, value: int = 1) -> None:
        if value < 1:
            raise ValueError("ResizableSemaphore initial value must be >= 1")
        self._limit: int = int(value)
        self._in_use: int = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        return self._in_use

    def _wake_up_next(self) -> None:
        while self._in_use < self._limit and self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                self._in_use += 1
                fut.set_result(None)

    def set_limit(self, new_limit: int) -> None:
        self._limit = max(1, int(new_limit))
        self._wake_up_next()

    async def acquire(self) -> bool:
        if self._in_use < self._limit and not self._waiters:
            self._in_use += 1
            return True

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append(fut)
        try:
            await fut
            return True
        except BaseException:
            if fut.done() and not fut.cancelled():
                self._in_use = max(0, self._in_use - 1)
                self._wake_up_next()
            else:
                try:
                    self._waiters.remove(fut)
                except ValueError:
                    pass
            raise

    def release(self) -> None:
        self._in_use = max(0, self._in_use - 1)
        self._wake_up_next()

    async def __aenter__(self) -> ResizableSemaphore:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _format_env_value(value: str) -> str:
    """Formats a value safely for both python-dotenv and systemd EnvironmentFile."""
    if value == "":
        return ""
    needs_quotes = any(ch in value for ch in (" ", "\t", "#", '"', "'", "$")) or value != value.strip()
    if not needs_quotes:
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _update_env_text(existing_text: str, updates: dict[str, str]) -> str:
    """Updates key=value entries in .env text while preserving comments and layout."""
    lines = existing_text.splitlines()
    remaining = dict(updates)
    out_lines: list[str] = []

    for line in lines:
        match = _ENV_LINE_RE.match(line)
        if match:
            key = match.group(1)
            if key in remaining:
                formatted = _format_env_value(remaining.pop(key))
                out_lines.append(f"{key}={formatted}")
                continue
        out_lines.append(line)

    if remaining:
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        for key, val in remaining.items():
            out_lines.append(f"{key}={_format_env_value(val)}")

    return "\n".join(out_lines) + "\n"


def _validate_video_preset(codec: str, raw_preset: str) -> str:
    preset = raw_preset.strip().lower()
    if codec == "libsvtav1":
        if not preset.isdigit() or not (0 <= int(preset) <= 13):
            raise ConfigValidationError(
                "INVALID_CONFIG_VALUE",
                "VIDEO_PRESET for libsvtav1 must be an integer between 0 and 13.",
                field="VIDEO_PRESET",
            )
        return str(int(preset))

    if codec == "libvpx-vp9":
        if not preset.isdigit() or not (0 <= int(preset) <= 5):
            raise ConfigValidationError(
                "INVALID_CONFIG_VALUE",
                "VIDEO_PRESET for libvpx-vp9 must be an integer between 0 and 5.",
                field="VIDEO_PRESET",
            )
        return str(int(preset))

    if codec == "libx265":
        if preset not in _VALID_X265_PRESETS:
            raise ConfigValidationError(
                "INVALID_CONFIG_VALUE",
                f"VIDEO_PRESET for libx265 must be one of: {', '.join(_VALID_X265_PRESETS)}.",
                field="VIDEO_PRESET",
            )
        return preset

    return preset


class ConfigManager:
    """
    Thread-safe wrapper around Config supporting validation, atomic .env updates
    (with safe fallback under non-root users), hot-reload notifications, and
    tracking of restart-required keys.
    """

    def __init__(
        self,
        env_path: Path | str | None = None,
        *,
        require_token: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._config: Config = load_config(env_path=env_path, require_token=require_token, override_env=False)
        self.env_path: Path = self._config.env_file
        self._pending_restart_keys: set[str] = set()
        self._subscribers: list[Callable[[Config, set[str]], None]] = []

    @property
    def current(self) -> Config:
        with self._lock:
            return self._config

    def get(self) -> Config:
        return self.current

    @property
    def restart_required(self) -> bool:
        with self._lock:
            return bool(self._pending_restart_keys)

    @property
    def pending_restart_keys(self) -> list[str]:
        with self._lock:
            return sorted(self._pending_restart_keys)

    def mark_restart_required(self, keys: set[str] | list[str] | tuple[str, ...]) -> None:
        with self._lock:
            self._pending_restart_keys.update(str(k) for k in keys)

    def clear_restart_required(self) -> None:
        with self._lock:
            self._pending_restart_keys.clear()

    def subscribe(self, callback: Callable[[Config, set[str]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def validate_updates(
        self,
        updates: dict[str, Any],
        *,
        allow_secrets: bool = False,
    ) -> dict[str, str]:
        if not isinstance(updates, dict) or not updates:
            raise ConfigValidationError("EMPTY_CONFIG_UPDATE", "No configuration parameters provided.")

        normalized: dict[str, str] = {}
        effective_codec = str(updates.get("VIDEO_CODEC", self.current.video_codec)).strip().lower()

        for raw_key, raw_val in updates.items():
            key = str(raw_key).strip().upper()
            meta = CONFIG_SCHEMA.get(key)
            if meta is None:
                raise ConfigValidationError(
                    "UNKNOWN_CONFIG_KEY",
                    f"Unsupported configuration key: {key}",
                    field=key,
                )

            if meta.secret and not allow_secrets:
                raise ConfigValidationError(
                    "SECRET_KEY_FORBIDDEN",
                    f"Key {key} cannot be modified through the standard settings endpoint.",
                    field=key,
                )

            if raw_val is None:
                str_val = ""
            elif meta.value_type == "bool":
                if isinstance(raw_val, bool):
                    bval = raw_val
                elif isinstance(raw_val, (int, float)) and raw_val in (0, 1):
                    bval = bool(raw_val)
                elif isinstance(raw_val, str) and raw_val.strip().lower() in {
                    "1", "true", "yes", "on", "0", "false", "no", "off",
                }:
                    bval = raw_val.strip().lower() in {"1", "true", "yes", "on"}
                else:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be a boolean value.",
                        field=key,
                    )
                if key in {"ALLOW_ANONYMOUS_FALLBACK", "ADMIN_ENABLED"}:
                    normalized[key] = "1" if bval else "0"
                else:
                    normalized[key] = "true" if bval else "false"
                continue
            elif meta.value_type == "int":
                if isinstance(raw_val, bool):
                    raise ConfigValidationError("INVALID_CONFIG_VALUE", f"{key} must be an integer.", field=key)
                try:
                    ival = int(str(raw_val).strip())
                except (TypeError, ValueError) as exc:
                    raise ConfigValidationError("INVALID_CONFIG_VALUE", f"{key} must be an integer.", field=key) from exc
                if meta.min_val is not None and ival < meta.min_val:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be >= {int(meta.min_val)}.",
                        field=key,
                    )
                if meta.max_val is not None and ival > meta.max_val:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be <= {int(meta.max_val)}.",
                        field=key,
                    )
                normalized[key] = str(ival)
                continue
            elif meta.value_type == "float":
                if isinstance(raw_val, bool):
                    raise ConfigValidationError("INVALID_CONFIG_VALUE", f"{key} must be a number.", field=key)
                try:
                    fval = float(str(raw_val).strip())
                except (TypeError, ValueError) as exc:
                    raise ConfigValidationError("INVALID_CONFIG_VALUE", f"{key} must be a number.", field=key) from exc
                if meta.min_val is not None and fval < meta.min_val:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be >= {meta.min_val}.",
                        field=key,
                    )
                if meta.max_val is not None and fval > meta.max_val:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be <= {meta.max_val}.",
                        field=key,
                    )
                normalized[key] = f"{fval:g}"
                continue
            elif meta.value_type == "csv":
                if isinstance(raw_val, (list, tuple)):
                    items = [str(x).strip() for x in raw_val if str(x).strip()]
                else:
                    items = [part.strip() for part in str(raw_val).split(",") if part.strip()]
                str_val = ",".join(items)
            else:
                str_val = str(raw_val).strip()

            if "\n" in str_val or "\r" in str_val:
                raise ConfigValidationError(
                    "INVALID_CONFIG_VALUE",
                    f"{key} must not contain newline characters.",
                    field=key,
                )

            if not str_val and not meta.allow_empty:
                raise ConfigValidationError(
                    "INVALID_CONFIG_VALUE",
                    f"{key} cannot be empty.",
                    field=key,
                )

            if meta.choices is not None:
                lowered = str_val.lower()
                if lowered not in meta.choices:
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        f"{key} must be one of: {', '.join(meta.choices)}.",
                        field=key,
                    )
                str_val = lowered

            if key == "PUBLIC_BASE_URL":
                if not str_val.lower().startswith(("http://", "https://")):
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        "PUBLIC_BASE_URL must start with http:// or https://.",
                        field=key,
                    )
                str_val = str_val.rstrip("/")

            if key == "COOKIE_TEST_URL" and str_val:
                if not str_val.lower().startswith(("http://", "https://")):
                    raise ConfigValidationError(
                        "INVALID_CONFIG_VALUE",
                        "COOKIE_TEST_URL must start with http:// or https://.",
                        field=key,
                    )

            if key == "BOT_IGNORE_NOTICE_TEXT" and len(str_val) > 500:
                raise ConfigValidationError(
                    "INVALID_CONFIG_VALUE",
                    "BOT_IGNORE_NOTICE_TEXT must be 500 characters or fewer.",
                    field=key,
                )

            normalized[key] = str_val

        # Cross-field validation for VIDEO_CODEC + VIDEO_PRESET
        if "VIDEO_CODEC" in normalized:
            effective_codec = normalized["VIDEO_CODEC"]
        if "VIDEO_PRESET" in normalized:
            normalized["VIDEO_PRESET"] = _validate_video_preset(effective_codec, normalized["VIDEO_PRESET"])

        return normalized

    def _write_env_file_locked(self, updates: dict[str, str]) -> None:
        existing_text = ""
        if self.env_path.is_file():
            existing_text = self.env_path.read_text(encoding="utf-8")

        new_text = _update_env_text(existing_text, updates)
        tmp_path = self.env_path.with_name(f"{self.env_path.name}.tmp.{os.getpid()}")

        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(new_text)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.env_path)
            try:
                os.chmod(self.env_path, 0o600)
            except OSError:
                pass
        except PermissionError:
            # Fallback when project directory is root-owned (no create/rename in dir)
            # while .env itself is writable by xbot (chmod 600, chown xbot:xbot).
            tmp_path.unlink(missing_ok=True)
            logger.debug(
                "Directory %s not writable for atomic .env replace; writing in-place with fsync.",
                self.env_path.parent,
            )
            with self.env_path.open("r+", encoding="utf-8", newline="\n") as f:
                f.seek(0)
                f.write(new_text)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())

    def update(
        self,
        updates: dict[str, Any],
        *,
        allow_secrets: bool = False,
    ) -> ConfigUpdateResult:
        with self._lock:
            normalized = self.validate_updates(updates, allow_secrets=allow_secrets)
            old_cfg = self._config

            self._write_env_file_locked(normalized)
            new_cfg = load_config(env_path=self.env_path, require_token=False, override_env=True)
            self._config = new_cfg

            changed: set[str] = set()
            for key in normalized:
                meta = CONFIG_SCHEMA[key]
                if getattr(old_cfg, meta.attr_name) != getattr(new_cfg, meta.attr_name):
                    changed.add(key)

            restart_hits = changed & RESTART_REQUIRED_KEYS
            if restart_hits:
                self._pending_restart_keys.update(restart_hits)

            subscribers = list(self._subscribers)
            pending_tuple = tuple(sorted(self._pending_restart_keys))
            result = ConfigUpdateResult(
                config=new_cfg,
                changed_keys=frozenset(changed),
                restart_required=bool(self._pending_restart_keys),
                pending_restart_keys=pending_tuple,
            )

        if changed:
            for cb in subscribers:
                try:
                    cb(new_cfg, set(changed))
                except Exception:
                    logger.exception("Config subscriber failed while applying update for %s", sorted(changed))

        return result

    def reload_from_disk(self) -> Config:
        with self._lock:
            self._config = load_config(env_path=self.env_path, require_token=False, override_env=True)
            return self._config

    def export_safe_dict(self) -> dict[str, Any]:
        """Returns all non-secret settings + masked token metadata for Stage 3 Settings UI."""
        cfg = self.current
        values: dict[str, Any] = {}
        for key, meta in CONFIG_SCHEMA.items():
            if meta.secret:
                continue
            val = getattr(cfg, meta.attr_name)
            if isinstance(val, Path):
                values[key] = str(val)
            elif isinstance(val, tuple):
                values[key] = list(val)
            else:
                values[key] = val

        return {
            "values": values,
            "hot_reload_keys": sorted(HOT_RELOAD_KEYS),
            "restart_required_keys": sorted(RESTART_REQUIRED_KEYS),
            "pending_restart_keys": self.pending_restart_keys,
            "restart_required": self.restart_required,
            "discord_token_configured": is_discord_token_configured(cfg.discord_token),
            "discord_token_masked": mask_secret(cfg.discord_token),
        }
