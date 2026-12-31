from __future__ import annotations

import asyncio
import ctypes
import gc
import json
import logging
import mimetypes
import os
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from app.config import Config

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".avif"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".mkv"}

# Minimum watchable video bitrate (kbps) for modern codecs (AV1/VP9/HEVC);
# below this threshold we skip attaching a broken/unreadable video to Discord.
MIN_WATCHABLE_VIDEO_KBPS = 120
PREVIEW_MAX_DIMENSION = 1600
RAM_WAIT_TIMEOUT_SEC = 90.0

# Progressive (max_dimension, fps) presets for converting X MP4-GIFs into real autoplaying .gif
GIF_CONVERSION_PRESETS: tuple[tuple[int, int], ...] = (
    (560, 20),
    (440, 15),
    (320, 12),
    (240, 10),
)

_LIBC_LOADED = False
_LIBC_HANDLE: Any | None = None


@dataclass
class MediaProbeInfo:
    media_type: str  # "image" | "gif" | "video"
    width: int
    height: int
    duration: float
    has_audio: bool
    size_bytes: int
    mime_type: str


@dataclass
class PreparedAttachment:
    original_filename: str
    media_type: str
    send_path: Path | None
    size_bytes: int
    compressed: bool = False
    skipped_too_large: bool = False


class EncodeCoordinator:
    """
    Coordinates heavy ffmpeg encoding concurrency via a semaphore (strictly nested inside
    channel_lock) and tracks active encodes so RAM-guard never self-deadlocks when idle.
    """

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self.semaphore = semaphore
        self.active_encodes: int = 0

    @asynccontextmanager
    async def acquire(self, min_free_ram_bytes: int) -> AsyncIterator[None]:
        async with self.semaphore:
            await wait_for_available_ram(
                min_free_ram_bytes,
                get_active_encodes=lambda: self.active_encodes,
            )
            self.active_encodes += 1
            try:
                yield
            finally:
                self.active_encodes = max(0, self.active_encodes - 1)


# ----------------------------------------------------------------------
# System RAM, glibc reclaim & CPU safeguards (Linux / Proxmox LXC)
# ----------------------------------------------------------------------

def reclaim_process_memory() -> bool:
    """Runs Python GC and asks glibc (Linux) to return free heap arenas to the OS."""
    gc.collect()
    if sys.platform != "linux":
        return False

    global _LIBC_LOADED, _LIBC_HANDLE
    if not _LIBC_LOADED:
        _LIBC_LOADED = True
        try:
            _LIBC_HANDLE = ctypes.CDLL("libc.so.6")
        except Exception:
            _LIBC_HANDLE = None

    if _LIBC_HANDLE is None:
        return False

    try:
        return bool(_LIBC_HANDLE.malloc_trim(0))
    except Exception:
        return False


