from __future__ import annotations

import asyncio
import getpass
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Generic, TypeVar

logger = logging.getLogger("app.cookies")

T = TypeVar("T")

COOLDOWN_POLL_INTERVAL_SEC = 5.0

# Error signature matchers (applied ONLY to stderr / non-JSON error output, never to tweet text)
_RATE_LIMIT_RE = re.compile(
    r"(?:"
    r"http\s+error\s+429"
    r"|status(?:\s+code)?\s*[:=]?\s*429\b"
    r"|['\x22\[\(\s]429\b(?:\s+too\s+many)?"
    r"|too\s+many\s+requests"
    r"|rate\s*limit\s*exceeded"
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

# gallery-dl / yt-dlp rate-limit reset time patterns, e.g.:
# "until 14:35:00", "until 2026-12-31 14:35:00", "retry-after: 842"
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
    status: CookieStatus = CookieStatus.ACTIVE
    cooldown_until_mono: float = 0.0
    cooldown_until_wall: float = 0.0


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
            # Handle midnight rollover (e.g. now=23:55, until=00:10)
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

        discovered: dict[str, tuple[Path, int]] = {}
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

                discovered[name] = (path.resolve(), st.st_mtime_ns)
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

        # Remove deleted or now-unreadable files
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

        # Add new files and detect mtime updates on existing files
        for name, (resolved_path, mtime_ns) in discovered.items():
            existing = self._entries.get(name)
            if existing is None:
                self._entries[name] = _CookieEntry(
                    path=resolved_path,
                    name=name,
                    mtime_ns=mtime_ns,
                    status=CookieStatus.ACTIVE,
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
                if mtime_ns != existing.mtime_ns:
                    prev_status = existing.status
                    existing.mtime_ns = mtime_ns
                    if prev_status in (CookieStatus.EXPIRED, CookieStatus.COOLDOWN):
                        existing.status = CookieStatus.ACTIVE
                        existing.cooldown_until_mono = 0.0
                        existing.cooldown_until_wall = 0.0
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
        """
        Selects the next ACTIVE cookie file via Round-Robin.
        - Waits if all non-excluded working files are on COOLDOWN (when wait_on_cooldown=True).
        - If all files are EXPIRED or pool is empty:
          * returns anonymous CookieLease if allow_anonymous_fallback=True and allow_anonymous=True
          * raises NoValidCookiesError if allow_anonymous_fallback=False
        - Returns None when wait_on_cooldown=False and no non-excluded ACTIVE file is available.
        """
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
            entry.status = CookieStatus.EXPIRED
            entry.cooldown_until_mono = 0.0
            entry.cooldown_until_wall = 0.0
            active, _, _, total = self._count_status_locked()
            logger.error(
                "Cookie %s -> EXPIRED (excluded until file is updated on disk) | reason: %s [active: %d/%d]",
                entry.name,
                reason[:160],
                active,
                total,
            )

    async def confirm_403_expired(self, paths: list[Path], succeeded_with: Path) -> None:
        """Marks files that returned 403 as EXPIRED after another active account succeeded on the same post."""
        if not paths:
            return
        succeeded_name = succeeded_with.name
        async with self._lock:
            for path in paths:
                entry = self._find_by_path_locked(path.resolve())
                if entry is None or entry.status == CookieStatus.EXPIRED:
                    continue
                entry.status = CookieStatus.EXPIRED
                entry.cooldown_until_mono = 0.0
                entry.cooldown_until_wall = 0.0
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
        """
        Executes an async operation with automatic Round-Robin cookie selection,
        429 cooldown rotation, 401 expiry handling, 403 cross-account verification,
        cooldown waiting, and optional anonymous fallback.
        """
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
                if suspected_403 and lease.path is not None:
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