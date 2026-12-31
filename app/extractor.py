from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp

from app.config import Config
from app.cookies import (
    AttemptOutcome,
    CookieErrorKind,
    CookieForbiddenPostError,
    CookieOperationError,
    CookiePool,
    NoValidCookiesError,
    classify_cookie_error,
    parse_ratelimit_wait_seconds,
)

logger = logging.getLogger(__name__)

# Matches X/Twitter links and common mirror domains (including optional <...> wrappers)
X_URL_REGEX = re.compile(
    r"<?https?://(?:(?:www|mobile|m)\.)?"
    r"(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com|twittpr\.com|girlcockx\.com|xcancel\.com)"
    r"/(?:(?P<user>[A-Za-z0-9_]{1,32}|i/web)|i)/status(?:es)?/(?P<tweet_id>\d+)(?:[^\s<>]*)?>?",
    re.IGNORECASE,
)

# Matches any HTTP(S) URL (including optional Discord <...> suppression brackets)
ANY_URL_REGEX = re.compile(r"<?https?://[^\s<>]+>?", re.IGNORECASE)

MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".avif",
    ".mp4", ".webm", ".mov", ".m4v", ".mkv",
}

CONTENT_TYPE_EXT_MAP: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-m4v": ".m4v",
    "video/x-matroska": ".mkv",
}

REJECTED_CONTENT_TYPE_SUBSTRINGS = (
    "mpegurl",
    "dash+xml",
    "text/html",
    "application/json",
    "text/plain",
)

CDN_CHUNK_SIZE = 64 * 1024
CDN_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class ExtractionError(RuntimeError):
    """Raised when media cannot be extracted from an X post."""


class _CDNDownloadError(RuntimeError):
    """Internal error signaling that direct CDN download failed and yt-dlp fallback should run."""


@dataclass
class MessageAnalysis:
    x_urls: list[str]
    user_comment: str
    text_length_without_urls: int
    exceeds_limit: bool


@dataclass
class PostStats:
    likes: int | None = None
    retweets: int | None = None
    replies: int | None = None
    views: int | None = None
    bookmarks: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {
            "likes": self.likes,
            "retweets": self.retweets,
            "replies": self.replies,
            "views": self.views,
            "bookmarks": self.bookmarks,
        }


@dataclass
class ExtractedPost:
    original_url: str
    tweet_id: str
    author_name: str
    author_handle: str
    post_text: str
    stats: PostStats
    stats_fetched_at_ts: int
    files: list[Path]
    gif_filenames: set[str] = field(default_factory=set)
    quoted_media: bool = False
    quoted_author_name: str | None = None
    quoted_author_handle: str | None = None
    quoted_url: str | None = None
    extractor_used: str = "gallery-dl"
    cookie_used: str = ""


def normalize_x_url(raw_url: str) -> str:
    """Converts any X/Twitter mirror URL into canonical https://x.com/<user>/status/<id>."""
    cleaned = raw_url.strip().strip("<>")
    match = X_URL_REGEX.search(cleaned)
    if not match:
        return cleaned
    user = match.group("user") or "i"
    if user.lower() == "i/web":
        user = "i"
    tweet_id = match.group("tweet_id")
    return f"https://x.com/{user}/status/{tweet_id}"


def extract_x_urls(text: str) -> list[str]:
    """Returns deduplicated canonical X status URLs in order of appearance."""
    seen_ids: set[str] = set()
    urls: list[str] = []
    for match in X_URL_REGEX.finditer(text):
        tweet_id = match.group("tweet_id")
        if tweet_id in seen_ids:
            continue
        seen_ids.add(tweet_id)
        urls.append(normalize_x_url(match.group(0)))
    return urls


def _clean_whitespace(text: str) -> str:
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty).strip()


