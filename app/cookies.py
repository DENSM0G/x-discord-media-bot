from __future__ import annotations

import asyncio
import getpass
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Generic, TypeVar

logger = logging.getLogger("app.cookies")

T = TypeVar("T")

COOLDOWN_POLL_INTERVAL_SEC = 5.0
MAX_COOKIE_FILE_BYTES = 512 * 1024  # 512 KiB
COOKIE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.txt$")

# Error signature matchers (applied ONLY to stderr / non-JSON error output, never to tweet text)
_RATE_LIMIT_RE = re.compile(
    r"(?:"
    r"http\s+error\s+429"
    r"|status(?:\s+code)?\s*[:=]?\s*429\b"
    r"|['\x22\[\(\s]429\b(?:\s+too\s+many)?"
    r"|too\s+many\s+requests"
    r"|rate\s*limit\s+exceeded"
    r"|ratelimit.*abort"
    r"|abort.*ratelimit"
    r")",
    re.IGNORECASE,
)

_AUTH_EXPIRED_RE = re.compile(
    r"(?:"
    r"http\s+error\s+401"
    r"|status(?:\s+code)?\s*[:=]?\s*401\b"
    r"|['\x22\[\(\s]401\b(?:\s+unauthorized)?"
    r"|\bunauthorized\b"
    r"|could\s+not\s+authenticate"
    r"|invalid\s+or\s+expired\s+token"
    r"|temporarily\s+locked"
    r"|authenticationerror"
    r"|authorizationerror"
    r"|your\s+account\s+(?:is\s+|has\s+been\s+)?suspended"
    r"|account\s+(?:is\s+|has\s+been\s+)?suspended"
    r")",
    re.IGNORECASE,
)

_SUSPENDED_RE = re.compile(r"\bsuspended\b", re.IGNORECASE)
_TARGET_USER_SUSPENDED_RE = re.compile(
    r"user\s+(?:has\s+been\s+|is\s+)?suspended",
    re.IGNORECASE,
)

_FORBIDDEN_RE = re.compile(
    r"(?:"
    r"http\s+error\s+403"
    r"|status(?:\s+code)?\s*[:=]?\s*403\b"
    r"|['\x22\[\(\s]403\b(?:\s+forbidden)?"
    r"|\bforbidden\b"
    r")",
    re.IGNORECASE,
)