def _read_meminfo_bytes() -> tuple[int | None, int | None]:
    """Returns (mem_available_bytes, mem_total_bytes) from /proc/meminfo."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None, None

    values_kb: dict[str, int] = {}
    try:
        with meminfo.open("r", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                tokens = parts[1].strip().split()
                if tokens and tokens[0].isdigit():
                    values_kb[key] = int(tokens[0])
    except OSError:
        return None, None

    mem_total = values_kb["MemTotal"] * 1024 if "MemTotal" in values_kb else None

    if "MemAvailable" in values_kb:
        mem_avail = values_kb["MemAvailable"] * 1024
    elif "MemFree" in values_kb:
        fallback_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
        mem_avail = fallback_kb * 1024
    else:
        mem_avail = None

    return mem_avail, mem_total


def _read_process_rss_bytes() -> int | None:
    """Reads current process VmRSS from /proc/self/status."""
    status_path = Path("/proc/self/status")
    if not status_path.is_file():
        return None
    try:
        with status_path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    tokens = line.split(":", 1)[1].strip().split()
                    if tokens and tokens[0].isdigit():
                        return int(tokens[0]) * 1024
    except OSError:
        return None
    return None


def _read_cgroup_v2_available_bytes(mem_total_bytes: int | None) -> int | None:
    """
    Returns cgroup v2 available RAM ONLY when memory.max is a finite limit
    strictly smaller than /proc/meminfo MemTotal (in Proxmox LXC memory.max is 'max').
    """
    cg_max_path = Path("/sys/fs/cgroup/memory.max")
    cg_cur_path = Path("/sys/fs/cgroup/memory.current")
    if not cg_max_path.is_file() or not cg_cur_path.is_file():
        return None

    try:
        raw_max = cg_max_path.read_text(encoding="utf-8").strip()
        if not raw_max.isdigit():
            return None
        cg_max = int(raw_max)
        if cg_max <= 0:
            return None
        if mem_total_bytes is not None and cg_max >= mem_total_bytes:
            return None

        raw_cur = cg_cur_path.read_text(encoding="utf-8").strip()
        if not raw_cur.isdigit():
            return None
        cg_cur = int(raw_cur)
    except OSError:
        return None

    inactive_file = 0
    cg_stat_path = Path("/sys/fs/cgroup/memory.stat")
    if cg_stat_path.is_file():
        try:
            with cg_stat_path.open("r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("inactive_file "):
                        tokens = line.split()
                        if len(tokens) >= 2 and tokens[1].isdigit():
                            inactive_file = int(tokens[1])
                        break
        except OSError:
            pass

    effective_used = max(0, cg_cur - inactive_file)
    return max(0, cg_max - effective_used)


def get_available_ram_bytes() -> int | None:
    """
    Reads available container RAM from /proc/meminfo (primary source via lxcfs).
    Incorporates cgroup v2 limit only if memory.max is a finite value < MemTotal.
    """
    mem_avail, mem_total = _read_meminfo_bytes()
    if mem_avail is None:
        return None

    cg_avail = _read_cgroup_v2_available_bytes(mem_total)
    if cg_avail is not None:
        return min(mem_avail, cg_avail)
    return mem_avail


def _format_ram_diagnostics(avail_bytes: int | None = None) -> str:
    mem_avail, mem_total = _read_meminfo_bytes()
    eff_avail = avail_bytes if avail_bytes is not None else mem_avail
    vm_rss = _read_process_rss_bytes()

    def _mb(val: int | None) -> str:
        return f"{val / (1024 ** 2):.1f} MiB" if val is not None else "n/a"

    return f"VmRSS={_mb(vm_rss)}, MemAvailable={_mb(eff_avail)}, MemTotal={_mb(mem_total)}"


async def wait_for_available_ram(
    min_free_ram_bytes: int,
    poll_interval: float = 2.0,
    timeout: float = RAM_WAIT_TIMEOUT_SEC,
    get_active_encodes: Callable[[], int] | None = None,
) -> bool:
    """
    Checks available RAM once before starting a heavy encode:
    - If below threshold, reclaims process memory (gc + malloc_trim) and re-checks /proc/meminfo.
    - If no other encode is active in the bot, logs diagnostics and proceeds immediately
      (avoiding pointless 900s self-deadlocks).
    - If another encode is active, waits up to `timeout` seconds (60-120s) for RAM to recover.
    """
    if min_free_ram_bytes <= 0:
        return True

    avail = get_available_ram_bytes()
    if avail is None or avail >= min_free_ram_bytes:
        return True

    # Reclaim arenas/GC before deciding whether to wait
    reclaim_process_memory()
    avail = get_available_ram_bytes()
    if avail is None or avail >= min_free_ram_bytes:
        logger.info(
            "RAM recovered after reclaim (%.1f MiB available >= %.0f MiB threshold).",
            (avail or 0) / (1024 ** 2),
            min_free_ram_bytes / (1024 ** 2),
        )
        return True

    active_encodes = get_active_encodes() if get_active_encodes is not None else 0
    if active_encodes <= 0:
        logger.warning(
            "Low RAM before encode (threshold=%.0f MiB), active_encodes=0 — "
            "proceeding without wait (%s).",
            min_free_ram_bytes / (1024 ** 2),
            _format_ram_diagnostics(avail),
        )
        return False

    clamped_timeout = max(60.0, min(120.0, float(timeout)))
    deadline = asyncio.get_running_loop().time() + clamped_timeout
    logger.warning(
        "Low RAM before encode (threshold=%.0f MiB, active_encodes=%d) — "
        "waiting up to %.0fs (%s).",
        min_free_ram_bytes / (1024 ** 2),
        active_encodes,
        clamped_timeout,
        _format_ram_diagnostics(avail),
    )

    while True:
        await asyncio.sleep(poll_interval)
        avail = get_available_ram_bytes()
        if avail is None or avail >= min_free_ram_bytes:
            logger.info(
                "RAM recovered (%.1f MiB available) — starting encode.",
                (avail or 0) / (1024 ** 2),
            )
            return True

        active_encodes = get_active_encodes() if get_active_encodes is not None else 0
        if active_encodes <= 0:
            reclaim_process_memory()
            avail = get_available_ram_bytes()
            if avail is None or avail >= min_free_ram_bytes:
                logger.info(
                    "RAM recovered after competing encode finished (%.1f MiB available).",
                    (avail or 0) / (1024 ** 2),
                )
                return True
            logger.warning(
                "Competing encode finished, but RAM is still below %.0f MiB — "
                "proceeding (%s).",
                min_free_ram_bytes / (1024 ** 2),
                _format_ram_diagnostics(avail),
            )
            return False

        if asyncio.get_running_loop().time() >= deadline:
            logger.warning(
                "Timed out after %.0fs waiting for %.0f MiB free RAM — "
                "proceeding cautiously (%s).",
                clamped_timeout,
                min_free_ram_bytes / (1024 ** 2),
                _format_ram_diagnostics(avail),
            )
            return False


def _compute_ffmpeg_threads(config: Config) -> int:
    cpus = os.cpu_count() or 2
    per_encode = max(1, cpus // max(1, config.max_concurrent_encodes))
    return min(4, per_encode)


def _with_low_priority(cmd: list[str]) -> list[str]:
    if os.name == "posix" and shutil.which("nice"):
        return ["nice", "-n", "10", *cmd]
    return cmd


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await proc.communicate()
    except Exception:
        pass


async def _run_cmd(cmd: list[str], timeout: float = 600.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _kill_and_reap(proc)
        return -1, "", f"Process timed out after {int(timeout)}s"
    except asyncio.CancelledError:
        await _kill_and_reap(proc)
        raise

    return (
        proc.returncode or 0,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


async def _run_image_worker(
    tasks: list[dict[str, Any]],
    timeout: float = 180.0,
) -> list[dict[str, Any]]:
    """
    Executes a batch of Pillow tasks inside a short-lived subprocess (`python -m app.image_worker`)
    so all decoded rasters and glibc arenas are returned to the OS immediately on exit.
    """
    if not tasks:
        return []

    cmd = _with_low_priority([sys.executable, "-m", "app.image_worker"])
    payload_bytes = json.dumps({"tasks": tasks}, ensure_ascii=False).encode("utf-8")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(input=payload_bytes), timeout=timeout)
    except asyncio.TimeoutError:
        await _kill_and_reap(proc)
        logger.warning("image_worker timed out after %ds (%d task(s)).", int(timeout), len(tasks))
        return [{"index": i, "ok": False, "size_bytes": 0, "error": "image_worker timed out"} for i in range(len(tasks))]
    except asyncio.CancelledError:
        await _kill_and_reap(proc)
        raise

    stderr_text = err_b.decode("utf-8", errors="replace").strip()
    stdout_text = out_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not stdout_text:
        logger.warning(
            "image_worker exited with rc=%s: %s",
            proc.returncode,
            stderr_text[-300:] or "empty stdout",
        )
        return [{"index": i, "ok": False, "size_bytes": 0, "error": stderr_text or "worker failed"} for i in range(len(tasks))]

    try:
        parsed = json.loads(stdout_text)
        results = parsed.get("results") if isinstance(parsed, dict) else None
        if not isinstance(results, list):
            raise ValueError("Missing 'results' list")
        return results
    except Exception as exc:
        logger.warning("Failed to parse image_worker JSON output: %s", exc)
        return [{"index": i, "ok": False, "size_bytes": 0, "error": str(exc)} for i in range(len(tasks))]


def _is_inside_dir(path: Path, parent_dir: Path) -> bool:
    try:
        return path.resolve().is_relative_to(parent_dir.resolve())
    except OSError:
        return False


# ----------------------------------------------------------------------
# Media probing & WebP preview/poster generation (no JPEG banding)
# ----------------------------------------------------------------------

def _probe_image_sync(file_path: Path) -> tuple[int, int, bool]:
    """Lazily reads image dimensions from headers and swaps (w, h) on EXIF orientation 5..8."""
    with Image.open(file_path) as img:
        w, h = img.size
        is_animated = bool(getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1)
        orientation: Any = None
        try:
            exif = img.getexif()
            if exif:
                orientation = exif.get(274)
        except Exception:
            orientation = None
        if orientation in {5, 6, 7, 8}:
            w, h = h, w
        return w, h, is_animated


async def _probe_video(file_path: Path) -> tuple[int, int, float, bool]:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
        str(file_path),
    ]
    code, stdout, _ = await _run_cmd(cmd, timeout=30.0)
    if code != 0 or not stdout.strip():
        return 0, 0, 0.0, False

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return 0, 0, 0.0, False

    width = 0
    height = 0
    has_audio = False
    duration = 0.0

    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and width == 0:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            rotation = 0
            tags = stream.get("tags") or {}
            if "rotate" in tags:
                try:
                    rotation = abs(int(tags["rotate"])) % 360
                except (TypeError, ValueError):
                    rotation = 0
            for side in stream.get("side_data_list") or []:
                if "rotation" in side:
                    try:
                        rotation = abs(int(side["rotation"])) % 360
                    except (TypeError, ValueError):
                        pass
            if rotation in (90, 270):
                width, height = height, width
            if duration <= 0.0:
                try:
                    duration = float(stream.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass
        elif codec_type == "audio":
            has_audio = True

    return width, height, max(0.0, duration), has_audio


async def probe_media(file_path: Path, is_gif_hint: bool = False) -> MediaProbeInfo:
    size_bytes = file_path.stat().st_size
    ext = file_path.suffix.lower()
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

    if ext == ".gif":
        w, h, _ = await asyncio.to_thread(_probe_image_sync, file_path)
        return MediaProbeInfo(
            media_type="gif",
            width=w,
            height=h,
            duration=0.0,
            has_audio=False,
            size_bytes=size_bytes,
            mime_type="image/gif",
        )

    if ext in IMAGE_EXTENSIONS:
        w, h, is_animated = await asyncio.to_thread(_probe_image_sync, file_path)
        return MediaProbeInfo(
            media_type="gif" if is_animated else "image",
            width=w,
            height=h,
            duration=0.0,
            has_audio=False,
            size_bytes=size_bytes,
            mime_type=mime_type,
        )

    w, h, duration, has_audio = await _probe_video(file_path)
    is_gif = is_gif_hint or (not has_audio and 0.0 < duration <= 12.0)
    return MediaProbeInfo(
        media_type="gif" if is_gif else "video",
        width=w,
        height=h,
        duration=duration,
        has_audio=has_audio,
        size_bytes=size_bytes,
        mime_type=mime_type if mime_type != "application/octet-stream" else "video/mp4",
    )


async def _extract_video_poster_png(
    video_path: Path,
    tmp_png: Path,
    duration: float,
) -> bool:
    """Extracts a single poster frame to PNG via ffmpeg (converted to WebP in batch by image_worker)."""
    seek_sec = min(0.5, duration / 2.0) if duration > 0.2 else 0.0
    cmd = _with_low_priority([
        "ffmpeg", "-y",
        "-ss", f"{seek_sec:.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", f"scale='min(iw,{PREVIEW_MAX_DIMENSION})':'min(ih,{PREVIEW_MAX_DIMENSION})':force_original_aspect_ratio=decrease",
        str(tmp_png),
    ])
    code, _, _ = await _run_cmd(cmd, timeout=45.0)
    if code == 0 and tmp_png.is_file() and tmp_png.stat().st_size > 0:
        return True

    cmd_retry = _with_low_priority([
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-frames:v", "1",
        str(tmp_png),
    ])
    code, _, _ = await _run_cmd(cmd_retry, timeout=45.0)
    if code == 0 and tmp_png.is_file() and tmp_png.stat().st_size > 0:
        return True

    tmp_png.unlink(missing_ok=True)
    return False


async def process_downloaded_media(
    folder_path: Path,
    raw_files: list[Path],
    config: Config,
    gif_filenames: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Probes all downloaded originals and builds lightweight WebP previews/posters
    inside folder_path/.previews using a single isolated `app.image_worker` subprocess per post.
    """
    gif_hints = gif_filenames or set()
    previews_dir = folder_path / ".previews"
    previews_dir.mkdir(exist_ok=True)

    files_meta: list[dict[str, Any]] = []
    worker_tasks: list[dict[str, Any]] = []
    worker_targets: list[tuple[int, str, Path]] = []
    temp_pngs: list[Path] = []

    try:
        for index, file_path in enumerate(raw_files, start=1):
            info = await probe_media(file_path, is_gif_hint=(file_path.name in gif_hints))
            preview_path = previews_dir / f"{file_path.stem}.webp"
            meta_idx = len(files_meta)

            files_meta.append({
                "index": index,
                "filename": file_path.name,
                "type": info.media_type,
                "preview": None,
                "width": info.width,
                "height": info.height,
                "duration": round(info.duration, 2),
                "has_audio": info.has_audio,
                "size_bytes": info.size_bytes,
                "mime_type": info.mime_type,
                "is_mp4_gif": info.media_type == "gif" and file_path.suffix.lower() in VIDEO_EXTENSIONS,
            })

            ext = file_path.suffix.lower()
            if ext in IMAGE_EXTENSIONS or ext == ".gif":
                worker_tasks.append({
                    "op": "preview",
                    "src": str(file_path),
                    "dest": str(preview_path),
                    "quality": config.preview_quality,
                    "max_dimension": PREVIEW_MAX_DIMENSION,
                })
                worker_targets.append((meta_idx, file_path.name, preview_path))
            else:
                tmp_png = preview_path.with_suffix(".tmp.png")
                temp_pngs.append(tmp_png)
                if await _extract_video_poster_png(file_path, tmp_png, info.duration):
                    worker_tasks.append({
                        "op": "preview",
                        "src": str(tmp_png),
                        "dest": str(preview_path),
                        "quality": config.preview_quality,
                        "max_dimension": PREVIEW_MAX_DIMENSION,
                    })
                    worker_targets.append((meta_idx, file_path.name, preview_path))

        if worker_tasks:
            results = await _run_image_worker(worker_tasks)
            results_by_idx = {int(r.get("index", -1)): r for r in results if isinstance(r, dict)}
            for task_idx, (meta_idx, filename, preview_path) in enumerate(worker_targets):
                res = results_by_idx.get(task_idx)
                if res and res.get("ok") and preview_path.is_file() and preview_path.stat().st_size > 0:
                    files_meta[meta_idx]["preview"] = f".previews/{preview_path.name}"
                else:
                    err_msg = res.get("error") if isinstance(res, dict) else "unknown error"
                    logger.warning("Failed to build WebP preview for %s: %s", filename, err_msg)
    finally:
        for tmp_png in temp_pngs:
            tmp_png.unlink(missing_ok=True)

    return files_meta


