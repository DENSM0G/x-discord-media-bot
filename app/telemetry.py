from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.media_processor import (
    _read_meminfo_bytes,
    _read_process_rss_bytes,
    get_available_ram_bytes,
)

if TYPE_CHECKING:
    from app.controller import BotController
    from app.cookies import CookiePool
    from app.storage import StorageManager

logger = logging.getLogger(__name__)

LOG_BUFFER_MAXLEN = 2000
COLLECTOR_DEFAULT_INTERVAL_SEC = 30.0
COMPACT_INTERVAL_SEC = 3600.0
RAW_RETENTION_SEC = 24 * 3600
AGG_RETENTION_SEC = 30 * 24 * 3600
AGG_BUCKET_SEC = 600  # 10-minute rollups

RANGE_SECONDS: dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
}

LEVEL_ORDER: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


# ----------------------------------------------------------------------
# In-Memory Circular Log Buffer + Async SSE Broadcaster
# ----------------------------------------------------------------------

class LogRingBufferHandler(logging.Handler):
    """
    Thread-safe circular in-memory log buffer (last 2000 records) with
    non-blocking fan-out to async SSE subscribers.
    """

    def __init__(self, maxlen: int = LOG_BUFFER_MAXLEN) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._records: deque[dict[str, Any]] = deque(maxlen=max(100, int(maxlen)))
        self._seq: int = 0
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                exc_text = self.formatException(record.exc_info)
                if exc_text:
                    msg = f"{msg}\n{exc_text}"
            entry = {
                "seq": 0,
                "ts": int(record.created),
                "ts_ms": int(record.created * 1000),
                "level": record.levelname,
                "levelno": int(record.levelno),
                "logger": record.name,
                "message": msg[:4000],
            }
            with self._lock:
                self._seq += 1
                entry["seq"] = self._seq
                self._records.append(entry)
                subs = list(self._subscribers)

            for loop, queue in subs:
                if loop.is_closed():
                    continue
                try:
                    loop.call_soon_threadsafe(self._push_to_queue, queue, entry)
                except RuntimeError:
                    pass
        except Exception:
            # Never break application logging from inside a handler
            pass

    @staticmethod
    def _push_to_queue(queue: asyncio.Queue[dict[str, Any]], entry: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:
            pass

    def subscribe(self, maxsize: int = 250) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        pair = (loop, q)
        with self._lock:
            self._subscribers.add(pair)
        return pair

    def unsubscribe(self, pair: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(pair)

    def query(
        self,
        *,
        level: str = "INFO",
        module: str = "",
        search: str = "",
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        min_levelno = LEVEL_ORDER.get(str(level or "INFO").strip().upper(), logging.INFO)
        mod_filter = str(module or "").strip().lower()
        text_filter = str(search or "").strip().lower()
        safe_limit = max(1, min(LOG_BUFFER_MAXLEN, int(limit)))

        with self._lock:
            snapshot = list(self._records)

        matched: list[dict[str, Any]] = []
        for entry in snapshot:
            if entry["levelno"] < min_levelno:
                continue
            if mod_filter and mod_filter not in entry["logger"].lower():
                continue
            if text_filter and (
                text_filter not in entry["message"].lower()
                and text_filter not in entry["logger"].lower()
            ):
                continue
            matched.append(entry)

        if len(matched) > safe_limit:
            return matched[-safe_limit:]
        return matched

    def recent_warnings_or_errors(self, limit: int = 5) -> list[dict[str, Any]]:
        return self.query(level="WARNING", limit=max(1, min(20, int(limit))))

    def format_as_text(
        self,
        *,
        level: str = "DEBUG",
        module: str = "",
        search: str = "",
        limit: int = LOG_BUFFER_MAXLEN,
    ) -> str:
        rows = self.query(level=level, module=module, search=search, limit=limit)
        lines: list[str] = []
        for row in rows:
            ts_str = datetime.fromtimestamp(row["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            lines.append(f"{ts_str} | {row['level']:<7s} | {row['logger']} | {row['message']}")
        return "\n".join(lines) + ("\n" if lines else "")


# ----------------------------------------------------------------------
# Native Linux /proc CPU Sampler (Zero External Dependencies)
# ----------------------------------------------------------------------

class _ProcCpuSampler:
    """Computes container CPU % (/proc/stat) and process CPU % (/proc/self/stat) via deltas."""

    def __init__(self) -> None:
        self._prev_sys: tuple[int, int] | None = None  # (total_jiffies, idle_jiffies)
        self._prev_proc: tuple[float, int] | None = None  # (wall_mono, proc_jiffies)
        self._clk_tck: float = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        self._cpus: int = max(1, os.cpu_count() or 1)

    @staticmethod
    def _read_sys_cpu() -> tuple[int, int] | None:
        stat_file = Path("/proc/stat")
        if not stat_file.is_file():
            return None
        try:
            with stat_file.open("r", encoding="utf-8") as f:
                first = f.readline()
            if not first.startswith("cpu "):
                return None
            parts = [int(x) for x in first.split()[1:] if x.isdigit()]
            if len(parts) < 4:
                return None
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            return total, idle
        except OSError:
            return None

    @staticmethod
    def _read_proc_cpu() -> int | None:
        stat_file = Path("/proc/self/stat")
        if not stat_file.is_file():
            return None
        try:
            raw = stat_file.read_text(encoding="utf-8")
            # Fields after comm "(...)" start at index 2 (state); utime=13, stime=14 -> indices 11 & 12
            rparen = raw.rfind(")")
            if rparen == -1:
                return None
            fields = raw[rparen + 2 :].split()
            if len(fields) < 15:
                return None
            utime = int(fields[11])
            stime = int(fields[12])
            return utime + stime
        except (OSError, ValueError):
            return None

    def sample(self) -> tuple[float, float]:
        """Returns (container_cpu_pct, process_cpu_pct) clamped to 0..100."""
        sys_pct = 0.0
        proc_pct = 0.0

        cur_sys = self._read_sys_cpu()
        if cur_sys is not None:
            if self._prev_sys is not None:
                d_total = cur_sys[0] - self._prev_sys[0]
                d_idle = cur_sys[1] - self._prev_sys[1]
                if d_total > 0:
                    busy = max(0, d_total - d_idle)
                    sys_pct = round(min(100.0, (busy / d_total) * 100.0), 1)
            self._prev_sys = cur_sys

        now_mono = time.monotonic()
        cur_proc = self._read_proc_cpu()
        if cur_proc is not None:
            if self._prev_proc is not None:
                dt = now_mono - self._prev_proc[0]
                d_jiffies = cur_proc - self._prev_proc[1]
                if dt > 0.05 and d_jiffies >= 0:
                    cpu_sec = d_jiffies / self._clk_tck
                    proc_pct = round(min(100.0, (cpu_sec / (dt * self._cpus)) * 100.0), 1)
            self._prev_proc = (now_mono, cur_proc)

        return sys_pct, proc_pct


def _read_system_ram_snapshot() -> tuple[int, int, int]:
    """Returns (ram_used_bytes, ram_total_bytes, proc_rss_bytes)."""
    mem_avail, mem_total = _read_meminfo_bytes()
    eff_avail = get_available_ram_bytes()
    avail = eff_avail if eff_avail is not None else mem_avail
    total = int(mem_total or 0)
    used = max(0, total - int(avail or 0)) if total > 0 else 0
    rss = int(_read_process_rss_bytes() or 0)
    return used, total, rss


# ----------------------------------------------------------------------
# SQLite WAL Telemetry, Users, Post History & Audit Manager
# ----------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS system_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    cpu_pct REAL NOT NULL DEFAULT 0.0,
    proc_cpu_pct REAL NOT NULL DEFAULT 0.0,
    ram_used_bytes INTEGER NOT NULL DEFAULT 0,
    ram_total_bytes INTEGER NOT NULL DEFAULT 0,
    proc_rss_bytes INTEGER NOT NULL DEFAULT 0,
    disk_free_bytes INTEGER NOT NULL DEFAULT 0,
    disk_total_bytes INTEGER NOT NULL DEFAULT 0,
    posts_bytes INTEGER NOT NULL DEFAULT 0,
    posts_count INTEGER NOT NULL DEFAULT 0,
    active_jobs INTEGER NOT NULL DEFAULT 0,
    pending_jobs INTEGER NOT NULL DEFAULT 0,
    active_encodes INTEGER NOT NULL DEFAULT 0,
    active_cookies INTEGER NOT NULL DEFAULT 0,
    is_agg INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_metrics_agg_ts ON system_metrics (is_agg, ts);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON system_metrics (ts);

CREATE TABLE IF NOT EXISTS post_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    success INTEGER NOT NULL DEFAULT 1,
    guild_id INTEGER,
    channel_id INTEGER,
    author_id INTEGER,
    author_display_name TEXT NOT NULL DEFAULT '',
    tweet_id TEXT NOT NULL DEFAULT '',
    author_handle TEXT NOT NULL DEFAULT '',
    extractor_used TEXT NOT NULL DEFAULT '',
    cookie_name TEXT NOT NULL DEFAULT '',
    files_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    encode_ms INTEGER NOT NULL DEFAULT 0,
    total_ms INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_history_ts ON post_history (ts);
CREATE INDEX IF NOT EXISTS idx_history_author ON post_history (author_id);

CREATE TABLE IF NOT EXISTS users (
    author_id INTEGER PRIMARY KEY,
    last_display_name TEXT NOT NULL DEFAULT '',
    last_avatar_url TEXT NOT NULL DEFAULT '',
    last_guild_id INTEGER,
    first_seen_ts INTEGER NOT NULL,
    last_seen_ts INTEGER NOT NULL,
    total_posts INTEGER NOT NULL DEFAULT 0,
    failed_posts INTEGER NOT NULL DEFAULT 0,
    total_files INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 1,
    is_blocked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_users_bytes ON users (total_bytes DESC);
CREATE INDEX IF NOT EXISTS idx_users_guild ON users (last_guild_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    admin_user TEXT NOT NULL DEFAULT '',
    client_ip TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log (action);
"""


class TelemetryManager:
    """
    Lightweight SQLite WAL telemetry store (data/telemetry.db) + background
    container metrics collector. Zero external dependencies.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "telemetry.db"

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

        self._cpu_sampler = _ProcCpuSampler()
        # Prime baseline CPU delta counters
        self._cpu_sampler.sample()

        self._collector_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_compact_ts: float = 0.0
        self._last_live_snapshot: dict[str, Any] = {}

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------
    # Live Snapshot & Background Collector
    # ------------------------------------------------------------------

    def collect_live_snapshot_sync(
        self,
        *,
        storage: StorageManager,
        controller: BotController,
        active_cookies: int = 0,
    ) -> dict[str, Any]:
        cpu_pct, proc_cpu_pct = self._cpu_sampler.sample()
        ram_used, ram_total, proc_rss = _read_system_ram_snapshot()
        disk = storage.get_disk_summary()
        snap = {
            "ts": int(time.time()),
            "cpu_pct": cpu_pct,
            "proc_cpu_pct": proc_cpu_pct,
            "ram_used_bytes": ram_used,
            "ram_total_bytes": ram_total,
            "proc_rss_bytes": proc_rss,
            "disk_free_bytes": int(disk["free_bytes"]),
            "disk_total_bytes": int(disk["total_bytes"]),
            "posts_bytes": int(disk["used_by_posts_bytes"]),
            "posts_count": int(disk["posts_count"]),
            "active_jobs": int(controller.active_jobs_count),
            "pending_jobs": int(storage.get_pending_queue_count()),
            "active_encodes": int(controller.active_encodes_count),
            "active_cookies": int(active_cookies),
        }
        self._last_live_snapshot = snap
        return snap

    def get_cached_live_snapshot(self) -> dict[str, Any]:
        if self._last_live_snapshot:
            return dict(self._last_live_snapshot)
        ram_used, ram_total, proc_rss = _read_system_ram_snapshot()
        return {
            "ts": int(time.time()),
            "cpu_pct": 0.0,
            "proc_cpu_pct": 0.0,
            "ram_used_bytes": ram_used,
            "ram_total_bytes": ram_total,
            "proc_rss_bytes": proc_rss,
            "disk_free_bytes": 0,
            "disk_total_bytes": 0,
            "posts_bytes": 0,
            "posts_count": 0,
            "active_jobs": 0,
            "pending_jobs": 0,
            "active_encodes": 0,
            "active_cookies": 0,
        }

    def record_metric_point(self, snap: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO system_metrics (
                    ts, cpu_pct, proc_cpu_pct,
                    ram_used_bytes, ram_total_bytes, proc_rss_bytes,
                    disk_free_bytes, disk_total_bytes, posts_bytes, posts_count,
                    active_jobs, pending_jobs, active_encodes, active_cookies, is_agg
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    int(snap["ts"]),
                    float(snap["cpu_pct"]),
                    float(snap["proc_cpu_pct"]),
                    int(snap["ram_used_bytes"]),
                    int(snap["ram_total_bytes"]),
                    int(snap["proc_rss_bytes"]),
                    int(snap["disk_free_bytes"]),
                    int(snap["disk_total_bytes"]),
                    int(snap["posts_bytes"]),
                    int(snap["posts_count"]),
                    int(snap["active_jobs"]),
                    int(snap["pending_jobs"]),
                    int(snap["active_encodes"]),
                    int(snap["active_cookies"]),
                ),
            )
            self._conn.commit()

    def compact_and_prune(self, now_ts: int | None = None) -> dict[str, int]:
        """
        Rolls raw 30s metrics older than 24h into 10-minute aggregated averages (is_agg=1)
        and prunes aggregated points older than 30 days.
        """
        now = int(now_ts if now_ts is not None else time.time())
        raw_cutoff = now - RAW_RETENTION_SEC
        agg_cutoff = now - AGG_RETENTION_SEC

        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"""
                INSERT INTO system_metrics (
                    ts, cpu_pct, proc_cpu_pct,
                    ram_used_bytes, ram_total_bytes, proc_rss_bytes,
                    disk_free_bytes, disk_total_bytes, posts_bytes, posts_count,
                    active_jobs, pending_jobs, active_encodes, active_cookies, is_agg
                )
                SELECT
                    (ts / {AGG_BUCKET_SEC}) * {AGG_BUCKET_SEC} AS bucket_ts,
                    ROUND(AVG(cpu_pct), 1),
                    ROUND(AVG(proc_cpu_pct), 1),
                    CAST(AVG(ram_used_bytes) AS INTEGER),
                    CAST(AVG(ram_total_bytes) AS INTEGER),
                    CAST(AVG(proc_rss_bytes) AS INTEGER),
                    CAST(AVG(disk_free_bytes) AS INTEGER),
                    CAST(AVG(disk_total_bytes) AS INTEGER),
                    CAST(AVG(posts_bytes) AS INTEGER),
                    CAST(AVG(posts_count) AS INTEGER),
                    CAST(MAX(active_jobs) AS INTEGER),
                    CAST(MAX(pending_jobs) AS INTEGER),
                    CAST(MAX(active_encodes) AS INTEGER),
                    CAST(AVG(active_cookies) AS INTEGER),
                    1
                FROM system_metrics
                WHERE is_agg = 0 AND ts < ?
                GROUP BY bucket_ts
                """,
                (raw_cutoff,),
            )
            inserted_agg = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute("DELETE FROM system_metrics WHERE is_agg = 0 AND ts < ?", (raw_cutoff,))
            deleted_raw = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute("DELETE FROM system_metrics WHERE is_agg = 1 AND ts < ?", (agg_cutoff,))
            deleted_agg = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            self._conn.commit()
            return {
                "inserted_agg": inserted_agg,
                "deleted_raw": deleted_raw,
                "deleted_agg": deleted_agg,
            }

    def start_collector(
        self,
        *,
        storage: StorageManager,
        cookie_pool: CookiePool,
        controller: BotController,
        interval_sec: float = COLLECTOR_DEFAULT_INTERVAL_SEC,
    ) -> None:
        if self._collector_task is not None and not self._collector_task.done():
            return
        self._stop_event = asyncio.Event()
        self._collector_task = asyncio.create_task(
            self._collector_loop(storage, cookie_pool, controller, max(5.0, float(interval_sec))),
            name="telemetry-collector",
        )

    async def stop_collector(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._collector_task is not None and not self._collector_task.done():
            try:
                await asyncio.wait_for(self._collector_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._collector_task.cancel()
            except asyncio.CancelledError:
                pass
        self._collector_task = None

    async def _collector_loop(
        self,
        storage: StorageManager,
        cookie_pool: CookiePool,
        controller: BotController,
        interval_sec: float,
    ) -> None:
        assert self._stop_event is not None
        # Initial quick delay (2s) so CPU delta is non-zero on first recorded point
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                cookie_summary = await cookie_pool.get_summary()
                snap = await asyncio.to_thread(
                    self.collect_live_snapshot_sync,
                    storage=storage,
                    controller=controller,
                    active_cookies=int(cookie_summary.get("active", 0)),
                )
                await asyncio.to_thread(self.record_metric_point, snap)

                now_mono = time.monotonic()
                if now_mono - self._last_compact_ts >= COMPACT_INTERVAL_SEC:
                    self._last_compact_ts = now_mono
                    await asyncio.to_thread(self.compact_and_prune)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Telemetry collector sample failed: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                continue

    # ------------------------------------------------------------------
    # Post Events & User Profiles (Persists Across FIFO Cleanup)
    # ------------------------------------------------------------------

    def record_post_event(
        self,
        *,
        success: bool,
        guild_id: int | None,
        channel_id: int | None,
        author_id: int | None,
        author_display_name: str,
        author_avatar_url: str | None = None,
        tweet_id: str = "",
        author_handle: str = "",
        extractor_used: str = "",
        cookie_name: str = "",
        files_count: int = 0,
        total_bytes: int = 0,
        encode_ms: int = 0,
        total_ms: int = 0,
        error_message: str = "",
        ts: int | None = None,
    ) -> None:
        now = int(ts if ts is not None else time.time())
        clean_name = (author_display_name or "").strip()[:120]
        clean_avatar = (author_avatar_url or "").strip()[:500]
        clean_err = (error_message or "").strip()[:400]

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO post_history (
                    ts, success, guild_id, channel_id, author_id, author_display_name,
                    tweet_id, author_handle, extractor_used, cookie_name,
                    files_count, total_bytes, encode_ms, total_ms, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    1 if success else 0,
                    int(guild_id) if guild_id is not None else None,
                    int(channel_id) if channel_id is not None else None,
                    int(author_id) if author_id is not None else None,
                    clean_name,
                    str(tweet_id or "")[:64],
                    str(author_handle or "")[:64],
                    str(extractor_used or "")[:32],
                    str(cookie_name or "")[:80],
                    max(0, int(files_count)),
                    max(0, int(total_bytes)),
                    max(0, int(encode_ms)),
                    max(0, int(total_ms)),
                    clean_err,
                ),
            )

            if author_id is not None:
                uid = int(author_id)
                ok_inc = 1 if success else 0
                fail_inc = 0 if success else 1
                files_inc = max(0, int(files_count)) if success else 0
                bytes_inc = max(0, int(total_bytes)) if success else 0
                self._conn.execute(
                    """
                    INSERT INTO users (
                        author_id, last_display_name, last_avatar_url, last_guild_id,
                        first_seen_ts, last_seen_ts, total_posts, failed_posts,
                        total_files, total_bytes, priority, is_blocked
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
                    ON CONFLICT(author_id) DO UPDATE SET
                        last_display_name = CASE WHEN excluded.last_display_name != '' THEN excluded.last_display_name ELSE users.last_display_name END,
                        last_avatar_url = CASE WHEN excluded.last_avatar_url != '' THEN excluded.last_avatar_url ELSE users.last_avatar_url END,
                        last_guild_id = COALESCE(excluded.last_guild_id, users.last_guild_id),
                        last_seen_ts = MAX(users.last_seen_ts, excluded.last_seen_ts),
                        total_posts = users.total_posts + excluded.total_posts,
                        failed_posts = users.failed_posts + excluded.failed_posts,
                        total_files = users.total_files + excluded.total_files,
                        total_bytes = users.total_bytes + excluded.total_bytes
                    """,
                    (
                        uid,
                        clean_name,
                        clean_avatar,
                        int(guild_id) if guild_id is not None else None,
                        now,
                        now,
                        ok_inc,
                        fail_inc,
                        files_inc,
                        bytes_inc,
                    ),
                )

            self._conn.commit()

    # ------------------------------------------------------------------
    # Audit Log
    # ------------------------------------------------------------------

    def log_audit(
        self,
        *,
        admin_user: str,
        client_ip: str,
        action: str,
        target: str = "",
        details: dict[str, Any] | None = None,
        ts: int | None = None,
    ) -> None:
        now = int(ts if ts is not None else time.time())
        details_str = json.dumps(details or {}, ensure_ascii=False)[:2000]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_log (ts, admin_user, client_ip, action, target, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    str(admin_user or "unknown")[:120],
                    str(client_ip or "")[:80],
                    str(action or "")[:80],
                    str(target or "")[:200],
                    details_str,
                ),
            )
            self._conn.commit()

    def list_audit(
        self,
        *,
        search: str = "",
        action: str = "",
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        safe_per_page = max(1, min(100, int(per_page)))
        where: list[str] = []
        params: list[Any] = []

        if action and action.strip():
            where.append("action = ?")
            params.append(action.strip())

        if search and search.strip():
            q = f"%{search.strip()}%"
            where.append("(admin_user LIKE ? OR target LIKE ? OR action LIKE ? OR details_json LIKE ?)")
            params.extend([q, q, q, q])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        with self._lock:
            total = int(
                self._conn.execute(f"SELECT COUNT(*) FROM audit_log {where_sql}", params).fetchone()[0]
            )
            total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
            safe_page = max(1, min(total_pages, int(page)))
            offset = (safe_page - 1) * safe_per_page

            rows = self._conn.execute(
                f"""
                SELECT id, ts, admin_user, client_ip, action, target, details_json
                FROM audit_log
                {where_sql}
                ORDER BY ts DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, safe_per_page, offset],
            ).fetchall()

            actions = [
                str(r[0])
                for r in self._conn.execute(
                    "SELECT DISTINCT action FROM audit_log ORDER BY action ASC"
                ).fetchall()
                if r[0]
            ]

        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                details = json.loads(r["details_json"]) if r["details_json"] else {}
            except json.JSONDecodeError:
                details = {}
            items.append({
                "id": int(r["id"]),
                "ts": int(r["ts"]),
                "admin_user": r["admin_user"],
                "client_ip": r["client_ip"],
                "action": r["action"],
                "target": r["target"],
                "details": details,
            })

        return {
            "items": items,
            "total": total,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
            "actions": actions,
        }

    # ------------------------------------------------------------------
    # Monitoring Queries & Aggregations
    # ------------------------------------------------------------------

    def _summarize_history_locked(self, since_ts: int | None) -> dict[str, Any]:
        where = "WHERE ts >= ?" if since_ts is not None else ""
        params = [since_ts] if since_ts is not None else []

        row = self._conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_attempts,
                COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0) AS success_posts,
                COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS failed_posts,
                COALESCE(SUM(CASE WHEN success = 1 THEN files_count ELSE 0 END), 0) AS total_files,
                COALESCE(SUM(CASE WHEN success = 1 THEN total_bytes ELSE 0 END), 0) AS total_bytes,
                COALESCE(SUM(CASE WHEN success = 1 AND extractor_used = 'gallery-dl' THEN 1 ELSE 0 END), 0) AS gallery_dl_count,
                COALESCE(SUM(CASE WHEN success = 1 AND extractor_used = 'yt-dlp' THEN 1 ELSE 0 END), 0) AS yt_dlp_count,
                COALESCE(AVG(CASE WHEN success = 1 THEN total_ms END), 0) AS avg_total_ms
            FROM post_history
            {where}
            """,
            params,
        ).fetchone()

        return {
            "total_attempts": int(row["total_attempts"]),
            "success_posts": int(row["success_posts"]),
            "failed_posts": int(row["failed_posts"]),
            "total_files": int(row["total_files"]),
            "total_bytes": int(row["total_bytes"]),
            "gallery_dl_count": int(row["gallery_dl_count"]),
            "yt_dlp_count": int(row["yt_dlp_count"]),
            "avg_total_ms": int(round(float(row["avg_total_ms"] or 0))),
        }

    def get_metrics(
        self,
        *,
        range_key: str = "1h",
        live_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_range = range_key if range_key in RANGE_SECONDS else "1h"
        now = int(time.time())
        since_ts = now - RANGE_SECONDS[safe_range]

        with self._lock:
            if safe_range == "7d":
                rows = self._conn.execute(
                    """
                    SELECT ts, cpu_pct, proc_cpu_pct, ram_used_bytes, ram_total_bytes, proc_rss_bytes,
                           disk_free_bytes, disk_total_bytes, posts_bytes, posts_count,
                           active_jobs, pending_jobs, active_encodes, active_cookies
                    FROM system_metrics
                    WHERE ts >= ?
                    ORDER BY ts ASC
                    """,
                    (since_ts,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT ts, cpu_pct, proc_cpu_pct, ram_used_bytes, ram_total_bytes, proc_rss_bytes,
                           disk_free_bytes, disk_total_bytes, posts_bytes, posts_count,
                           active_jobs, pending_jobs, active_encodes, active_cookies
                    FROM system_metrics
                    WHERE is_agg = 0 AND ts >= ?
                    ORDER BY ts ASC
                    """,
                    (since_ts,),
                ).fetchall()

            # Downsample gently to <= 240 points for crisp SVG/Canvas rendering on 24h/7d views
            max_points = 240
            raw_list = [dict(r) for r in rows]
            if len(raw_list) > max_points:
                step = len(raw_list) / max_points
                points = [raw_list[int(i * step)] for i in range(max_points - 1)]
                points.append(raw_list[-1])
            else:
                points = raw_list

            summary_24h = self._summarize_history_locked(now - 24 * 3600)
            summary_7d = self._summarize_history_locked(now - 7 * 24 * 3600)
            summary_all = self._summarize_history_locked(None)

            cookie_rows = self._conn.execute(
                """
                SELECT
                    cookie_name,
                    COUNT(*) AS total,
                    SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS ok_count
                FROM post_history
                WHERE ts >= ? AND cookie_name != ''
                GROUP BY cookie_name
                ORDER BY total DESC
                LIMIT 20
                """,
                (now - 7 * 24 * 3600,),
            ).fetchall()

            cookie_breakdown = [
                {
                    "cookie_name": r["cookie_name"],
                    "total": int(r["total"]),
                    "ok": int(r["ok_count"]),
                }
                for r in cookie_rows
            ]

        return {
            "range": safe_range,
            "points": points,
            "live": live_snapshot or self.get_cached_live_snapshot(),
            "summary": {
                "24h": summary_24h,
                "7d": summary_7d,
                "all": summary_all,
            },
            "cookie_breakdown": cookie_breakdown,
        }

    # ------------------------------------------------------------------
    # Users Listing (Joined With Current On-Disk Storage)
    # ------------------------------------------------------------------

    def list_users(
        self,
        *,
        disk_usage_by_user: dict[int, dict[str, int]],
        search: str = "",
        guild_id: int | None = None,
        sort: str = "bytes",
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        safe_per_page = max(1, min(100, int(per_page)))
        where: list[str] = []
        params: list[Any] = []

        if guild_id is not None:
            where.append("last_guild_id = ?")
            params.append(int(guild_id))

        if search and search.strip():
            q = f"%{search.strip()}%"
            where.append("(last_display_name LIKE ? OR CAST(author_id AS TEXT) LIKE ?)")
            params.extend([q, q])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        sort_map = {
            "bytes": "total_bytes DESC, total_posts DESC",
            "posts": "total_posts DESC, total_bytes DESC",
            "recent": "last_seen_ts DESC, total_posts DESC",
        }
        order_sql = sort_map.get(str(sort or "bytes").lower(), sort_map["bytes"])

        with self._lock:
            total = int(
                self._conn.execute(f"SELECT COUNT(*) FROM users {where_sql}", params).fetchone()[0]
            )
            total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
            safe_page = max(1, min(total_pages, int(page)))
            offset = (safe_page - 1) * safe_per_page

            rows = self._conn.execute(
                f"""
                SELECT
                    author_id, last_display_name, last_avatar_url, last_guild_id,
                    first_seen_ts, last_seen_ts, total_posts, failed_posts,
                    total_files, total_bytes, priority, is_blocked
                FROM users
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, safe_per_page, offset],
            ).fetchall()

            guilds = [
                int(r[0])
                for r in self._conn.execute(
                    "SELECT DISTINCT last_guild_id FROM users WHERE last_guild_id IS NOT NULL ORDER BY last_guild_id ASC"
                ).fetchall()
            ]

            totals_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS users_count,
                    COALESCE(SUM(total_posts), 0) AS sum_posts,
                    COALESCE(SUM(total_files), 0) AS sum_files,
                    COALESCE(SUM(total_bytes), 0) AS sum_bytes
                FROM users
                """
            ).fetchone()

        items: list[dict[str, Any]] = []
        for r in rows:
            uid = int(r["author_id"])
            disk_info = disk_usage_by_user.get(uid) or {"disk_posts": 0, "disk_bytes": 0}
            items.append({
                "author_id": str(uid),
                "display_name": r["last_display_name"] or f"User {uid}",
                "avatar_url": r["last_avatar_url"] or "",
                "guild_id": str(r["last_guild_id"]) if r["last_guild_id"] is not None else None,
                "first_seen_ts": int(r["first_seen_ts"]),
                "last_seen_ts": int(r["last_seen_ts"]),
                "total_posts": int(r["total_posts"]),
                "failed_posts": int(r["failed_posts"]),
                "total_files": int(r["total_files"]),
                "total_bytes": int(r["total_bytes"]),
                "disk_posts": int(disk_info["disk_posts"]),
                "disk_bytes": int(disk_info["disk_bytes"]),
                "priority": int(r["priority"]),
                "is_blocked": bool(r["is_blocked"]),
            })

        return {
            "items": items,
            "total": total,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
            "guilds": [str(g) for g in guilds],
            "totals": {
                "users_count": int(totals_row["users_count"]),
                "total_posts": int(totals_row["sum_posts"]),
                "total_files": int(totals_row["sum_files"]),
                "total_bytes": int(totals_row["sum_bytes"]),
            },
        }