def analyze_user_message(text: str, max_comment_length: int) -> MessageAnalysis:
    """
    Analyzes a Discord message per TZ 4.2:
    - Extracts canonical X URLs.
    - Checks remaining text length after temporarily stripping ALL URLs (including non-X URLs).
    - Builds the publishable user_comment by stripping ONLY X/mirror URLs (preserving external URLs).
    """
    x_urls = extract_x_urls(text)
    if not x_urls:
        return MessageAnalysis(
            x_urls=[],
            user_comment="",
            text_length_without_urls=0,
            exceeds_limit=False,
        )

    text_without_any_urls = _clean_whitespace(ANY_URL_REGEX.sub(" ", text))
    effective_length = len(text_without_any_urls)
    exceeds_limit = effective_length > max_comment_length

    comment_with_external_urls = _clean_whitespace(X_URL_REGEX.sub(" ", text))
    return MessageAnalysis(
        x_urls=x_urls,
        user_comment=comment_with_external_urls,
        text_length_without_urls=effective_length,
        exceeds_limit=exceeds_limit,
    )


def _proxy_for_cli(proxy_url: str | None) -> str | None:
    """Uses socks5h:// for CLI tools so DNS resolution also routes through Xray/SOCKS5."""
    if not proxy_url:
        return None
    if proxy_url.startswith("socks5://"):
        return "socks5h://" + proxy_url[len("socks5://"):]
    return proxy_url


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def _first_non_none(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        val = mapping.get(key)
        if val is not None:
            return val
    return None


def _parse_gallery_dl_meta(meta: dict[str, Any]) -> dict[str, Any]:
    author = meta.get("author") if isinstance(meta.get("author"), dict) else {}
    user = meta.get("user") if isinstance(meta.get("user"), dict) else {}
    src_author = author if author.get("name") or author.get("nick") else user

    handle = str(src_author.get("name") or "").strip().lstrip("@")
    display_name = str(src_author.get("nick") or handle or "Unknown").strip()
    content = str(meta.get("content") or "").strip()

    stats = PostStats(
        likes=_safe_int(_first_non_none(meta, "favorite_count", "like_count")),
        retweets=_safe_int(meta.get("retweet_count")),
        replies=_safe_int(meta.get("reply_count")),
        views=_safe_int(_first_non_none(meta, "view_count", "views")),
        bookmarks=_safe_int(meta.get("bookmark_count")),
    )

    return {
        "tweet_id": str(meta.get("tweet_id") or "").strip(),
        "author_name": display_name,
        "author_handle": handle,
        "post_text": content,
        "stats": stats,
    }


def _is_direct_cdn_url(url: str) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    lower = cleaned.lower()
    if lower.startswith("ytdl:"):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    path_lower = parsed.path.lower()
    if path_lower.endswith((".m3u8", ".mpd")) or ".m3u8" in path_lower:
        return False
    return True


def _normalize_ext(raw: str | None) -> str | None:
    if not raw:
        return None
    ext = "." + raw.strip().lstrip(".").lower()
    if ext == ".jpeg":
        ext = ".jpg"
    return ext if ext in MEDIA_EXTENSIONS else None


def _resolve_media_extension(
    item: dict[str, Any],
    url: str,
    content_type: str | None,
) -> str | None:
    ct_base = ""
    if content_type:
        ct_base = content_type.split(";", 1)[0].strip().lower()
        if any(bad in ct_base for bad in REJECTED_CONTENT_TYPE_SUBSTRINGS):
            return None

    # 1. gallery-dl metadata extension
    ext = _normalize_ext(str(item.get("extension") or ""))
    if ext:
        return ext

    # 2. Query parameter ?format=... (standard on pbs.twimg.com)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    fmt_vals = qs.get("format")
    if fmt_vals:
        ext = _normalize_ext(fmt_vals[0])
        if ext:
            return ext

    # 3. HTTP Content-Type header
    if ct_base:
        if ct_base in CONTENT_TYPE_EXT_MAP:
            return CONTENT_TYPE_EXT_MAP[ct_base]
        guessed = mimetypes.guess_extension(ct_base)
        ext = _normalize_ext(guessed)
        if ext:
            return ext

    # 4. URL path suffix
    ext = _normalize_ext(PurePosixPath(parsed.path).suffix)
    if ext:
        return ext

    return None


def _is_gif_media_item(item: dict[str, Any], ext: str) -> bool:
    if ext.lower() == ".gif":
        return True
    media_url = str(item.get("_media_url") or "").lower()
    item_type = str(item.get("type") or "").lower()
    return "tweet_video" in media_url or item_type == "animated_gif"


def _clear_directory(directory: Path) -> None:
    for entry in directory.iterdir():
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


async def _run_subprocess(
    cmd: list[str],
    timeout: float = 180.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        raise ExtractionError(f"Extractor timed out after {int(timeout)}s")
    except asyncio.CancelledError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.communicate()
        except Exception:
            pass
        raise

    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _gallery_dl_probe_cmd(url: str, config: Config, cookie_path: Path | None) -> list[str]:
    cmd = [sys.executable, "-m", "gallery_dl", "--no-mtime"]
    proxy = _proxy_for_cli(config.proxy_url)
    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookie_path is not None:
        cmd.extend(["--cookies", str(cookie_path)])
    cmd.extend([
        "-j",
        "-o", "extractor.twitter.quoted=true",
        "-o", "extractor.twitter.text-tweets=true",
        "-o", "extractor.twitter.retweets=true",
        "-o", "extractor.twitter.videos=true",
        "-o", "extractor.twitter.ratelimit=abort",
        url,
    ])
    return cmd


def _parse_gallery_dl_payload(
    payload: list[Any],
) -> tuple[
    dict[str, Any] | None,
    list[dict[str, Any]],
    dict[str, Any] | None,
    list[dict[str, Any]],
]:
    main_meta: dict[str, Any] | None = None
    main_media: list[dict[str, Any]] = []
    quoted_meta: dict[str, Any] | None = None
    quoted_media: list[dict[str, Any]] = []
    seen_main_urls: set[str] = set()
    seen_quoted_urls: set[str] = set()

    for entry in payload:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        tag = entry[0]
        if tag == 2 and isinstance(entry[1], dict):
            meta_dict = entry[1]
            if meta_dict.get("quote_id"):
                if quoted_meta is None:
                    quoted_meta = meta_dict
            elif main_meta is None:
                main_meta = meta_dict
        elif tag == 3 and len(entry) >= 3 and isinstance(entry[2], dict):
            item_url = str(entry[1] or "").strip()
            item_meta = dict(entry[2])
            item_meta["_media_url"] = item_url
            if item_meta.get("quote_id"):
                if not item_url or item_url not in seen_quoted_urls:
                    if item_url:
                        seen_quoted_urls.add(item_url)
                    quoted_media.append(item_meta)
                if quoted_meta is None:
                    quoted_meta = item_meta
            else:
                if not item_url or item_url not in seen_main_urls:
                    if item_url:
                        seen_main_urls.add(item_url)
                    main_media.append(item_meta)
                if main_meta is None:
                    main_meta = item_meta

    return main_meta, main_media, quoted_meta, quoted_media


async def _probe_with_gallery_dl(
    url: str,
    config: Config,
    cookie_pool: CookiePool,
    *,
    cookie_out: list[str] | None = None,
) -> tuple[
    dict[str, Any] | None,
    list[dict[str, Any]],
    dict[str, Any] | None,
    list[dict[str, Any]],
]:
    """
    Executes a single gallery-dl -j call via CookiePool with automatic rotation on 429/401/403.
    Extracts main & quoted tweet metadata, stats, GIF hints, and direct CDN media URLs.
    """
    async def _attempt(
        cookie_path: Path | None,
    ) -> AttemptOutcome[
        tuple[
            dict[str, Any] | None,
            list[dict[str, Any]],
            dict[str, Any] | None,
            list[dict[str, Any]],
        ]
    ]:
        cmd = _gallery_dl_probe_cmd(url, config, cookie_path)
        try:
            code, stdout, stderr = await _run_subprocess(cmd, timeout=90.0)
        except ExtractionError as exc:
            return AttemptOutcome(ok=False, error_kind=CookieErrorKind.NONE, error_message=str(exc))

        stderr_clean = stderr.strip()
        stderr_kind = classify_cookie_error(stderr_clean)

        parsed_payload: list[Any] | None = None
        if stdout.strip():
            try:
                raw = json.loads(stdout)
                if isinstance(raw, list):
                    parsed_payload = raw
            except json.JSONDecodeError:
                parsed_payload = None

        if parsed_payload is not None:
            main_meta, main_media, quoted_meta, quoted_media = _parse_gallery_dl_payload(parsed_payload)
            has_useful_data = bool(main_meta or main_media or quoted_meta or quoted_media)
            if code == 0 and has_useful_data:
                if cookie_out is not None:
                    cookie_out[:] = [cookie_path.name if cookie_path is not None else "<anonymous>"]
                return AttemptOutcome(ok=True, value=(main_meta, main_media, quoted_meta, quoted_media))

            if stderr_kind != CookieErrorKind.NONE:
                retry_after = (
                    parse_ratelimit_wait_seconds(stderr_clean, config.cookie_cooldown_sec)
                    if stderr_kind == CookieErrorKind.RATE_LIMIT
                    else None
                )
                return AttemptOutcome(
                    ok=False,
                    error_kind=stderr_kind,
                    error_message=stderr_clean[:300] or f"gallery-dl exited with rc={code}",
                    retry_after_sec=retry_after,
                )

            if has_useful_data:
                if cookie_out is not None:
                    cookie_out[:] = [cookie_path.name if cookie_path is not None else "<anonymous>"]
                return AttemptOutcome(ok=True, value=(main_meta, main_media, quoted_meta, quoted_media))

            if code == 0:
                return AttemptOutcome(ok=True, value=(None, [], None, []))

        error_text = stderr_clean or stdout.strip()
        err_kind = stderr_kind if stderr_kind != CookieErrorKind.NONE else classify_cookie_error(error_text)
        retry_after = (
            parse_ratelimit_wait_seconds(error_text, config.cookie_cooldown_sec)
            if err_kind == CookieErrorKind.RATE_LIMIT
            else None
        )
        return AttemptOutcome(
            ok=False,
            error_kind=err_kind,
            error_message=error_text[:300] or f"gallery-dl probe failed (rc={code})",
            retry_after_sec=retry_after,
        )

    return await cookie_pool.execute(_attempt, context_label=f"gallery-dl {url}")


def create_cdn_session(config: Config) -> tuple[aiohttp.ClientSession, str | None]:
    """Creates a reusable aiohttp.ClientSession with bounded connection pool for CDN streaming."""
    connector: aiohttp.BaseConnector
    http_proxy: str | None = None

    if config.proxy_url and config.proxy_url.lower().startswith(("socks4://", "socks5://", "socks5h://")):
        from aiohttp_socks import ProxyConnector

        normalized = config.proxy_url.replace("socks5h://", "socks5://", 1)
        connector = ProxyConnector.from_url(
            normalized,
            rdns=True,
            limit=8,
            limit_per_host=4,
        )
    else:
        connector = aiohttp.TCPConnector(limit=8, limit_per_host=4)
        if config.proxy_url:
            http_proxy = config.proxy_url

    timeout = aiohttp.ClientTimeout(total=180, connect=30, sock_read=60)
    session = aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        headers={
            "User-Agent": CDN_USER_AGENT,
            "Referer": "https://x.com/",
            "Accept": "*/*",
        },
    )
    return session, http_proxy


async def _download_media_from_cdn(
    media_items: list[dict[str, Any]],
    staging_dir: Path,
    config: Config,
    *,
    cdn_session: aiohttp.ClientSession | None = None,
    cdn_http_proxy: str | None = None,
) -> tuple[list[Path], set[str]]:
    """
    Streams selected direct CDN media URLs straight to disk in staging_dir via aiohttp
    (reusing the service-wide ClientSession/ProxyConnector when provided).
    """
    if not media_items:
        raise _CDNDownloadError("No media items to download from CDN.")

    for item in media_items:
        media_url = str(item.get("_media_url") or "").strip()
        if not _is_direct_cdn_url(media_url):
            raise _CDNDownloadError(f"Non-direct or streaming media URL encountered: {media_url[:120]}")

    owns_session = cdn_session is None or cdn_session.closed
    if owns_session:
        session, http_proxy = create_cdn_session(config)
    else:
        assert cdn_session is not None
        session = cdn_session
        http_proxy = cdn_http_proxy

    downloaded_files: list[Path] = []
    gif_filenames: set[str] = set()

    try:
        for idx, item in enumerate(media_items, start=1):
            media_url = str(item.get("_media_url") or "").strip()
            req_kwargs: dict[str, Any] = {"allow_redirects": True}
            if http_proxy:
                req_kwargs["proxy"] = http_proxy

            try:
                async with session.get(media_url, **req_kwargs) as resp:
                    if resp.status != 200:
                        raise _CDNDownloadError(
                            f"CDN returned HTTP {resp.status} for {media_url[:120]}"
                        )

                    ext = _resolve_media_extension(item, media_url, resp.headers.get("Content-Type"))
                    if not ext:
                        raise _CDNDownloadError(
                            f"Could not determine valid media extension "
                            f"(Content-Type={resp.headers.get('Content-Type')}) for {media_url[:120]}"
                        )

                    dest_path = staging_dir / f"{idx:02d}_cdn{ext}"
                    bytes_written = 0
                    with dest_path.open("wb") as out_file:
                        async for chunk in resp.content.iter_chunked(CDN_CHUNK_SIZE):
                            if chunk:
                                out_file.write(chunk)
                                bytes_written += len(chunk)

                    if bytes_written <= 0 or not dest_path.is_file() or dest_path.stat().st_size <= 0:
                        dest_path.unlink(missing_ok=True)
                        raise _CDNDownloadError(f"Empty file received from CDN for {media_url[:120]}")

                    downloaded_files.append(dest_path)
                    if _is_gif_media_item(item, ext):
                        gif_filenames.add(dest_path.name)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                raise _CDNDownloadError(f"CDN download failed for {media_url[:120]}: {exc}") from exc

        return downloaded_files, gif_filenames
    except Exception:
        _clear_directory(staging_dir)
        raise
    finally:
        if owns_session and not session.closed:
            await session.close()


def _collect_media_files(directory: Path) -> list[Path]:
    return [
        p for p in sorted(directory.iterdir(), key=lambda x: x.name)
        if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS and p.stat().st_size > 0
    ]


async def _download_with_yt_dlp(
    url: str,
    download_dir: Path,
    config: Config,
    cookie_pool: CookiePool,
    *,
    cookie_out: list[str] | None = None,
) -> tuple[list[Path], dict[str, Any]]:
    """Fallback extractor via yt-dlp using the shared CookiePool for 429/401/403 rotation."""
    async def _attempt(cookie_path: Path | None) -> AttemptOutcome[tuple[list[Path], dict[str, Any]]]:
        _clear_directory(download_dir)

        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-warnings",
            "--no-mtime",
            "--write-info-json",
            "-f", "bv*+ba/b",
            "--merge-output-format", "mp4",
            "-o", str(download_dir / "%(playlist_index|01)02d_%(id)s.%(ext)s"),
        ]
        proxy = _proxy_for_cli(config.proxy_url)
        if proxy:
            cmd.extend(["--proxy", proxy])
        if cookie_path is not None:
            cmd.extend(["--cookies", str(cookie_path)])
        cmd.append(url)

        try:
            code, stdout, stderr = await _run_subprocess(cmd, timeout=240.0)
        except ExtractionError as exc:
            return AttemptOutcome(ok=False, error_kind=CookieErrorKind.NONE, error_message=str(exc))

        files = _collect_media_files(download_dir)
        if code != 0 and not files:
            err_text = stderr.strip() or stdout.strip()
            err_kind = classify_cookie_error(err_text)
            retry_after = (
                parse_ratelimit_wait_seconds(err_text, config.cookie_cooldown_sec)
                if err_kind == CookieErrorKind.RATE_LIMIT
                else None
            )
            return AttemptOutcome(
                ok=False,
                error_kind=err_kind,
                error_message=err_text[:300] or f"yt-dlp failed (rc={code})",
                retry_after_sec=retry_after,
            )

        info_data: dict[str, Any] = {}
        info_files = sorted(download_dir.glob("*.info.json"))
        if info_files:
            try:
                with info_files[0].open("r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    info_data = loaded
            except (OSError, json.JSONDecodeError):
                pass
            for info_file in info_files:
                info_file.unlink(missing_ok=True)

        if cookie_out is not None:
            cookie_out[:] = [cookie_path.name if cookie_path is not None else "<anonymous>"]
        return AttemptOutcome(ok=True, value=(files, info_data))

    return await cookie_pool.execute(_attempt, context_label=f"yt-dlp {url}")


async def extract_post(
    raw_url: str,
    target_dir: Path,
    config: Config,
    cookie_pool: CookiePool | None = None,
    *,
    cdn_session: aiohttp.ClientSession | None = None,
    cdn_http_proxy: str | None = None,
) -> ExtractedPost:
    """
    Extracts metadata and media from an X post in a single X API request:
      1. Single `gallery-dl -j` probe via CookiePool (with ratelimit=abort & Round-Robin rotation).
      2. Direct streaming download of selected CDN URLs via aiohttp (preserving Quote Tweet rules).
      3. Automatic fallback to `yt-dlp` (also via CookiePool) for streaming/unsupported URLs or CDN errors.
    """
    pool = cookie_pool
    if pool is None:
        pool = CookiePool(
            cookies_dir=config.cookies_dir,
            cooldown_sec=config.cookie_cooldown_sec,
            allow_anonymous_fallback=config.allow_anonymous_fallback,
            legacy_cookies_file=config.legacy_cookies_file,
        )
        pool.initialize()

    canonical_url = normalize_x_url(raw_url)
    match = X_URL_REGEX.search(canonical_url)
    fallback_tweet_id = match.group("tweet_id") if match else "unknown"
    fallback_handle = (match.group("user") or "").lstrip("@") if match else ""
    if fallback_handle.lower() in {"i", "i/web"}:
        fallback_handle = ""

    fetched_ts = int(time.time())
    staging_dir = target_dir / "_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        main_raw_meta: dict[str, Any] | None = None
        main_media_items: list[dict[str, Any]] = []
        quoted_raw_meta: dict[str, Any] | None = None
        quoted_media_items: list[dict[str, Any]] = []
        gallery_err: Exception | None = None

        used_cookie_box: list[str] = []
        try:
            main_raw_meta, main_media_items, quoted_raw_meta, quoted_media_items = (
                await _probe_with_gallery_dl(canonical_url, config, pool, cookie_out=used_cookie_box)
            )
        except NoValidCookiesError as exc:
            raise ExtractionError(str(exc)) from exc
        except CookieForbiddenPostError as exc:
            raise ExtractionError(str(exc)) from exc
        except CookieOperationError as exc:
            gallery_err = exc
            logger.warning("gallery-dl probe failed for %s: %s", canonical_url, exc)

        parsed_main = _parse_gallery_dl_meta(main_raw_meta) if main_raw_meta else {
            "tweet_id": fallback_tweet_id,
            "author_name": fallback_handle or "Unknown",
            "author_handle": fallback_handle,
            "post_text": "",
            "stats": PostStats(),
        }

        quoted_media = False
        quoted_author_name: str | None = None
        quoted_author_handle: str | None = None
        quoted_url: str | None = None
        active_media_items = main_media_items
        download_target_url = canonical_url

        # Quote Tweet logic: use quoted media ONLY when main tweet has zero media of its own
        if not main_media_items and quoted_media_items:
            parsed_quote = _parse_gallery_dl_meta(quoted_raw_meta or quoted_media_items[0])
            q_id = parsed_quote["tweet_id"]
            if q_id:
                q_handle = parsed_quote["author_handle"]
                quoted_media = True
                quoted_author_name = parsed_quote["author_name"]
                quoted_author_handle = q_handle or None
                quoted_url = f"https://x.com/{q_handle or 'i'}/status/{q_id}"
                download_target_url = quoted_url
                active_media_items = quoted_media_items

        downloaded_files: list[Path] = []
        gif_filenames: set[str] = set()
        extractor_used = "gallery-dl"

        if active_media_items:
            try:
                downloaded_files, gif_filenames = await _download_media_from_cdn(
                    active_media_items,
                    staging_dir,
                    config,
                    cdn_session=cdn_session,
                    cdn_http_proxy=cdn_http_proxy,
                )
            except _CDNDownloadError as exc:
                gallery_err = exc
                logger.warning(
                    "Direct CDN download failed for %s: %s — falling back to yt-dlp.",
                    download_target_url,
                    exc,
                )

        # Fallback to yt-dlp when gallery-dl yielded no media, hit streaming URLs, or CDN failed
        if not downloaded_files:
            logger.info("Falling back to yt-dlp for %s", download_target_url)
            try:
                downloaded_files, yt_info = await _download_with_yt_dlp(
                    download_target_url,
                    staging_dir,
                    config,
                    pool,
                    cookie_out=used_cookie_box,
                )
                extractor_used = "yt-dlp"
                gif_filenames = {f.name for f in downloaded_files if f.suffix.lower() == ".gif"}
                if yt_info and not main_raw_meta:
                    parsed_main["author_name"] = str(
                        yt_info.get("uploader") or parsed_main["author_name"]
                    ).strip()
                    parsed_main["author_handle"] = str(
                        yt_info.get("uploader_id") or parsed_main["author_handle"]
                    ).strip().lstrip("@")
                    parsed_main["post_text"] = str(
                        yt_info.get("description") or yt_info.get("title") or ""
                    ).strip()
                    parsed_main["stats"] = PostStats(
                        likes=_safe_int(yt_info.get("like_count")),
                        retweets=_safe_int(yt_info.get("repost_count")),
                        replies=_safe_int(yt_info.get("comment_count")),
                        views=_safe_int(yt_info.get("view_count")),
                    )
            except (NoValidCookiesError, CookieForbiddenPostError, CookieOperationError, ExtractionError) as yt_err:
                detail = f"gallery-dl: {gallery_err}; yt-dlp: {yt_err}" if gallery_err else str(yt_err)
                raise ExtractionError(f"No media could be extracted from {canonical_url} ({detail})") from yt_err

        if not downloaded_files:
            raise ExtractionError(f"Post {canonical_url} contains no downloadable media.")

        # Move finalized files from _staging into target_dir
        final_files: list[Path] = []
        final_gif_names: set[str] = set()
        for idx, src_path in enumerate(downloaded_files, start=1):
            ext = src_path.suffix.lower()
            clean_name = f"{idx:02d}_{parsed_main['tweet_id'] or fallback_tweet_id}{ext}"
            dest_path = target_dir / clean_name
            shutil.move(str(src_path), str(dest_path))
            final_files.append(dest_path)
            if src_path.name in gif_filenames:
                final_gif_names.add(clean_name)

        final_handle = parsed_main["author_handle"] or fallback_handle
        final_tweet_id = parsed_main["tweet_id"] or fallback_tweet_id
        if final_handle:
            canonical_url = f"https://x.com/{final_handle}/status/{final_tweet_id}"

        return ExtractedPost(
            original_url=canonical_url,
            tweet_id=final_tweet_id,
            author_name=parsed_main["author_name"] or final_handle or "Unknown",
            author_handle=final_handle,
            post_text=parsed_main["post_text"],
            stats=parsed_main["stats"],
            stats_fetched_at_ts=fetched_ts,
            files=final_files,
            gif_filenames=final_gif_names,
            quoted_media=quoted_media,
            quoted_author_name=quoted_author_name,
            quoted_author_handle=quoted_author_handle,
            quoted_url=quoted_url,
            extractor_used=extractor_used,
            cookie_used=used_cookie_box[0] if used_cookie_box else "",
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


@dataclass
class CookieTestResult:
    """Result of an isolated single-cookie gallery-dl -j probe (zero disk media downloads)."""
    status: str  # "ok" | "rate_limit" | "auth_expired" | "forbidden" | "not_found_or_empty" | "timeout" | "error"
    ok: bool
    elapsed_ms: int
    canonical_url: str
    author_name: str | None = None
    author_handle: str | None = None
    tweet_id: str | None = None
    media_count: int = 0
    quoted_media_count: int = 0
    retry_after_sec: int | None = None
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ok": self.ok,
            "elapsed_ms": self.elapsed_ms,
            "canonical_url": self.canonical_url,
            "author_name": self.author_name,
            "author_handle": self.author_handle,
            "tweet_id": self.tweet_id,
            "media_count": self.media_count,
            "quoted_media_count": self.quoted_media_count,
            "retry_after_sec": self.retry_after_sec,
            "error_message": self.error_message,
        }


async def probe_single_cookie(
    raw_url: str,
    config: Config,
    cookie_path: Path,
    *,
    timeout: float = 30.0,
) -> CookieTestResult:
    """
    Runs a single lightweight `gallery-dl -j` probe against `cookie_path` directly,
    bypassing CookiePool Round-Robin and downloading zero media files to disk.
    """
    cleaned_raw = str(raw_url or "").strip()
    if not cleaned_raw or not X_URL_REGEX.search(cleaned_raw):
        raise ValueError("INVALID_TEST_URL")

    canonical_url = normalize_x_url(cleaned_raw)
    cmd = _gallery_dl_probe_cmd(canonical_url, config, cookie_path)
    started = time.monotonic()

    try:
        code, stdout, stderr = await _run_subprocess(cmd, timeout=timeout)
    except ExtractionError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        msg = str(exc)
        status = "timeout" if "timed out" in msg.lower() else "error"
        return CookieTestResult(
            status=status,
            ok=False,
            elapsed_ms=elapsed_ms,
            canonical_url=canonical_url,
            error_message=msg[:400],
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    stderr_clean = stderr.strip()
    stderr_kind = classify_cookie_error(stderr_clean)

    parsed_payload: list[Any] | None = None
    if stdout.strip():
        try:
            raw_json = json.loads(stdout)
            if isinstance(raw_json, list):
                parsed_payload = raw_json
        except json.JSONDecodeError:
            parsed_payload = None

    if parsed_payload is not None:
        main_meta, main_media, quoted_meta, quoted_media = _parse_gallery_dl_payload(parsed_payload)
        has_useful_data = bool(main_meta or main_media or quoted_meta or quoted_media)

        if has_useful_data and (code == 0 or stderr_kind == CookieErrorKind.NONE):
            parsed_meta = _parse_gallery_dl_meta(main_meta or quoted_meta or {})
            return CookieTestResult(
                status="ok",
                ok=True,
                elapsed_ms=elapsed_ms,
                canonical_url=canonical_url,
                author_name=parsed_meta.get("author_name") or None,
                author_handle=parsed_meta.get("author_handle") or None,
                tweet_id=parsed_meta.get("tweet_id") or None,
                media_count=len(main_media),
                quoted_media_count=len(quoted_media),
            )

        if code == 0 and not has_useful_data and stderr_kind == CookieErrorKind.NONE:
            return CookieTestResult(
                status="not_found_or_empty",
                ok=False,
                elapsed_ms=elapsed_ms,
                canonical_url=canonical_url,
                error_message=stderr_clean[:400] or "Post returned no metadata or media.",
            )

    error_text = stderr_clean or stdout.strip()
    err_kind = stderr_kind if stderr_kind != CookieErrorKind.NONE else classify_cookie_error(error_text)

    if err_kind == CookieErrorKind.RATE_LIMIT:
        retry_after = parse_ratelimit_wait_seconds(error_text, config.cookie_cooldown_sec)
        return CookieTestResult(
            status="rate_limit",
            ok=False,
            elapsed_ms=elapsed_ms,
            canonical_url=canonical_url,
            retry_after_sec=retry_after,
            error_message=error_text[:400] or "HTTP 429 Rate limit exceeded",
        )

    if err_kind == CookieErrorKind.AUTH_EXPIRED:
        return CookieTestResult(
            status="auth_expired",
            ok=False,
            elapsed_ms=elapsed_ms,
            canonical_url=canonical_url,
            error_message=error_text[:400] or "HTTP 401 Unauthorized / expired cookie",
        )

    if err_kind == CookieErrorKind.FORBIDDEN:
        return CookieTestResult(
            status="forbidden",
            ok=False,
            elapsed_ms=elapsed_ms,
            canonical_url=canonical_url,
            error_message=error_text[:400] or "HTTP 403 Forbidden",
        )

    return CookieTestResult(
        status="error",
        ok=False,
        elapsed_ms=elapsed_ms,
        canonical_url=canonical_url,
        error_message=error_text[:400] or f"gallery-dl exited with rc={code}",
    )