# ----------------------------------------------------------------------
# Discord attachment preparation (autoplaying GIFs, modern codecs, size re-check)
# ----------------------------------------------------------------------

def _normalize_preset_for_codec(codec: str, raw_preset: str) -> str:
    """Maps generic or cross-codec preset names safely to the active encoder."""
    p = raw_preset.strip().lower()

    if codec == "libsvtav1":
        if p.isdigit():
            return str(max(0, min(13, int(p))))
        mapping = {
            "veryslow": "2",
            "slower": "4",
            "slow": "5",
            "medium": "6",
            "fast": "8",
            "faster": "10",
            "veryfast": "11",
        }
        return mapping.get(p, "4")

    if codec == "libvpx-vp9":
        if p.isdigit():
            return str(max(0, min(5, int(p))))
        mapping = {
            "veryslow": "0",
            "slower": "1",
            "slow": "2",
            "medium": "3",
            "fast": "4",
            "faster": "5",
        }
        return mapping.get(p, "1")

    valid_x265 = {
        "ultrafast", "superfast", "veryfast", "faster",
        "fast", "medium", "slow", "slower", "veryslow",
    }
    if p in valid_x265:
        return p
    if p.isdigit():
        num = int(p)
        if num <= 2:
            return "veryslow"
        if num <= 4:
            return "slower"
        if num <= 6:
            return "slow"
        if num <= 8:
            return "medium"
        return "fast"
    return "slower"