# gallery-dl / yt-dlp rate-limit reset time patterns
_UNTIL_DATETIME_RE = re.compile(
    r"until\s+(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)
_UNTIL_TIME_RE = re.compile(
    r"until\s+(\d{1,2}:\d{2}:\d{2})",
    re.IGNORECASE,
)
_WAIT_SECONDS_RE = re.compile(
    r"(?:retry[- ]after|wait(?:ing)?(?:\s+for)?)\s*[:=]?\s*(\d+)\s*(?:s|sec|seconds?)?\b",
    re.IGNORECASE,
)


class CookieStatus(Enum):
    ACTIVE = "ACTIVE"
    COOLDOWN = "COOLDOWN"
    EXPIRED = "EXPIRED"


class CookieErrorKind(Enum):
    NONE = "none"
    RATE_LIMIT = "rate_limit"
    AUTH_EXPIRED = "auth_expired"
    FORBIDDEN = "forbidden"


class CookiePoolError(RuntimeError):
    """Base error raised by CookiePool."""


class CookieManagementError(CookiePoolError):
    """Structured error raised by admin cookie management operations."""

    def __init__(self, error_code: str, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail
        self.status_code = status_code


class NoValidCookiesError(CookiePoolError):
    """Raised when no valid cookie files remain and anonymous fallback is disabled."""


class CookieForbiddenPostError(CookiePoolError):
    """Raised when all active cookie accounts receive HTTP 403 on the same post."""


class CookieOperationError(CookiePoolError):
    """Raised when an operation fails due to a non-rotatable error."""

    def __init__(self, message: str, error_kind: CookieErrorKind = CookieErrorKind.NONE) -> None:
        super().__init__(message)
        self.error_kind = error_kind


@dataclass(frozen=True)
class CookieLease:
    path: Path | None
    name: str
    anonymous: bool = False


@dataclass
class AttemptOutcome(Generic[T]):
    ok: bool
    value: T | None = None
    error_kind: CookieErrorKind = CookieErrorKind.NONE
    error_message: str = ""
    retry_after_sec: int | None = None


@dataclass
class _CookieEntry:
    path: Path
    name: str
    mtime_ns: int
    file_size_bytes: int = 0
    status: CookieStatus = CookieStatus.ACTIVE
    cooldown_until_mono: float = 0.0
    cooldown_until_wall: float = 0.0
    success_count: int = 0
    rate_limit_count: int = 0
    auth_error_count: int = 0
    forbidden_count: int = 0
    last_used_ts: int | None = None
    last_success_ts: int | None = None
    last_error_ts: int | None = None
    last_error_reason: str = ""
    netscape_meta: dict[str, Any] = field(default_factory=dict)


def validate_cookie_filename(filename: str) -> str:
    """Validates a cookie filename strictly against path traversal and unsafe characters."""
    cleaned = str(filename or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not COOKIE_FILENAME_RE.match(cleaned)
    ):
        raise CookieManagementError(
            "INVALID_COOKIE_FILENAME",
            "Cookie filename must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\\.txt$ without path separators.",
            status_code=400,
        )
    return cleaned


def _is_x_cookie_domain(raw_domain: str) -> bool:
    dom = raw_domain.strip().lower().lstrip(".")
    return (
        dom == "x.com"
        or dom.endswith(".x.com")
        or dom == "twitter.com"
        or dom.endswith(".twitter.com")
    )


def inspect_netscape_cookies(content: str, now_ts: int | None = None) -> dict[str, Any]:
    """
    Parses Netscape cookie text and extracts safe diagnostics WITHOUT ever returning cookie values.
    Supports standard 7-column tab-separated lines including `#HttpOnly_` prefixed rows.
    """
    now = int(now_ts if now_ts is not None else time.time())
    total_cookies = 0
    x_cookies = 0
    has_auth_token = False
    has_ct0 = False
    has_twid = False
    auth_token_exp_candidates: list[int] = []
    ct0_exp_candidates: list[int] = []

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) < 7:
            continue

        domain = parts[0].strip()
        if not domain:
            continue

        name = parts[5].strip()
        if not name:
            continue

        total_cookies += 1

        exp_raw = parts[4].strip()
        exp_ts: int | None = None
        if exp_raw.isdigit():
            parsed_exp = int(exp_raw)
            if parsed_exp > 0:
                exp_ts = parsed_exp

        if _is_x_cookie_domain(domain):
            x_cookies += 1
            if name == "auth_token":
                has_auth_token = True
                if exp_ts is not None:
                    auth_token_exp_candidates.append(exp_ts)
            elif name == "ct0":
                has_ct0 = True
                if exp_ts is not None:
                    ct0_exp_candidates.append(exp_ts)
            elif name == "twid":
                has_twid = True

    auth_token_expires_ts = max(auth_token_exp_candidates) if auth_token_exp_candidates else None
    ct0_expires_ts = max(ct0_exp_candidates) if ct0_exp_candidates else None

    expiry_values = [ts for ts in (auth_token_expires_ts, ct0_expires_ts) if ts is not None and ts > 0]
    nearest_auth_expiry_ts = min(expiry_values) if expiry_values else None
    is_date_expired = bool(
        (auth_token_expires_ts is not None and 0 < auth_token_expires_ts < now)
        or (ct0_expires_ts is not None and 0 < ct0_expires_ts < now)
    )

    warnings: list[str] = []
    if x_cookies == 0:
        warnings.append("NO_X_DOMAIN_COOKIES")
    if not has_auth_token:
        warnings.append("MISSING_AUTH_TOKEN")
    if not has_ct0:
        warnings.append("MISSING_CT0")
    if is_date_expired:
        warnings.append("AUTH_COOKIE_DATE_EXPIRED")

    return {
        "total_cookies": total_cookies,
        "x_cookies": x_cookies,
        "has_auth_token": has_auth_token,
        "has_ct0": has_ct0,
        "has_twid": has_twid,
        "auth_token_expires_ts": auth_token_expires_ts,
        "ct0_expires_ts": ct0_expires_ts,
        "nearest_auth_expiry_ts": nearest_auth_expiry_ts,
        "is_date_expired": is_date_expired,
        "warnings": warnings,
    }


def _inspect_cookie_path(path: Path) -> dict[str, Any]:
    try:
        raw_bytes = path.read_bytes()
        if len(raw_bytes) > MAX_COOKIE_FILE_BYTES:
            return {
                "total_cookies": 0,
                "x_cookies": 0,
                "has_auth_token": False,
                "has_ct0": False,
                "has_twid": False,
                "auth_token_expires_ts": None,
                "ct0_expires_ts": None,
                "nearest_auth_expiry_ts": None,
                "is_date_expired": False,
                "warnings": ["COOKIE_FILE_TOO_LARGE"],
            }
        text = raw_bytes.decode("utf-8", errors="replace")
        return inspect_netscape_cookies(text)
    except OSError:
        return {
            "total_cookies": 0,
            "x_cookies": 0,
            "has_auth_token": False,
            "has_ct0": False,
            "has_twid": False,
            "auth_token_expires_ts": None,
            "ct0_expires_ts": None,
            "nearest_auth_expiry_ts": None,
            "is_date_expired": False,
            "warnings": ["UNREADABLE_FILE"],
        }


def classify_cookie_error(text: str) -> CookieErrorKind:
    """Classifies CLI stderr/error output into rate-limit, auth-expired, forbidden, or none."""
    if not text:
        return CookieErrorKind.NONE

    if _RATE_LIMIT_RE.search(text):
        return CookieErrorKind.RATE_LIMIT

    if _AUTH_EXPIRED_RE.search(text):
        return CookieErrorKind.AUTH_EXPIRED

    if _SUSPENDED_RE.search(text) and not _TARGET_USER_SUSPENDED_RE.search(text):
        return CookieErrorKind.AUTH_EXPIRED

    if _FORBIDDEN_RE.search(text):
        return CookieErrorKind.FORBIDDEN

    return CookieErrorKind.NONE


def parse_ratelimit_wait_seconds(text: str, default_sec: int) -> int:
    """
    Extracts cooldown duration in seconds from gallery-dl / yt-dlp rate-limit output if valid.
    Falls back to default_sec when no valid reset timestamp is present.
    """
    if not text:
        return default_sec

    now_dt = datetime.now()

    dt_match = _UNTIL_DATETIME_RE.search(text)
    if dt_match:
        raw = dt_match.group(1).replace("T", " ")
        try:
            target = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            delta = (target - now_dt).total_seconds()
            if 5.0 <= delta <= 3600.0:
                return int(delta) + 2
        except ValueError:
            pass

    t_match = _UNTIL_TIME_RE.search(text)
    if t_match:
        try:
            parsed_t = datetime.strptime(t_match.group(1), "%H:%M:%S").time()
            target = datetime.combine(now_dt.date(), parsed_t)
            delta = (target - now_dt).total_seconds()
            if delta < -60.0:
                target += timedelta(days=1)
                delta = (target - now_dt).total_seconds()
            if 5.0 <= delta <= 3600.0:
                return int(delta) + 2
        except ValueError:
            pass

    sec_match = _WAIT_SECONDS_RE.search(text)
    if sec_match:
        try:
            sec = int(sec_match.group(1))
            if 5 <= sec <= 3600:
                return sec + 2
        except ValueError:
            pass

    return default_sec


def _current_username() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return str(os.getuid()) if hasattr(os, "getuid") else "unknown"


def _format_clock(wall_ts: float) -> str:
    return datetime.fromtimestamp(wall_ts).strftime("%H:%M:%S")


class CookiePool:
    """
    Manages a directory of Netscape cookie files (config/cookies/*.txt) with:
    - Safe startup auto-migration from legacy config/cookies.txt
    - Strict os.access permission & non-empty checks under xbot
    - Hot-reload on every acquisition (additions, removals, mtime recovery of EXPIRED files)
    - Round-Robin selection across ACTIVE files protected by asyncio.Lock
    - Differentiated handling of 429 (COOLDOWN), 401 (EXPIRED), and 403 (cross-account verification)
    - Admin CRUD, manual status reset, session counters, and write-only Netscape metadata inspection
    """

    def __init__(
        self,
        cookies_dir: Path,
        cooldown_sec: int = 900,
        allow_anonymous_fallback: bool = False,
        legacy_cookies_file: Path | None = None,
    ) -> None:
        self.cookies_dir = cookies_dir.resolve()
        self.cooldown_sec = max(1, int(cooldown_sec))
        self.allow_anonymous_fallback = bool(allow_anonymous_fallback)
        self.legacy_cookies_file = legacy_cookies_file.resolve() if legacy_cookies_file else None

        self._lock = asyncio.Lock()
        self._entries: dict[str, _CookieEntry] = {}
        self._rr_cursor: int = 0
        self._initialized: bool = False

        # Track already-logged filesystem issues so hot-reload does not spam journalctl
        self._last_dir_warning: str | None = None
        self._skipped_warnings: dict[str, str] = {}

    def update_settings(self, *, cooldown_sec: int, allow_anonymous_fallback: bool) -> None:
        """Applies runtime configuration updates without restarting the service."""
        self.cooldown_sec = max(1, int(cooldown_sec))
        self.allow_anonymous_fallback = bool(allow_anonymous_fallback)

    def _serialize_entry_locked(self, entry: _CookieEntry, now_mono: float) -> dict[str, Any]:
        remaining = 0
        cooldown_until_ts: int | None = None
        if entry.status == CookieStatus.COOLDOWN:
            remaining = max(0, int(round(entry.cooldown_until_mono - now_mono)))
            if entry.cooldown_until_wall > 0:
                cooldown_until_ts = int(round(entry.cooldown_until_wall))

        # Re-evaluate date expiry dynamically against current wall clock
        netscape = dict(entry.netscape_meta) if entry.netscape_meta else _inspect_cookie_path(entry.path)
        now_wall = int(time.time())
        auth_exp = netscape.get("auth_token_expires_ts")
        ct0_exp = netscape.get("ct0_expires_ts")
        is_date_expired = bool(
            (isinstance(auth_exp, int) and 0 < auth_exp < now_wall)
            or (isinstance(ct0_exp, int) and 0 < ct0_exp < now_wall)
        )
        netscape["is_date_expired"] = is_date_expired
        warnings = list(netscape.get("warnings") or [])
        if is_date_expired and "AUTH_COOKIE_DATE_EXPIRED" not in warnings:
            warnings.append("AUTH_COOKIE_DATE_EXPIRED")
        elif not is_date_expired and "AUTH_COOKIE_DATE_EXPIRED" in warnings:
            warnings.remove("AUTH_COOKIE_DATE_EXPIRED")
        netscape["warnings"] = warnings

        return {
            "name": entry.name,
            "size_bytes": entry.file_size_bytes,
            "mtime_ts": int(entry.mtime_ns // 1_000_000_000),
            "status": entry.status.value,
            "cooldown_remaining_sec": remaining,
            "cooldown_until_ts": cooldown_until_ts,
            "stats": {
                "success": entry.success_count,
                "rate_limit": entry.rate_limit_count,
                "auth_error": entry.auth_error_count,
                "forbidden": entry.forbidden_count,
            },
            "last_used_ts": entry.last_used_ts,
            "last_success_ts": entry.last_success_ts,
            "last_error_ts": entry.last_error_ts,
            "last_error_reason": entry.last_error_reason,
            "netscape": netscape,
        }

    def _build_summary_locked(self, skipped: int | None = None) -> dict[str, int]:
        active, cooldown, expired, total = self._count_status_locked()
        return {
            "active": active,
            "cooldown": cooldown,
            "expired": expired,
            "skipped": skipped if skipped is not None else len(self._skipped_warnings),
            "total": total,
        }

    async def get_summary(self) -> dict[str, int]:
        """Synchronizes directory & cooldowns and returns live counts for Admin API."""
        async with self._lock:
            _, skipped = self._sync_files_locked(initial=False)
            return self._build_summary_locked(skipped=skipped)

    async def list_entries(self) -> dict[str, Any]:
        """Returns full cookie pool listing (metadata only, never secrets) + skipped files + summary."""
        async with self._lock:
            _, skipped_count = self._sync_files_locked(initial=False)
            now_mono = time.monotonic()
            items = [
                self._serialize_entry_locked(self._entries[name], now_mono)
                for name in sorted(self._entries.keys())
            ]
            skipped_list = [
                {"name": name, "reason": reason}
                for name, reason in sorted(self._skipped_warnings.items())
            ]
            return {
                "items": items,
                "skipped": skipped_list,
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    async def save_cookie_file(
        self,
        filename: str,
        content: str,
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Validates and atomically writes a Netscape *.txt cookie file with chmod 640."""
        safe_name = validate_cookie_filename(filename)

        if not isinstance(content, str) or not content.strip():
            raise CookieManagementError(
                "COOKIE_EMPTY",
                "Cookie file content cannot be empty.",
                status_code=400,
            )

        if "\x00" in content:
            raise CookieManagementError(
                "INVALID_COOKIE_FORMAT",
                "Cookie file must be plain UTF-8 text without binary NUL bytes.",
                status_code=400,
            )

        normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized_content.endswith("\n"):
            normalized_content += "\n"

        encoded = normalized_content.encode("utf-8")
        if len(encoded) > MAX_COOKIE_FILE_BYTES:
            raise CookieManagementError(
                "COOKIE_TOO_LARGE",
                f"Cookie file exceeds maximum allowed size of {MAX_COOKIE_FILE_BYTES // 1024} KB.",
                status_code=413,
            )

        netscape_info = inspect_netscape_cookies(normalized_content)
        if netscape_info["total_cookies"] < 1:
            raise CookieManagementError(
                "INVALID_COOKIE_FORMAT",
                "No valid Netscape cookie entries found (expected 7 tab-separated columns).",
                status_code=400,
            )

        async with self._lock:
            try:
                self.cookies_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise CookieManagementError(
                    "COOKIE_WRITE_FAILED",
                    f"Cannot create cookies directory {self.cookies_dir}: {exc}",
                    status_code=500,
                ) from exc

            target = (self.cookies_dir / safe_name).resolve()
            if not target.is_relative_to(self.cookies_dir):
                raise CookieManagementError(
                    "INVALID_COOKIE_FILENAME",
                    "Resolved cookie path escapes cookies directory.",
                    status_code=400,
                )

            if target.exists() and not overwrite:
                raise CookieManagementError(
                    "COOKIE_ALREADY_EXISTS",
                    f"Cookie file '{safe_name}' already exists. Enable overwrite to replace it.",
                    status_code=409,
                )

            tmp_path = (self.cookies_dir / f".{safe_name}.tmp.{os.getpid()}").resolve()
            try:
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(encoded)
                        f.flush()
                        os.fsync(f.fileno())
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                try:
                    os.chmod(tmp_path, 0o640)
                except OSError:
                    pass
                os.replace(tmp_path, target)
                try:
                    os.chmod(target, 0o640)
                except OSError:
                    pass
            except OSError as exc:
                tmp_path.unlink(missing_ok=True)
                raise CookieManagementError(
                    "COOKIE_WRITE_FAILED",
                    f"Failed to write cookie file '{safe_name}': {exc}",
                    status_code=500,
                ) from exc

            _, skipped_count = self._sync_files_locked(initial=False)
            entry = self._entries.get(safe_name)
            if entry is None:
                raise CookieManagementError(
                    "COOKIE_WRITE_FAILED",
                    f"Saved '{safe_name}', but it could not be loaded into CookiePool (check permissions).",
                    status_code=500,
                )

            # Force fresh ACTIVE state on explicit upload/overwrite
            entry.status = CookieStatus.ACTIVE
            entry.cooldown_until_mono = 0.0
            entry.cooldown_until_wall = 0.0
            entry.last_error_reason = ""
            entry.netscape_meta = netscape_info

            logger.info(
                "Admin saved cookie file %s (%d bytes, %d X cookies, overwrite=%s).",
                safe_name,
                len(encoded),
                netscape_info["x_cookies"],
                overwrite,
            )

            now_mono = time.monotonic()
            return {
                "item": self._serialize_entry_locked(entry, now_mono),
                "warnings": list(netscape_info["warnings"]),
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    async def delete_cookie_file(self, filename: str) -> dict[str, Any]:
        """Safely deletes a cookie file from COOKIES_DIR and updates pool immediately."""
        safe_name = validate_cookie_filename(filename)

        async with self._lock:
            target = (self.cookies_dir / safe_name).resolve()
            if not target.is_relative_to(self.cookies_dir):
                raise CookieManagementError(
                    "INVALID_COOKIE_FILENAME",
                    "Resolved cookie path escapes cookies directory.",
                    status_code=400,
                )

            if not target.exists():
                self._entries.pop(safe_name, None)
                raise CookieManagementError(
                    "COOKIE_NOT_FOUND",
                    f"Cookie file '{safe_name}' was not found.",
                    status_code=404,
                )

            try:
                target.unlink()
            except OSError as exc:
                raise CookieManagementError(
                    "COOKIE_DELETE_FAILED",
                    f"Could not delete cookie file '{safe_name}': {exc}",
                    status_code=500,
                ) from exc

            _, skipped_count = self._sync_files_locked(initial=False)
            logger.info("Admin deleted cookie file %s from pool.", safe_name)
            return {
                "deleted": safe_name,
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    async def reset_cookie_status(self, filename: str) -> dict[str, Any]:
        """Manually resets a COOLDOWN or EXPIRED cookie file back to ACTIVE."""
        safe_name = validate_cookie_filename(filename)

        async with self._lock:
            _, skipped_count = self._sync_files_locked(initial=False)
            entry = self._entries.get(safe_name)
            if entry is None:
                raise CookieManagementError(
                    "COOKIE_NOT_FOUND",
                    f"Cookie file '{safe_name}' was not found in active pool.",
                    status_code=404,
                )

            prev = entry.status
            entry.status = CookieStatus.ACTIVE
            entry.cooldown_until_mono = 0.0
            entry.cooldown_until_wall = 0.0
            entry.last_error_reason = ""
            logger.info("Admin reset cookie %s status: %s -> ACTIVE.", safe_name, prev.value)
            now_mono = time.monotonic()
            return {
                "item": self._serialize_entry_locked(entry, now_mono),
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    async def resolve_cookie_file(self, filename: str) -> Path:
        """Resolves a validated existing cookie file path for isolated testing."""
        safe_name = validate_cookie_filename(filename)

        async with self._lock:
            self._sync_files_locked(initial=False)
            entry = self._entries.get(safe_name)
            if entry is None or not entry.path.is_file():
                raise CookieManagementError(
                    "COOKIE_NOT_FOUND",
                    f"Cookie file '{safe_name}' was not found or is unreadable.",
                    status_code=404,
                )
            return entry.path

    async def apply_test_outcome(
        self,
        filename: str,
        outcome: str,
        *,
        reason: str = "",
        wait_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Optionally updates pool status based on an interactive single-cookie probe result."""
        safe_name = validate_cookie_filename(filename)
        async with self._lock:
            _, skipped_count = self._sync_files_locked(initial=False)
            entry = self._entries.get(safe_name)
            if entry is None:
                raise CookieManagementError(
                    "COOKIE_NOT_FOUND",
                    f"Cookie file '{safe_name}' was not found in pool.",
                    status_code=404,
                )

            now_wall = int(time.time())
            now_mono = time.monotonic()
            entry.last_used_ts = now_wall

            if outcome == "ok":
                entry.status = CookieStatus.ACTIVE
                entry.cooldown_until_mono = 0.0
                entry.cooldown_until_wall = 0.0
                entry.success_count += 1
                entry.last_success_ts = now_wall
                entry.last_error_reason = ""
                logger.info("Cookie test applied: %s -> ACTIVE.", safe_name)
            elif outcome == "rate_limit":
                duration = max(1, int(wait_seconds)) if wait_seconds is not None else self.cooldown_sec
                entry.status = CookieStatus.COOLDOWN
                entry.cooldown_until_mono = now_mono + duration
                entry.cooldown_until_wall = time.time() + duration
                entry.rate_limit_count += 1
                entry.last_error_ts = now_wall
                entry.last_error_reason = (reason or "HTTP 429 (manual test)")[:200]
                logger.warning("Cookie test applied: %s -> COOLDOWN (%ds).", safe_name, duration)
            elif outcome == "auth_expired":
                entry.status = CookieStatus.EXPIRED
                entry.cooldown_until_mono = 0.0
                entry.cooldown_until_wall = 0.0
                entry.auth_error_count += 1
                entry.last_error_ts = now_wall
                entry.last_error_reason = (reason or "HTTP 401 (manual test)")[:200]
                logger.error("Cookie test applied: %s -> EXPIRED.", safe_name)
            elif outcome == "forbidden":
                # Keep pool status intact (single-post 403 may be a protected/private tweet)
                entry.forbidden_count += 1
                entry.last_error_ts = now_wall
                entry.last_error_reason = (reason or "HTTP 403 (manual test)")[:200]

            return {
                "item": self._serialize_entry_locked(entry, time.monotonic()),
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    async def get_entry_snapshot(self, filename: str) -> dict[str, Any]:
        safe_name = validate_cookie_filename(filename)
        async with self._lock:
            _, skipped_count = self._sync_files_locked(initial=False)
            entry = self._entries.get(safe_name)
            if entry is None:
                raise CookieManagementError(
                    "COOKIE_NOT_FOUND",
                    f"Cookie file '{safe_name}' was not found in pool.",
                    status_code=404,
                )
            return {
                "item": self._serialize_entry_locked(entry, time.monotonic()),
                "summary": self._build_summary_locked(skipped=skipped_count),
            }

    def initialize(self) -> None:
        """Runs safe legacy migration and initial directory scan synchronously at startup."""
        self._migrate_legacy_file()
        loaded, skipped = self._sync_files_locked(initial=True)
        self._initialized = True
        logger.info(
            "CookiePool initialized: dir=%s, loaded=%d, skipped=%d, cooldown=%ds, allow_anonymous_fallback=%s",
            self.cookies_dir,
            loaded,
            skipped,
            self.cooldown_sec,
            "1 (enabled)" if self.allow_anonymous_fallback else "0 (disabled)",
        )
        if loaded == 0:
            if self.allow_anonymous_fallback:
                logger.warning(
                    "No valid cookie files found in %s — will use anonymous requests (ALLOW_ANONYMOUS_FALLBACK=1).",
                    self.cookies_dir,
                )
            else:
                logger.warning(
                    "No valid cookie files found in %s and ALLOW_ANONYMOUS_FALLBACK=0 — "
                    "add readable Netscape *.txt cookie files to enable X extraction.",
                    self.cookies_dir,
                )

    def _pick_migration_target(self) -> Path:
        first = self.cookies_dir / "1.txt"
        if not first.exists():
            return first
        legacy = self.cookies_dir / "legacy_cookies.txt"
        if not legacy.exists():
            return legacy
        idx = 2
        while True:
            candidate = self.cookies_dir / f"legacy_cookies_{idx}.txt"
            if not candidate.exists():
                return candidate
            idx += 1

    def _migrate_legacy_file(self) -> None:
        legacy = self.legacy_cookies_file
        if legacy is None:
            return
        try:
            if not legacy.is_file():
                return
        except OSError as exc:
            logger.warning("Cannot inspect legacy cookies file %s: %s", legacy, exc)
            return

        user = _current_username()
        try:
            self.cookies_dir.mkdir(parents=True, exist_ok=True)
            target = self._pick_migration_target()
            shutil.move(str(legacy), str(target))
            logger.info("Auto-migrated legacy cookies file %s -> %s", legacy, target)
        except OSError as exc:
            suggested = self.cookies_dir / "1.txt"
            logger.warning(
                "Legacy cookies file still exists at %s, but user '%s' cannot migrate it to %s (%s). "
                "Move it manually: sudo mkdir -p %s && sudo mv %s %s && "
                "sudo chown -R %s:%s %s && sudo chmod 750 %s && sudo chmod 640 %s",
                legacy,
                user,
                self.cookies_dir,
                exc,
                self.cookies_dir,
                legacy,
                suggested,
                user,
                user,
                self.cookies_dir,
                self.cookies_dir,
                suggested,
            )

    def _count_status_locked(self) -> tuple[int, int, int, int]:
        total = len(self._entries)
        active = sum(1 for e in self._entries.values() if e.status == CookieStatus.ACTIVE)
        cooldown = sum(1 for e in self._entries.values() if e.status == CookieStatus.COOLDOWN)
        expired = sum(1 for e in self._entries.values() if e.status == CookieStatus.EXPIRED)
        return active, cooldown, expired, total

    def _refresh_cooldowns_locked(self, now_mono: float) -> None:
        for entry in self._entries.values():
            if entry.status == CookieStatus.COOLDOWN and now_mono >= entry.cooldown_until_mono:
                entry.status = CookieStatus.ACTIVE
                entry.cooldown_until_mono = 0.0
                entry.cooldown_until_wall = 0.0
                active, _, _, total = self._count_status_locked()
                logger.info(
                    "Cookie %s cooldown expired -> ACTIVE [active: %d/%d]",
                    entry.name,
                    active,
                    total,
                )

    def _sync_files_locked(self, *, initial: bool = False) -> tuple[int, int]:
        """
        Scans cookies_dir for readable non-empty *.txt files, updates in-memory states,
        and resets EXPIRED/COOLDOWN entries when their file mtime changes on disk.
        Returns (loaded_count, skipped_count).
        """
        user = _current_username()
        now_mono = time.monotonic()

        if not self.cookies_dir.exists():
            msg = f"missing:{self.cookies_dir}"
            if self._last_dir_warning != msg:
                self._last_dir_warning = msg
                logger.warning(
                    "Cookies directory %s does not exist (running as '%s'). "
                    "Create it and grant read/execute access (e.g. mkdir -p %s && chown %s:%s %s && chmod 750 %s).",
                    self.cookies_dir,
                    user,
                    self.cookies_dir,
                    user,
                    user,
                    self.cookies_dir,
                    self.cookies_dir,
                )
            if self._entries:
                self._entries.clear()
                self._rr_cursor = 0
            return 0, 0

        if not self.cookies_dir.is_dir() or not os.access(self.cookies_dir, os.R_OK | os.X_OK):
            msg = f"unreadable:{self.cookies_dir}"
            if self._last_dir_warning != msg:
                self._last_dir_warning = msg
                logger.error(
                    "Cookies directory %s is not readable/searchable by user '%s' — check chown/chmod "
                    "(e.g. sudo chown -R %s:%s %s && sudo chmod 750 %s).",
                    self.cookies_dir,
                    user,
                    user,
                    user,
                    self.cookies_dir,
                    self.cookies_dir,
                )
            if self._entries:
                self._entries.clear()
                self._rr_cursor = 0
            return 0, 0

        self._last_dir_warning = None

        try:
            candidates = sorted(self.cookies_dir.glob("*.txt"), key=lambda p: p.name)
        except OSError as exc:
            logger.error(
                "Failed to list cookies directory %s as user '%s': %s — check chown/chmod.",
                self.cookies_dir,
                user,
                exc,
            )
            return len(self._entries), 0

        discovered: dict[str, tuple[Path, int, int]] = {}
        current_skipped: dict[str, str] = {}
        skipped_count = 0

        for path in candidates:
            name = path.name
            try:
                if not path.is_file():
                    skipped_count += 1
                    reason = "not a regular file"
                    current_skipped[name] = reason
                    if self._skipped_warnings.get(name) != reason:
                        logger.warning("Skipping %s: %s.", path, reason)
                    continue

                if not os.access(path, os.R_OK):
                    skipped_count += 1
                    reason = "permission denied"
                    current_skipped[name] = reason
                    if self._skipped_warnings.get(name) != reason:
                        logger.warning(
                            "Skipping cookie file %s: not readable by user '%s' — check chown/chmod "
                            "(e.g. sudo chown %s:%s %s && sudo chmod 640 %s).",
                            path,
                            user,
                            user,
                            user,
                            path,
                            path,
                        )
                    continue

                st = path.stat()
                if st.st_size <= 0:
                    skipped_count += 1
                    reason = "empty file (0 bytes)"
                    current_skipped[name] = reason
                    if self._skipped_warnings.get(name) != reason:
                        logger.warning("Skipping cookie file %s: %s.", path, reason)
                    continue

                discovered[name] = (path.resolve(), st.st_mtime_ns, st.st_size)
            except OSError as exc:
                skipped_count += 1
                reason = f"oserror:{exc.errno}"
                current_skipped[name] = reason
                if self._skipped_warnings.get(name) != reason:
                    logger.warning(
                        "Skipping cookie file %s due to OS error under user '%s': %s — check chown/chmod.",
                        path,
                        user,
                        exc,
                    )

        self._skipped_warnings = current_skipped

        removed_names = [name for name in self._entries if name not in discovered]
        for name in removed_names:
            self._entries.pop(name, None)
            if not initial:
                active, _, _, total = self._count_status_locked()
                logger.info(
                    "Hot-reload: removed cookie file %s from pool [active: %d/%d]",
                    name,
                    active,
                    total,
                )

        for name, (resolved_path, mtime_ns, size_bytes) in discovered.items():
            existing = self._entries.get(name)
            if existing is None:
                self._entries[name] = _CookieEntry(
                    path=resolved_path,
                    name=name,
                    mtime_ns=mtime_ns,
                    file_size_bytes=size_bytes,
                    status=CookieStatus.ACTIVE,
                    netscape_meta=_inspect_cookie_path(resolved_path),
                )
                if not initial:
                    active, _, _, total = self._count_status_locked()
                    logger.info(
                        "Hot-reload: added new cookie file %s -> ACTIVE [active: %d/%d]",
                        name,
                        active,
                        total,
                    )
            else:
                existing.path = resolved_path
                if mtime_ns != existing.mtime_ns or size_bytes != existing.file_size_bytes:
                    prev_status = existing.status
                    existing.mtime_ns = mtime_ns
                    existing.file_size_bytes = size_bytes
                    existing.netscape_meta = _inspect_cookie_path(resolved_path)
                    if prev_status in (CookieStatus.EXPIRED, CookieStatus.COOLDOWN):
                        existing.status = CookieStatus.ACTIVE
                        existing.cooldown_until_mono = 0.0
                        existing.cooldown_until_wall = 0.0
                        existing.last_error_reason = ""
                        active, _, _, total = self._count_status_locked()
                        logger.info(
                            "Hot-reload: cookie file %s modified on disk (%s -> ACTIVE) [active: %d/%d]",
                            name,
                            prev_status.value,
                            active,
                            total,
                        )

        self._refresh_cooldowns_locked(now_mono)

        if self._entries:
            self._rr_cursor %= len(self._entries)
        else:
            self._rr_cursor = 0

        return len(self._entries), skipped_count

    async def acquire(
        self,
        *,
        exclude: set[Path] | None = None,
        wait_on_cooldown: bool = True,
        allow_anonymous: bool = True,
        context_label: str = "",
    ) -> CookieLease | None:
        excluded_resolved = {p.resolve() for p in (exclude or set())}
        logged_cooldown_wait = False

        while True:
            sleep_for = 0.0

            async with self._lock:
                self._sync_files_locked(initial=False)
                ordered_names = sorted(self._entries.keys())
                total = len(ordered_names)

                if total > 0:
                    start = self._rr_cursor % total
                    for offset in range(total):
                        idx = (start + offset) % total
                        entry = self._entries[ordered_names[idx]]
                        if entry.status == CookieStatus.ACTIVE and entry.path not in excluded_resolved:
                            self._rr_cursor = (idx + 1) % total
                            return CookieLease(path=entry.path, name=entry.name, anonymous=False)

                cooldown_entries = [
                    e for e in self._entries.values()
                    if e.status == CookieStatus.COOLDOWN and e.path not in excluded_resolved
                ]

                if cooldown_entries:
                    if not wait_on_cooldown:
                        return None

                    now_mono = time.monotonic()
                    earliest = min(cooldown_entries, key=lambda e: e.cooldown_until_mono)
                    remaining = max(0.0, earliest.cooldown_until_mono - now_mono)

                    if not logged_cooldown_wait:
                        logged_cooldown_wait = True
                        logger.warning(
                            "All %d working cookie file(s) are on COOLDOWN for %s — "
                            "waiting %.0fs until %s (earliest: %s).",
                            len(cooldown_entries),
                            context_label or "request",
                            remaining,
                            _format_clock(earliest.cooldown_until_wall),
                            earliest.name,
                        )
                    sleep_for = min(remaining, COOLDOWN_POLL_INTERVAL_SEC)
                else:
                    if not wait_on_cooldown and excluded_resolved:
                        return None

                    _, _, expired_count, total_count = self._count_status_locked()
                    if self.allow_anonymous_fallback:
                        if not allow_anonymous:
                            return None
                        logger.warning(
                            "No valid cookies available in %s (total=%d, expired=%d) for %s — "
                            "performing anonymous fallback (ALLOW_ANONYMOUS_FALLBACK=1).",
                            self.cookies_dir,
                            total_count,
                            expired_count,
                            context_label or "request",
                        )
                        return CookieLease(path=None, name="<anonymous>", anonymous=True)

                    logger.error(
                        "No valid cookies available in %s (total=%d, expired=%d) and "
                        "ALLOW_ANONYMOUS_FALLBACK=0 — aborting extraction for %s.",
                        self.cookies_dir,
                        total_count,
                        expired_count,
                        context_label or "request",
                    )
                    raise NoValidCookiesError(
                        f"No valid cookie files available in {self.cookies_dir} "
                        f"(total={total_count}, expired={expired_count}; anonymous fallback disabled)"
                    )

            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            else:
                await asyncio.sleep(0.05)

    async def report_success(self, path: Path) -> None:
        resolved = path.resolve()
        async with self._lock:
            entry = self._find_by_path_locked(resolved)
            if entry is None:
                return
            now_ts = int(time.time())
            entry.success_count += 1
            entry.last_used_ts = now_ts
            entry.last_success_ts = now_ts
            entry.last_error_reason = ""

    async def report_forbidden_attempt(self, path: Path, reason: str = "HTTP 403") -> None:
        resolved = path.resolve()
        async with self._lock:
            entry = self._find_by_path_locked(resolved)
            if entry is None:
                return
            now_ts = int(time.time())
            entry.forbidden_count += 1
            entry.last_used_ts = now_ts
            entry.last_error_ts = now_ts
            entry.last_error_reason = reason[:200]

    async def report_rate_limit(
        self,
        path: Path,
        reason: str = "HTTP 429",
        wait_seconds: int | None = None,
    ) -> None:
        resolved = path.resolve()
        duration = max(1, int(wait_seconds)) if wait_seconds is not None else self.cooldown_sec

        async with self._lock:
            entry = self._find_by_path_locked(resolved)
            if entry is None:
                return
            now_mono = time.monotonic()
            now_wall = time.time()
            entry.status = CookieStatus.COOLDOWN
            entry.cooldown_until_mono = now_mono + duration
            entry.cooldown_until_wall = now_wall + duration
            entry.rate_limit_count += 1
            entry.last_used_ts = int(now_wall)
            entry.last_error_ts = int(now_wall)
            entry.last_error_reason = reason[:200]
            active, _, _, total = self._count_status_locked()
            logger.warning(
                "Cookie %s -> COOLDOWN for %ds (until %s) | reason: %s [active: %d/%d]",
                entry.name,
                duration,
                _format_clock(entry.cooldown_until_wall),
                reason[:160],
                active,
                total,
            )

    async def report_expired(self, path: Path, reason: str = "HTTP 401") -> None:
        resolved = path.resolve()
        async with self._lock:
            entry = self._find_by_path_locked(resolved)
            if entry is None:
                return
            now_ts = int(time.time())
            entry.status = CookieStatus.EXPIRED
            entry.cooldown_until_mono = 0.0
            entry.cooldown_until_wall = 0.0
            entry.auth_error_count += 1
            entry.last_used_ts = now_ts
            entry.last_error_ts = now_ts
            entry.last_error_reason = reason[:200]
            active, _, _, total = self._count_status_locked()
            logger.error(
                "Cookie %s -> EXPIRED (excluded until file is updated on disk) | reason: %s [active: %d/%d]",
                entry.name,
                reason[:160],
                active,
                total,
            )

    async def confirm_403_expired(self, paths: list[Path], succeeded_with: Path) -> None:
        if not paths:
            return
        succeeded_name = succeeded_with.name
        now_ts = int(time.time())
        async with self._lock:
            for path in paths:
                entry = self._find_by_path_locked(path.resolve())
                if entry is None or entry.status == CookieStatus.EXPIRED:
                    continue
                entry.status = CookieStatus.EXPIRED
                entry.cooldown_until_mono = 0.0
                entry.cooldown_until_wall = 0.0
                entry.auth_error_count += 1
                entry.last_error_ts = now_ts
                entry.last_error_reason = f"HTTP 403 while {succeeded_name} succeeded on same post"
                active, _, _, total = self._count_status_locked()
                logger.error(
                    "Cookie %s -> EXPIRED (returned HTTP 403 while %s succeeded on the same post) [active: %d/%d]",
                    entry.name,
                    succeeded_name,
                    active,
                    total,
                )

    def _find_by_path_locked(self, resolved_path: Path) -> _CookieEntry | None:
        for entry in self._entries.values():
            if entry.path == resolved_path:
                return entry
        return None

    async def execute(
        self,
        operation: Callable[[Path | None], Awaitable[AttemptOutcome[T]]],
        *,
        context_label: str = "",
    ) -> T:
        suspected_403: list[Path] = []
        excluded_paths: set[Path] = set()
        anonymous_tried = False

        while True:
            has_403 = bool(suspected_403)
            lease = await self.acquire(
                exclude=excluded_paths,
                wait_on_cooldown=not has_403,
                allow_anonymous=(not anonymous_tried) and (not has_403),
                context_label=context_label,
            )

            if lease is None:
                if suspected_403:
                    names = ", ".join(p.name for p in suspected_403)
                    logger.info(
                        "All active cookie file(s) (%s) returned HTTP 403 for %s — "
                        "treating as post restriction (private/protected); cookie states unchanged.",
                        names,
                        context_label or "request",
                    )
                    raise CookieForbiddenPostError(
                        f"HTTP 403 across all active accounts ({names}) — post may be private or protected"
                    )
                raise NoValidCookiesError("No available cookie files left for request.")

            if lease.anonymous:
                anonymous_tried = True

            outcome = await operation(lease.path)

            if outcome.ok:
                if not lease.anonymous and lease.path is not None:
                    await self.report_success(lease.path)
                    if suspected_403:
                        await self.confirm_403_expired(suspected_403, succeeded_with=lease.path)
                return outcome.value  # type: ignore[return-value]

            if lease.anonymous:
                raise CookieOperationError(
                    outcome.error_message or "Anonymous request failed",
                    outcome.error_kind,
                )

            assert lease.path is not None
            if outcome.error_kind == CookieErrorKind.RATE_LIMIT:
                await self.report_rate_limit(
                    lease.path,
                    reason=outcome.error_message or "Rate limit exceeded",
                    wait_seconds=outcome.retry_after_sec,
                )
                continue

            if outcome.error_kind == CookieErrorKind.AUTH_EXPIRED:
                await self.report_expired(
                    lease.path,
                    reason=outcome.error_message or "Unauthorized / expired session",
                )
                continue

            if outcome.error_kind == CookieErrorKind.FORBIDDEN:
                if lease.path not in suspected_403:
                    suspected_403.append(lease.path)
                excluded_paths.add(lease.path)
                await self.report_forbidden_attempt(
                    lease.path,
                    reason=outcome.error_message or "HTTP 403 Forbidden",
                )
                logger.warning(
                    "Cookie %s returned HTTP 403 for %s — trying next active account before marking EXPIRED.",
                    lease.name,
                    context_label or "request",
                )
                continue

            raise CookieOperationError(
                outcome.error_message or "Request failed",
                CookieErrorKind.NONE,
            )