def _select_max_video_dimension(video_kbps: int) -> int | None:
    if video_kbps >= 1400:
        return 1080
    if video_kbps >= 650:
        return 720
    if video_kbps >= 280:
        return 480
    return 360


async def _convert_gif_for_discord(
    src_path: Path,
    temp_job_dir: Path,
    max_file_size_bytes: int,
    config: Config,
) -> Path | None:
    """
    Converts X MP4-GIFs (or oversized GIFs) into real looping .gif files so Discord
    autoplays them inline instead of rendering a click-to-play video player.
    """
    temp_job_dir.mkdir(parents=True, exist_ok=True)
    dest_path = temp_job_dir / f"{src_path.stem}.gif"
    threads = _compute_ffmpeg_threads(config)

    for max_dim, fps in GIF_CONVERSION_PRESETS:
        vf = (
            f"fps={fps},"
            f"scale='min(iw,{max_dim})':'min(ih,{max_dim})':force_original_aspect_ratio=decrease:flags=lanczos,"
            f"split[s0][s1];"
            f"[s0]palettegen=stats_mode=diff[p];"
            f"[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
        )
        cmd = _with_low_priority([
            "ffmpeg", "-y",
            "-i", str(src_path),
            "-vf", vf,
            "-loop", "0",
            "-threads", str(threads),
            str(dest_path),
        ])
        code, _, stderr = await _run_cmd(cmd, timeout=180.0)
        if code != 0 or not dest_path.is_file() or dest_path.stat().st_size == 0:
            logger.warning("GIF conversion failed (%dpx/%dfps) for %s: %s", max_dim, fps, src_path.name, stderr.strip()[-200:])
            dest_path.unlink(missing_ok=True)
            return None

        final_size = dest_path.stat().st_size
        if final_size <= max_file_size_bytes:
            logger.info(
                "Prepared autoplaying GIF for %s (%dpx @ %dfps -> %.2f MB)",
                src_path.name,
                max_dim,
                fps,
                final_size / (1024 ** 2),
            )
            return dest_path

        logger.info(
            "Converted GIF %s (%dpx @ %dfps) is %.2f MB (> %.2f MB limit) — trying smaller preset.",
            src_path.name,
            max_dim,
            fps,
            final_size / (1024 ** 2),
            max_file_size_bytes / (1024 ** 2),
        )
        dest_path.unlink(missing_ok=True)

    return None


async def _encode_video_attempt(
    src_path: Path,
    dest_path: Path,
    codec: str,
    preset: str,
    video_kbps: int,
    audio_kbps: int,
    has_audio: bool,
    max_dim: int | None,
    threads: int,
) -> bool:
    vf_filters: list[str] = []
    if max_dim is not None:
        vf_filters.append(
            f"scale=w='min(iw,{max_dim})':h='min(ih,{max_dim})':force_original_aspect_ratio=decrease"
        )
    vf_filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    cmd: list[str] = [
        "ffmpeg", "-y",
        "-i", str(src_path),
        "-vf", ",".join(vf_filters),
        "-pix_fmt", "yuv420p",
        "-threads", str(threads),
    ]

    maxrate_kbps = max(video_kbps, int(video_kbps * 1.25))
    bufsize_kbps = max(video_kbps * 2, int(video_kbps * 2.0))

    if codec == "libsvtav1":
        cmd.extend([
            "-c:v", "libsvtav1",
            "-preset", preset,
            "-svtav1-params", f"lp={threads}",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{bufsize_kbps}k",
        ])
    elif codec == "libvpx-vp9":
        cmd.extend([
            "-c:v", "libvpx-vp9",
            "-cpu-used", preset,
            "-row-mt", "1",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{bufsize_kbps}k",
        ])
    else:  # libx265
        cmd.extend([
            "-c:v", "libx265",
            "-preset", preset,
            "-tag:v", "hvc1",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{bufsize_kbps}k",
        ])

    if has_audio and audio_kbps > 0:
        if codec == "libvpx-vp9":
            cmd.extend(["-c:a", "libopus", "-b:a", f"{audio_kbps}k"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", f"{audio_kbps}k"])
    else:
        cmd.append("-an")

    if dest_path.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])

    cmd.append(str(dest_path))

    code, _, stderr = await _run_cmd(_with_low_priority(cmd), timeout=900.0)
    if code != 0 or not dest_path.is_file() or dest_path.stat().st_size == 0:
        logger.warning("ffmpeg (%s) encode failed for %s: %s", codec, src_path.name, stderr.strip()[-300:])
        dest_path.unlink(missing_ok=True)
        return False
    return True


async def _compress_video_for_discord(
    src_path: Path,
    temp_job_dir: Path,
    meta_item: dict[str, Any],
    max_file_size_bytes: int,
    config: Config,
) -> Path | None:
    """
    Compresses a video into temp_job_dir using the configured modern codec & preset.
    Re-verifies final byte size and performs a tighter retry if single-pass VBR overshoots.
    Returns None if the clip is too long to fit without destroying visual clarity.
    """
    duration = float(meta_item.get("duration") or 0.0)
    has_audio = bool(meta_item.get("has_audio", False))
    if duration <= 0.0:
        _, _, duration, has_audio = await _probe_video(src_path)
    if duration <= 0.0:
        duration = 10.0

    codec = config.video_codec
    preset = _normalize_preset_for_codec(codec, config.video_preset)
    out_ext = ".webm" if codec == "libvpx-vp9" else ".mp4"
    temp_job_dir.mkdir(parents=True, exist_ok=True)
    dest_path = temp_job_dir / f"{src_path.stem}_compressed{out_ext}"
    threads = _compute_ffmpeg_threads(config)

    for attempt_idx, budget_ratio in enumerate((0.92, 0.74), start=1):
        target_bits = max_file_size_bytes * 8 * budget_ratio
        total_kbps = int(target_bits / duration / 1000.0)

        if has_audio:
            if total_kbps >= 600:
                audio_kbps = 96
            elif total_kbps >= 300:
                audio_kbps = 64
            else:
                audio_kbps = 48
        else:
            audio_kbps = 0

        video_kbps = total_kbps - audio_kbps
        if video_kbps < MIN_WATCHABLE_VIDEO_KBPS:
            logger.info(
                "Skipping Discord attachment for %s: duration=%.1fs requires %d kbps (< %d kbps minimum).",
                src_path.name,
                duration,
                video_kbps,
                MIN_WATCHABLE_VIDEO_KBPS,
            )
            dest_path.unlink(missing_ok=True)
            return None

        max_dim = _select_max_video_dimension(video_kbps)
        if attempt_idx == 2 and max_dim is not None and max_dim > 480:
            max_dim = 480

        logger.info(
            "Encoding %s (attempt %d): codec=%s preset=%s target=%dkbps audio=%dkbps max_dim=%s",
            src_path.name,
            attempt_idx,
            codec,
            preset,
            video_kbps,
            audio_kbps,
            max_dim,
        )
        ok = await _encode_video_attempt(
            src_path=src_path,
            dest_path=dest_path,
            codec=codec,
            preset=preset,
            video_kbps=video_kbps,
            audio_kbps=audio_kbps,
            has_audio=has_audio,
            max_dim=max_dim,
            threads=threads,
        )
        if not ok:
            continue

        final_size = dest_path.stat().st_size
        if 0 < final_size <= max_file_size_bytes:
            return dest_path

        logger.warning(
            "Encoded %s is %d bytes (> %d limit) on attempt %d — retrying tighter bitrate.",
            src_path.name,
            final_size,
            max_file_size_bytes,
            attempt_idx,
        )
        dest_path.unlink(missing_ok=True)

    return None


async def prepare_discord_attachments(
    folder_path: Path,
    files_meta: list[dict[str, Any]],
    max_file_size_bytes: int,
    config: Config,
    temp_job_dir: Path,
    encode_coordinator: EncodeCoordinator | None = None,
) -> list[PreparedAttachment]:
    """
    Prepares all files for Discord while avoiding unnecessary copies into temp_job_dir:
    - Originals that already fit safe_limit and need no conversion are referenced directly
      (folder_path is protected via storage.active_folders until upload completes).
    - Converts X MP4-GIFs (and oversized GIFs) and oversized videos inside temp_job_dir,
      guarded by encode_coordinator (semaphore + single RAM check before encoding).
    - Compresses oversized static images in a single isolated `app.image_worker` batch.
    - Final size verification unlinks ONLY files located inside temp_job_dir.
    """
    safe_limit = max(1024 * 1024, max_file_size_bytes - (128 * 1024))

    @asynccontextmanager
    async def _encode_slot() -> AsyncIterator[None]:
        if encode_coordinator is not None:
            async with encode_coordinator.acquire(config.min_free_ram_bytes):
                yield
        else:
            await wait_for_available_ram(config.min_free_ram_bytes)
            yield

    existing_items: list[tuple[dict[str, Any], Path, int]] = []
    for item in files_meta:
        filename = str(item["filename"])
        src_path = folder_path / filename
        if not src_path.is_file():
            continue
        existing_items.append((item, src_path, src_path.stat().st_size))

    prepared_slots: list[PreparedAttachment | None] = [None] * len(existing_items)
    oversized_image_jobs: list[tuple[int, str, Path, Path]] = []

    for slot_idx, (item, src_path, orig_size) in enumerate(existing_items):
        filename = str(item["filename"])
        media_type = str(item.get("type") or "image")

        # GIFs: convert X MP4-GIFs (and oversized GIFs) into real .gif so Discord autoplays them
        if media_type == "gif":
            if src_path.suffix.lower() == ".gif" and 0 < orig_size <= safe_limit:
                prepared_slots[slot_idx] = PreparedAttachment(
                    original_filename=filename,
                    media_type=media_type,
                    send_path=src_path,
                    size_bytes=orig_size,
                    compressed=False,
                    skipped_too_large=False,
                )
                continue

            async with _encode_slot():
                gif_path = await _convert_gif_for_discord(
                    src_path=src_path,
                    temp_job_dir=temp_job_dir,
                    max_file_size_bytes=safe_limit,
                    config=config,
                )
            if gif_path is not None:
                prepared_slots[slot_idx] = PreparedAttachment(
                    original_filename=filename,
                    media_type=media_type,
                    send_path=gif_path,
                    size_bytes=gif_path.stat().st_size,
                    compressed=True,
                    skipped_too_large=False,
                )
                continue

            # Fallback if GIF could not fit under Discord's limit: send original MP4 or compress as video
            if src_path.suffix.lower() in VIDEO_EXTENSIONS and 0 < orig_size <= safe_limit:
                prepared_slots[slot_idx] = PreparedAttachment(
                    original_filename=filename,
                    media_type=media_type,
                    send_path=src_path,
                    size_bytes=orig_size,
                    compressed=False,
                    skipped_too_large=False,
                )
                continue

            async with _encode_slot():
                compressed_path = await _compress_video_for_discord(
                    src_path=src_path,
                    temp_job_dir=temp_job_dir,
                    meta_item=item,
                    max_file_size_bytes=safe_limit,
                    config=config,
                )
            prepared_slots[slot_idx] = PreparedAttachment(
                original_filename=filename,
                media_type=media_type,
                send_path=compressed_path,
                size_bytes=compressed_path.stat().st_size if compressed_path else 0,
                compressed=compressed_path is not None,
                skipped_too_large=compressed_path is None,
            )
            continue

        # Standard images & videos fitting within Discord limit -> send original directly without copy
        if 0 < orig_size <= safe_limit:
            prepared_slots[slot_idx] = PreparedAttachment(
                original_filename=filename,
                media_type=media_type,
                send_path=src_path,
                size_bytes=orig_size,
                compressed=False,
                skipped_too_large=False,
            )
            continue

        # Oversized static image -> queue for single batch compression in app.image_worker
        if media_type == "image":
            webp_dest = temp_job_dir / f"{src_path.stem}.webp"
            oversized_image_jobs.append((slot_idx, filename, src_path, webp_dest))
            continue

        # Oversized video -> encode via configured modern video codec
        async with _encode_slot():
            compressed_path = await _compress_video_for_discord(
                src_path=src_path,
                temp_job_dir=temp_job_dir,
                meta_item=item,
                max_file_size_bytes=safe_limit,
                config=config,
            )
        prepared_slots[slot_idx] = PreparedAttachment(
            original_filename=filename,
            media_type=media_type,
            send_path=compressed_path,
            size_bytes=compressed_path.stat().st_size if compressed_path else 0,
            compressed=compressed_path is not None,
            skipped_too_large=compressed_path is None,
        )

    # Batch-compress all oversized static images in a single short-lived subprocess
    if oversized_image_jobs:
        temp_job_dir.mkdir(parents=True, exist_ok=True)
        worker_tasks = [
            {
                "op": "compress",
                "src": str(src_path),
                "dest": str(webp_dest),
                "max_bytes": safe_limit,
            }
            for _, _, src_path, webp_dest in oversized_image_jobs
        ]
        results = await _run_image_worker(worker_tasks)
        results_by_idx = {int(r.get("index", -1)): r for r in results if isinstance(r, dict)}

        for task_idx, (slot_idx, filename, _, webp_dest) in enumerate(oversized_image_jobs):
            res = results_by_idx.get(task_idx)
            if (
                res
                and res.get("ok")
                and webp_dest.is_file()
                and 0 < webp_dest.stat().st_size <= safe_limit
            ):
                prepared_slots[slot_idx] = PreparedAttachment(
                    original_filename=filename,
                    media_type="image",
                    send_path=webp_dest,
                    size_bytes=webp_dest.stat().st_size,
                    compressed=True,
                    skipped_too_large=False,
                )
            else:
                if _is_inside_dir(webp_dest, temp_job_dir):
                    webp_dest.unlink(missing_ok=True)
                prepared_slots[slot_idx] = PreparedAttachment(
                    original_filename=filename,
                    media_type="image",
                    send_path=None,
                    size_bytes=0,
                    compressed=False,
                    skipped_too_large=True,
                )

    # Final safety verification pass before returning files to Discord sender
    verified: list[PreparedAttachment] = []
    for att in prepared_slots:
        if att is None:
            continue
        if att.send_path is not None:
            if not att.send_path.is_file():
                verified.append(
                    PreparedAttachment(
                        original_filename=att.original_filename,
                        media_type=att.media_type,
                        send_path=None,
                        size_bytes=0,
                        compressed=False,
                        skipped_too_large=True,
                    )
                )
                continue
            actual_size = att.send_path.stat().st_size
            if actual_size <= 0 or actual_size > max_file_size_bytes:
                logger.warning(
                    "Final size check rejected %s (%d bytes > %d limit).",
                    att.send_path.name,
                    actual_size,
                    max_file_size_bytes,
                )
                # CRITICAL: never delete originals in folder_path; unlink only files inside temp_job_dir
                if _is_inside_dir(att.send_path, temp_job_dir):
                    att.send_path.unlink(missing_ok=True)
                verified.append(
                    PreparedAttachment(
                        original_filename=att.original_filename,
                        media_type=att.media_type,
                        send_path=None,
                        size_bytes=0,
                        compressed=False,
                        skipped_too_large=True,
                    )
                )
                continue
            att.size_bytes = actual_size
        verified.append(att)

    return verified