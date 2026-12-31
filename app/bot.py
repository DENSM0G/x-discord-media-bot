from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
import weakref
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import discord

from app.config import Config
from app.config_manager import ResizableSemaphore
from app.controller import BotMode
from app.cookies import CookiePool
from app.extractor import ExtractionError, ExtractedPost, analyze_user_message, extract_post
from app.media_processor import (
    EncodeCoordinator,
    PreparedAttachment,
    prepare_discord_attachments,
    process_downloaded_media,
    reclaim_process_memory,
)
from app.storage import DeletedPostNotice, QueuedJob, StorageManager

if TYPE_CHECKING:
    from app.config_manager import ConfigManager
    from app.telemetry import TelemetryManager

logger = logging.getLogger(__name__)

WEBHOOK_NAME = "xBot-Relay"
SEPARATOR_LINE = "────────────────────"
DELETE_EMOJI = "❌"
LIKE_EMOJI = "🩶"
PENDING_EMOJI = "⏳"
DISCORD_MAX_CONTENT = 2000
DELETION_MARKER_RESERVE = 60
MAX_ATTACHMENTS_PER_MESSAGE = 10
IGNORE_NOTICE_DELETE_AFTER_SEC = 10.0


def _sanitize_webhook_username(display_name: str) -> str:
    """Ensures webhook username obeys Discord's naming rules (1..80 chars, no forbidden words)."""
    cleaned = re.sub(r"\s+", " ", (display_name or "").strip())
    if not cleaned:
        return "User"
    cleaned = re.sub(r"discord", "d\u200biscord", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"clyde", "c\u200blyde", cleaned, flags=re.IGNORECASE)
    if cleaned.lower() in {"everyone", "here"}:
        cleaned = f"{cleaned}_"
    return cleaned[:80]


def _format_number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _format_stats_line(stats: dict[str, int | None]) -> str:
    parts: list[str] = []
    if stats.get("likes") is not None:
        parts.append(f"❤️ {_format_number(int(stats['likes']))}")
    if stats.get("retweets") is not None:
        parts.append(f"🔁 {_format_number(int(stats['retweets']))}")
    if stats.get("replies") is not None:
        parts.append(f"💬 {_format_number(int(stats['replies']))}")
    if stats.get("views") is not None:
        parts.append(f"👁️ {_format_number(int(stats['views']))}")
    return "  ".join(parts)


def _escape_markdown_inline(text: str) -> str:
    return text.replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_").replace("`", "\\`")


def _build_first_message_content(
    extracted: ExtractedPost,
    gallery_url: str,
    user_comment: str,
    link_index: int,
    total_links: int,
    has_skipped_large_media: bool,
) -> str:
    """Builds the TZ 4.2 first Discord message while reserving room for a future FIFO deletion marker."""
    effective_limit = DISCORD_MAX_CONTENT - DELETION_MARKER_RESERVE

    header_lines: list[str] = []
    if total_links > 1:
        header_lines.append(f"**{link_index}/{total_links}**")
    if user_comment:
        header_lines.append(user_comment)

    header_lines.append(SEPARATOR_LINE)
    header_lines.append(
        f"-# [View & download originals](<{gallery_url}>) • [Original post on X](<{extracted.original_url}>)"
    )
    header_lines.append(f"-# Author can delete this post by reacting with {DELETE_EMOJI}")
    header_lines.append(SEPARATOR_LINE)

    author_name_esc = _escape_markdown_inline(extracted.author_name)
    if extracted.author_handle:
        author_line = f"**{author_name_esc}** (`@{extracted.author_handle}`)"
    else:
        author_line = f"**{author_name_esc}**"
    header_lines.append(author_line)

    if extracted.quoted_media:
        if extracted.quoted_author_handle:
            header_lines.append(f"-# ↪ Quoted media from `@{extracted.quoted_author_handle}`")
        elif extracted.quoted_author_name:
            header_lines.append(f"-# ↪ Quoted media from {_escape_markdown_inline(extracted.quoted_author_name)}")
        else:
            header_lines.append("-# ↪ Media from quoted post")

    footer_lines: list[str] = []
    stats_line = _format_stats_line(extracted.stats.to_dict())
    if stats_line:
        footer_lines.append(stats_line)
    footer_lines.append(f"-# Stats fetched: <t:{extracted.stats_fetched_at_ts}:f>")
    if has_skipped_large_media:
        footer_lines.append(
            "-# ⚠️ Video is too large for Discord attachment — watch in original quality via the link above"
        )

    header_block = "\n".join(header_lines)
    footer_block = "\n".join(footer_lines)
    fixed_len = len(header_block) + len(footer_block) + 4

    if fixed_len > effective_limit - 40 and user_comment:
        overflow = fixed_len - (effective_limit - 40)
        trimmed_comment = user_comment[: max(0, len(user_comment) - overflow - 3)].rstrip() + "…"
        if total_links > 1:
            header_lines[1] = trimmed_comment
        else:
            header_lines[0] = trimmed_comment
        header_block = "\n".join(header_lines)
        fixed_len = len(header_block) + len(footer_block) + 4

    post_text = extracted.post_text.strip()
    body_block = ""
    if post_text:
        max_body = min(1350, effective_limit - fixed_len)
        if max_body > 40:
            if len(post_text) > max_body:
                suffix = "… [full text on page]"
                cut_at = max(1, max_body - len(suffix))
                body_block = post_text[:cut_at].rstrip() + suffix
            else:
                body_block = post_text

    sections = [header_block]
    if body_block:
        sections.append(body_block)
    sections.append(footer_block)

    result = "\n".join(sections)
    if len(result) > effective_limit:
        result = result[: effective_limit - 1] + "…"
    return result


def _group_attachments_into_batches(
    attachments: list[PreparedAttachment],
    filesize_limit: int,
) -> list[list[PreparedAttachment]]:
    """Groups sendable files into batches of <= 10 files and safe total payload size."""
    valid = [att for att in attachments if att.send_path is not None and att.send_path.is_file()]
    if not valid:
        return []

    max_batch_bytes = max(filesize_limit, 24 * 1024 * 1024)
    batches: list[list[PreparedAttachment]] = []
    current: list[PreparedAttachment] = []
    current_bytes = 0

    for att in valid:
        if current and (
            len(current) >= MAX_ATTACHMENTS_PER_MESSAGE
            or (current_bytes + att.size_bytes > max_batch_bytes)
        ):
            batches.append(current)
            current = []
            current_bytes = 0
        current.append(att)
        current_bytes += att.size_bytes

    if current:
        batches.append(current)
    return batches


def _inject_deletion_marker(content: str, marker: str, gallery_url: str | None) -> str:
    """Inserts `deleted from bot server:` <t:...:f> right after the gallery hyperlink."""
    if "`deleted from bot server:`" in content:
        return content

    updated: str | None = None
    if gallery_url:
        escaped_url = re.escape(gallery_url)
        pattern = re.compile(rf"(\[[^\]]+\]\(<?{escaped_url}>?\))")
        if pattern.search(content):
            updated = pattern.sub(rf"\1 {marker}", content, count=1)

    if updated is None:
        generic_pattern = re.compile(r"(\[View & download originals\]\([^)]+\))")
        if generic_pattern.search(content):
            updated = generic_pattern.sub(rf"\1 {marker}", content, count=1)

    if updated is None:
        updated = f"{content}\n-# {marker}"

    if len(updated) > DISCORD_MAX_CONTENT:
        updated = updated[: DISCORD_MAX_CONTENT - 1] + "…"
    return updated


class XMediaBot(discord.Client):
    def __init__(
        self,
        config: Config,
        storage: StorageManager,
        cookie_pool: CookiePool,
        *,
        config_manager: ConfigManager | None = None,
        get_mode: Callable[[], BotMode] | None = None,
        telemetry: TelemetryManager | None = None,
        connector: Any | None = None,
        proxy: str | None = None,
        cdn_session: aiohttp.ClientSession | None = None,
        cdn_http_proxy: str | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.reactions = True
        intents.guilds = True

        client_kwargs: dict[str, Any] = {
            "intents": intents,
            "max_messages": None,
            "chunk_guilds_at_startup": False,
        }
        if connector is not None:
            client_kwargs["connector"] = connector
        elif proxy is not None:
            client_kwargs["proxy"] = proxy

        super().__init__(**client_kwargs)
        self._static_config = config
        self._config_manager = config_manager
        self._get_mode: Callable[[], BotMode] = get_mode or (lambda: BotMode.RUNNING)
        self._telemetry = telemetry

        self.storage = storage
        self.cookie_pool = cookie_pool
        self._cdn_session = cdn_session
        self._cdn_http_proxy = cdn_http_proxy

        self._global_semaphore = ResizableSemaphore(config.max_concurrent_jobs)
        self._encode_semaphore = ResizableSemaphore(config.max_concurrent_encodes)
        self._encode_coordinator = EncodeCoordinator(self._encode_semaphore)  # type: ignore[arg-type]
        self._channel_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
        self._webhook_cache: dict[int, discord.Webhook] = {}
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._enqueued_message_ids: set[int] = set()
        self._running_jobs: dict[int, dict[str, Any]] = {}
        self._startup_done = False

    @property
    def config(self) -> Config:
        if self._config_manager is not None:
            return self._config_manager.current
        return self._static_config

    @property
    def active_jobs_count(self) -> int:
        return len(self._running_jobs)

    @property
    def active_encodes_count(self) -> int:
        return int(self._encode_coordinator.active_encodes)

    def get_active_jobs(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._running_jobs.values()]

    def apply_config_update(self, new_config: Config, changed_keys: set[str]) -> None:
        if "MAX_CONCURRENT_JOBS" in changed_keys:
            self._global_semaphore.set_limit(new_config.max_concurrent_jobs)
            logger.info("Hot-reload: MAX_CONCURRENT_JOBS -> %d", new_config.max_concurrent_jobs)
        if "MAX_CONCURRENT_ENCODES" in changed_keys:
            self._encode_semaphore.set_limit(new_config.max_concurrent_encodes)
            logger.info("Hot-reload: MAX_CONCURRENT_ENCODES -> %d", new_config.max_concurrent_encodes)

    def _get_channel_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    async def _apply_presence_for_mode(self, mode: BotMode) -> None:
        if self.is_closed() or not self.is_ready():
            return
        status_map = {
            BotMode.RUNNING: discord.Status.online,
            BotMode.PAUSED_QUEUE: discord.Status.idle,
            BotMode.PAUSED_IGNORE: discord.Status.dnd,
        }
        target_status = status_map.get(mode)
        if target_status is None:
            return
        try:
            await self.change_presence(status=target_status)
        except discord.DiscordException as exc:
            logger.debug("Could not update Discord presence for mode %s: %s", mode.value, exc)

    def resume_queued_jobs(self) -> int:
        """Schedules all persisted jobs in queue.json that are not already scheduled."""
        if self._get_mode() != BotMode.RUNNING:
            return 0
        restored_jobs = self.storage.list_queued_jobs()
        scheduled = 0
        for job in restored_jobs:
            if job.message_id not in self._enqueued_message_ids:
                self._enqueued_message_ids.add(job.message_id)
                self._spawn_task(self._process_queued_job(job))
                scheduled += 1
        if scheduled:
            logger.info("Scheduled %d pending job(s) from queue.json.", scheduled)
        return scheduled

    async def on_mode_changed(self, new_mode: BotMode) -> None:
        """Called by BotController whenever mode changes between online states."""
        await self._apply_presence_for_mode(new_mode)
        if new_mode == BotMode.RUNNING:
            self.resume_queued_jobs()

    async def on_ready(self) -> None:
        logger.info("Discord bot connected as %s (id=%s)", self.user, self.user.id if self.user else "?")
        current_mode = self._get_mode()
        await self._apply_presence_for_mode(current_mode)

        if not self._startup_done:
            self._startup_done = True
            if self.storage.pending_discord_notices:
                pending = list(self.storage.pending_discord_notices)
                self.storage.pending_discord_notices.clear()
                self._spawn_task(self.apply_deleted_notices(pending))

            if current_mode == BotMode.RUNNING:
                self.resume_queued_jobs()
            else:
                pending_count = self.storage.get_pending_queue_count()
                if pending_count:
                    logger.info(
                        "Bot started in mode %s — keeping %d persisted job(s) paused in queue.json.",
                        current_mode.value,
                        pending_count,
                    )

    # ------------------------------------------------------------------
    # Webhook helpers
    # ------------------------------------------------------------------

    async def _resolve_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        ch = self.get_channel(channel_id)
        if ch is not None:
            return ch  # type: ignore[return-value]
        try:
            fetched = await self.fetch_channel(channel_id)
            return fetched  # type: ignore[return-value]
        except discord.DiscordException as exc:
            logger.warning("Cannot resolve Discord channel %d: %s", channel_id, exc)
            return None

    async def _get_or_create_webhook(
        self,
        channel: discord.abc.Messageable,
    ) -> tuple[discord.Webhook | None, discord.Thread | None]:
        thread: discord.Thread | None = None
        parent: Any = channel

        if isinstance(channel, discord.Thread):
            thread = channel
            parent = channel.parent
            if parent is None and channel.parent_id is not None:
                parent = await self._resolve_channel(channel.parent_id)

        if not isinstance(parent, (discord.TextChannel, discord.ForumChannel)):
            return None, None

        cached = self._webhook_cache.get(parent.id)
        if cached is not None:
            return cached, thread

        try:
            existing = await parent.webhooks()
            for wh in existing:
                if wh.name == WEBHOOK_NAME and (self.user is None or wh.user is None or wh.user.id == self.user.id):
                    self._webhook_cache[parent.id] = wh
                    return wh, thread

            created = await parent.create_webhook(name=WEBHOOK_NAME, reason="Relay X media as sender")
            self._webhook_cache[parent.id] = created
            return created, thread
        except discord.Forbidden:
            logger.warning(
                "Missing 'Manage Webhooks' permission in #%s (%d) — falling back to regular bot messages.",
                getattr(parent, "name", parent.id),
                parent.id,
            )
            return None, None
        except discord.DiscordException as exc:
            logger.warning("Failed to get/create webhook in channel %d: %s", parent.id, exc)
            return None, None

    async def _send_batch_message(
        self,
        channel: discord.abc.Messageable,
        webhook: discord.Webhook | None,
        thread: discord.Thread | None,
        *,
        content: str | None,
        attachments: list[PreparedAttachment],
        username: str,
        avatar_url: str | None,
    ) -> list[int]:
        files = [
            discord.File(str(att.send_path), filename=att.send_path.name)
            for att in attachments
            if att.send_path is not None and att.send_path.is_file()
        ]
        not_found_exc: discord.NotFound | None = None
        split_on_413 = False

        try:
            if webhook is not None:
                send_kwargs: dict[str, Any] = {
                    "wait": True,
                    "username": username,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if avatar_url:
                    send_kwargs["avatar_url"] = avatar_url
                if content:
                    send_kwargs["content"] = content
                if files:
                    send_kwargs["files"] = files
                if thread is not None:
                    send_kwargs["thread"] = thread
                sent = await webhook.send(**send_kwargs)
                return [int(sent.id)]

            send_kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
            if content:
                send_kwargs["content"] = content
            if files:
                send_kwargs["files"] = files
            sent = await channel.send(**send_kwargs)
            return [int(sent.id)]

        except discord.NotFound as exc:
            if webhook is not None:
                if webhook.channel_id:
                    self._webhook_cache.pop(webhook.channel_id, None)
                not_found_exc = exc
            else:
                raise

        except discord.HTTPException as exc:
            if exc.status == 413 and len(attachments) > 1:
                split_on_413 = True
            else:
                raise

        finally:
            for f in files:
                try:
                    f.close()
                except Exception:
                    pass

        if not_found_exc is not None:
            fresh_wh, fresh_thread = await self._get_or_create_webhook(channel)
            if fresh_wh is not None:
                return await self._send_batch_message(
                    channel,
                    fresh_wh,
                    fresh_thread,
                    content=content,
                    attachments=attachments,
                    username=username,
                    avatar_url=avatar_url,
                )
            raise not_found_exc

        if split_on_413:
            mid = len(attachments) // 2
            logger.warning(
                "HTTP 413 on batch of %d files — splitting into %d + %d.",
                len(attachments),
                mid,
                len(attachments) - mid,
            )
            first_ids = await self._send_batch_message(
                channel,
                webhook,
                thread,
                content=content,
                attachments=attachments[:mid],
                username=username,
                avatar_url=avatar_url,
            )
            second_ids = await self._send_batch_message(
                channel,
                webhook,
                thread,
                content=None,
                attachments=attachments[mid:],
                username=username,
                avatar_url=avatar_url,
            )
            return first_ids + second_ids

        return []

    # ------------------------------------------------------------------
    # Incoming message handling & job execution
    # ------------------------------------------------------------------

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.webhook_id is not None:
            return
        if not message.content:
            return

        cfg = self.config
        analysis = analyze_user_message(message.content, cfg.max_comment_length)
        if not analysis.x_urls:
            return

        if analysis.exceeds_limit:
            logger.debug(
                "Ignoring message %d: text without URLs is %d chars (> %d limit).",
                message.id,
                analysis.text_length_without_urls,
                cfg.max_comment_length,
            )
            return

        mode = self._get_mode()
        if mode == BotMode.STOPPED:
            return

        if mode == BotMode.PAUSED_IGNORE:
            notice = cfg.bot_ignore_notice_text
            try:
                await message.reply(
                    notice,
                    mention_author=True,
                    delete_after=IGNORE_NOTICE_DELETE_AFTER_SEC,
                )
            except discord.DiscordException as exc:
                logger.warning("Could not send PAUSED_IGNORE reply for message %d: %s", message.id, exc)
            return

        if message.id in self._enqueued_message_ids or self.storage.has_queued_job(message.id):
            return

        try:
            await message.add_reaction(PENDING_EMOJI)
        except discord.DiscordException:
            pass

        parent_channel_id: int | None = None
        if isinstance(message.channel, discord.Thread):
            parent_channel_id = message.channel.parent_id

        job = QueuedJob(
            message_id=message.id,
            channel_id=message.channel.id,
            guild_id=message.guild.id if message.guild else None,
            author_id=message.author.id,
            author_display_name=message.author.display_name,
            author_avatar_url=str(message.author.display_avatar.url) if message.author.display_avatar else None,
            urls=analysis.x_urls,
            user_comment=analysis.user_comment,
            parent_channel_id=parent_channel_id,
            next_url_index=0,
        )
        self.storage.enqueue_job(job)

        if mode == BotMode.PAUSED_QUEUE:
            logger.info("PAUSED_QUEUE: persisted message %d (%d link(s)) in queue.json.", message.id, len(job.urls))
            return

        self._enqueued_message_ids.add(message.id)
        self._spawn_task(self._process_queued_job(job))

    async def _process_queued_job(self, job: QueuedJob) -> None:
        channel_lock = self._get_channel_lock(job.channel_id)
        try:
            async with channel_lock:
                if self._get_mode() != BotMode.RUNNING or not self.storage.has_queued_job(job.message_id):
                    return
                async with self._global_semaphore:
                    if self._get_mode() != BotMode.RUNNING or not self.storage.has_queued_job(job.message_id):
                        return
                    self._running_jobs[job.message_id] = {
                        "message_id": job.message_id,
                        "channel_id": job.channel_id,
                        "guild_id": job.guild_id,
                        "author_id": job.author_id,
                        "author_display_name": job.author_display_name,
                        "urls": list(job.urls),
                        "current_url_index": job.next_url_index,
                        "stage": "starting",
                        "started_at_ts": int(time.time()),
                    }
                    try:
                        await self._execute_job(job)
                    finally:
                        self._running_jobs.pop(job.message_id, None)
        except Exception:
            logger.exception("Unexpected error while processing job for message %d", job.message_id)
            self.storage.dequeue_job(job.message_id)
        finally:
            self._enqueued_message_ids.discard(job.message_id)

    def _set_job_stage(self, message_id: int, stage: str, url_index: int | None = None) -> None:
        info = self._running_jobs.get(message_id)
        if info is not None:
            info["stage"] = stage
            if url_index is not None:
                info["current_url_index"] = url_index

    async def _execute_job(self, job: QueuedJob) -> None:
        channel = await self._resolve_channel(job.channel_id)
        if channel is None:
            logger.warning("Dropping queued job %d: channel %d no longer accessible.", job.message_id, job.channel_id)
            self.storage.dequeue_job(job.message_id)
            return

        orig_message: discord.Message | None = None
        try:
            orig_message = await channel.fetch_message(job.message_id)
        except discord.NotFound:
            logger.info("Original message %d was already deleted before processing — skipping.", job.message_id)
            self.storage.dequeue_job(job.message_id)
            return
        except discord.DiscordException:
            orig_message = None

        guild: discord.Guild | None = getattr(channel, "guild", None)
        if guild is None and job.guild_id is not None:
            guild = self.get_guild(job.guild_id)

        filesize_limit = guild.filesize_limit if guild is not None else (10 * 1024 * 1024)

        display_name = job.author_display_name
        avatar_url = job.author_avatar_url
        if orig_message is not None:
            display_name = orig_message.author.display_name
            if orig_message.author.display_avatar:
                avatar_url = str(orig_message.author.display_avatar.url)
        elif guild is not None:
            member = guild.get_member(job.author_id)
            if member is not None:
                display_name = member.display_name
                if member.display_avatar:
                    avatar_url = str(member.display_avatar.url)

        webhook_username = _sanitize_webhook_username(display_name)
        webhook, thread = await self._get_or_create_webhook(channel)

        total_links = len(job.urls)
        succeeded_any = False
        all_succeeded = True

        for idx in range(job.next_url_index, total_links):
            url = job.urls[idx]
            ok = await self._process_single_url(
                job=job,
                url=url,
                link_index=idx + 1,
                total_links=total_links,
                channel=channel,
                guild=guild,
                webhook=webhook,
                thread=thread,
                webhook_username=webhook_username,
                display_name=display_name,
                avatar_url=avatar_url,
                filesize_limit=filesize_limit,
            )
            if ok:
                succeeded_any = True
                self.storage.update_job_progress(job.message_id, idx + 1)
            else:
                all_succeeded = False

        if succeeded_any and all_succeeded and self.config.delete_original_message:
            if orig_message is not None:
                try:
                    await orig_message.delete()
                except discord.DiscordException as exc:
                    logger.warning("Could not delete original message %d: %s", job.message_id, exc)
        elif orig_message is not None and self.user is not None:
            try:
                await orig_message.remove_reaction(PENDING_EMOJI, self.user)
            except discord.DiscordException:
                pass

        self.storage.dequeue_job(job.message_id)

    async def _process_single_url(
        self,
        *,
        job: QueuedJob,
        url: str,
        link_index: int,
        total_links: int,
        channel: discord.abc.Messageable,
        guild: discord.Guild | None,
        webhook: discord.Webhook | None,
        thread: discord.Thread | None,
        webhook_username: str,
        display_name: str,
        avatar_url: str | None,
        filesize_limit: int,
    ) -> bool:
        folder_path: Path | None = None
        temp_job_dir: Path | None = None
        registered = False
        cfg = self.config
        started_mono = time.monotonic()
        encode_ms = 0
        extracted: ExtractedPost | None = None

        try:
            folder_path = self.storage.allocate_post_folder()
            temp_job_dir = cfg.temp_dir / folder_path.name

            self._set_job_stage(job.message_id, "extracting", link_index - 1)
            extracted = await extract_post(
                url,
                folder_path,
                cfg,
                self.cookie_pool,
                cdn_session=self._cdn_session,
                cdn_http_proxy=self._cdn_http_proxy,
            )
            self._set_job_stage(job.message_id, "probing", link_index - 1)
            files_meta = await process_downloaded_media(
                folder_path=folder_path,
                raw_files=extracted.files,
                config=cfg,
                gif_filenames=extracted.gif_filenames,
            )
            if not files_meta:
                raise ExtractionError("No valid media files left after probing.")

            url_username, url_token = self.storage.generate_unique_route(display_name, job.author_id)
            gallery_url = f"{cfg.public_base_url}/{url_username}/{url_token}"
            created_ts = int(time.time())

            meta: dict[str, Any] = {
                "version": 4,
                "folder_name": folder_path.name,
                "url_username": url_username,
                "url_token": url_token,
                "created_at": datetime.fromtimestamp(created_ts, tz=timezone.utc).isoformat(),
                "created_at_ts": created_ts,
                "original_url": extracted.original_url,
                "tweet_id": extracted.tweet_id,
                "author_name": extracted.author_name,
                "author_handle": extracted.author_handle,
                "post_text": extracted.post_text,
                "stats": extracted.stats.to_dict(),
                "stats_fetched_at_ts": extracted.stats_fetched_at_ts,
                "quoted_media": extracted.quoted_media,
                "quoted_author_name": extracted.quoted_author_name,
                "quoted_author_handle": extracted.quoted_author_handle,
                "quoted_url": extracted.quoted_url,
                "extractor_used": extracted.extractor_used,
                "user_comment": job.user_comment if link_index == 1 else "",
                "files": files_meta,
            }
            self.storage.register_post(folder_path, meta)
            registered = True

            self._set_job_stage(job.message_id, "encoding", link_index - 1)
            enc_started = time.monotonic()
            prepared = await prepare_discord_attachments(
                folder_path=folder_path,
                files_meta=files_meta,
                max_file_size_bytes=filesize_limit,
                config=cfg,
                temp_job_dir=temp_job_dir,
                encode_coordinator=self._encode_coordinator,
            )
            encode_ms = int((time.monotonic() - enc_started) * 1000)

            has_skipped_large = any(att.skipped_too_large for att in prepared)
            batches = _group_attachments_into_batches(prepared, filesize_limit)

            first_content = _build_first_message_content(
                extracted=extracted,
                gallery_url=gallery_url,
                user_comment=job.user_comment if link_index == 1 else "",
                link_index=link_index,
                total_links=total_links,
                has_skipped_large_media=has_skipped_large,
            )

            self._set_job_stage(job.message_id, "uploading", link_index - 1)
            sent_message_ids: list[int] = []
            first_batch = batches[0] if batches else []
            first_ids = await self._send_batch_message(
                channel,
                webhook,
                thread,
                content=first_content,
                attachments=first_batch,
                username=webhook_username,
                avatar_url=avatar_url,
            )
            sent_message_ids.extend(first_ids)

            if sent_message_ids:
                first_msg_id = sent_message_ids[0]
                partial = channel.get_partial_message(first_msg_id)
                if cfg.add_delete_reaction:
                    try:
                        await partial.add_reaction(DELETE_EMOJI)
                    except discord.DiscordException as exc:
                        logger.warning("Failed to add %s reaction: %s", DELETE_EMOJI, exc)
                if cfg.add_like_reaction:
                    try:
                        await partial.add_reaction(LIKE_EMOJI)
                    except discord.DiscordException as exc:
                        logger.warning("Failed to add %s reaction: %s", LIKE_EMOJI, exc)

            for extra_batch in batches[1:]:
                extra_ids = await self._send_batch_message(
                    channel,
                    webhook,
                    thread,
                    content=None,
                    attachments=extra_batch,
                    username=webhook_username,
                    avatar_url=avatar_url,
                )
                sent_message_ids.extend(extra_ids)

            self.storage.attach_discord_messages(
                folder_name=folder_path.name,
                guild_id=guild.id if guild else job.guild_id,
                channel_id=job.channel_id,
                parent_channel_id=job.parent_channel_id,
                webhook_id=webhook.id if webhook else None,
                author_id=job.author_id,
                author_display_name=display_name,
                bot_message_ids=sent_message_ids,
                gallery_url=gallery_url,
            )

            self.storage.release_active_folder(folder_path.name)
            notices = await asyncio.to_thread(self.storage.ensure_free_space)
            if notices:
                self._spawn_task(self.apply_deleted_notices(notices))

            if self._telemetry is not None:
                total_bytes = sum(int(item.get("size_bytes") or 0) for item in files_meta)
                total_ms = int((time.monotonic() - started_mono) * 1000)
                try:
                    await asyncio.to_thread(
                        self._telemetry.record_post_event,
                        success=True,
                        guild_id=guild.id if guild else job.guild_id,
                        channel_id=job.channel_id,
                        author_id=job.author_id,
                        author_display_name=display_name,
                        author_avatar_url=avatar_url,
                        tweet_id=extracted.tweet_id,
                        author_handle=extracted.author_handle,
                        extractor_used=extracted.extractor_used,
                        cookie_name=extracted.cookie_used,
                        files_count=len(files_meta),
                        total_bytes=total_bytes,
                        encode_ms=encode_ms,
                        total_ms=total_ms,
                    )
                except Exception:
                    logger.debug("Telemetry record_post_event failed on success.", exc_info=True)

            return True

        except ExtractionError as exc:
            logger.warning("Extraction failed for %s: %s", url, exc)
            if folder_path is not None:
                if registered:
                    self.storage.delete_post(folder_path.name, reason=None)
                else:
                    shutil.rmtree(folder_path, ignore_errors=True)
            if self._telemetry is not None:
                total_ms = int((time.monotonic() - started_mono) * 1000)
                try:
                    await asyncio.to_thread(
                        self._telemetry.record_post_event,
                        success=False,
                        guild_id=guild.id if guild else job.guild_id,
                        channel_id=job.channel_id,
                        author_id=job.author_id,
                        author_display_name=display_name,
                        author_avatar_url=avatar_url,
                        tweet_id=extracted.tweet_id if extracted else "",
                        author_handle=extracted.author_handle if extracted else "",
                        extractor_used=extracted.extractor_used if extracted else "",
                        cookie_name=extracted.cookie_used if extracted else "",
                        total_ms=total_ms,
                        error_message=str(exc),
                    )
                except Exception:
                    logger.debug("Telemetry record_post_event failed on ExtractionError.", exc_info=True)
            return False

        except Exception as exc:
            logger.exception("Failed processing URL %s for message %d", url, job.message_id)
            if folder_path is not None and not registered:
                shutil.rmtree(folder_path, ignore_errors=True)
            if self._telemetry is not None:
                total_ms = int((time.monotonic() - started_mono) * 1000)
                try:
                    await asyncio.to_thread(
                        self._telemetry.record_post_event,
                        success=False,
                        guild_id=guild.id if guild else job.guild_id,
                        channel_id=job.channel_id,
                        author_id=job.author_id,
                        author_display_name=display_name,
                        author_avatar_url=avatar_url,
                        tweet_id=extracted.tweet_id if extracted else "",
                        author_handle=extracted.author_handle if extracted else "",
                        extractor_used=extracted.extractor_used if extracted else "",
                        cookie_name=extracted.cookie_used if extracted else "",
                        total_ms=total_ms,
                        error_message=f"{type(exc).__name__}: {exc}",
                    )
                except Exception:
                    logger.debug("Telemetry record_post_event failed on exception.", exc_info=True)
            return False

        finally:
            if folder_path is not None:
                self.storage.release_active_folder(folder_path.name)
            if temp_job_dir is not None and temp_job_dir.exists():
                shutil.rmtree(temp_job_dir, ignore_errors=True)
            reclaim_process_memory()

    # ------------------------------------------------------------------
    # Self-moderation via ❌ reaction
    # ------------------------------------------------------------------

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.user and payload.user_id == self.user.id:
            return
        if str(payload.emoji) != DELETE_EMOJI:
            return

        meta = self.storage.get_post_by_message_id(payload.message_id)
        if not meta:
            return

        discord_info = meta.get("discord") or {}
        author_id = discord_info.get("author_id")
        is_author = author_id is not None and int(author_id) == int(payload.user_id)

        is_moderator = False
        if not is_author and payload.guild_id is not None:
            guild = self.get_guild(payload.guild_id)
            if guild is not None:
                member = payload.member or guild.get_member(payload.user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(payload.user_id)
                    except discord.DiscordException:
                        member = None
                if member is not None:
                    channel_obj = guild.get_channel_or_thread(payload.channel_id)
                    if channel_obj is None:
                        channel_obj = await self._resolve_channel(payload.channel_id)
                    if channel_obj is not None and hasattr(channel_obj, "permissions_for"):
                        if channel_obj.permissions_for(member).manage_messages:  # type: ignore[union-attr]
                            is_moderator = True

        if not is_author and not is_moderator:
            return

        await self.retract_post_messages(meta)

        folder_name = meta.get("folder_name")
        if folder_name and self.config.delete_files_on_retract:
            self.storage.delete_post(str(folder_name), reason=None)
            logger.info("Retracted post %s by user %d.", folder_name, payload.user_id)

    async def retract_post_messages(self, meta: dict[str, Any]) -> dict[str, int]:
        """Deletes all Discord webhook/bot messages associated with an archived post."""
        discord_info = meta.get("discord") or {}
        channel_id = discord_info.get("channel_id")
        bot_message_ids: list[int] = [int(mid) for mid in (discord_info.get("bot_message_ids") or [])]
        webhook_id = discord_info.get("webhook_id")

        if not channel_id or not bot_message_ids:
            return {"deleted_messages": 0, "failed_messages": 0}

        channel = await self._resolve_channel(int(channel_id))
        webhook: discord.Webhook | None = None
        thread: discord.Thread | None = None
        if channel is not None and webhook_id is not None:
            webhook, thread = await self._get_or_create_webhook(channel)
            if webhook is not None and webhook.id != int(webhook_id):
                try:
                    webhook = await self.fetch_webhook(int(webhook_id))
                except discord.DiscordException:
                    webhook = None

        deleted_count = 0
        failed_count = 0

        for msg_id in bot_message_ids:
            deleted = False
            if webhook is not None:
                try:
                    if thread is not None:
                        await webhook.delete_message(msg_id, thread=thread)
                    else:
                        await webhook.delete_message(msg_id)
                    deleted = True
                except discord.NotFound:
                    deleted = True
                except discord.DiscordException:
                    deleted = False

            if not deleted and channel is not None:
                try:
                    await channel.get_partial_message(msg_id).delete()
                    deleted = True
                except discord.NotFound:
                    deleted = True
                except discord.DiscordException as exc:
                    logger.warning("Could not delete message %d on retract: %s", msg_id, exc)

            if deleted:
                deleted_count += 1
            else:
                failed_count += 1

        return {"deleted_messages": deleted_count, "failed_messages": failed_count}

    # ------------------------------------------------------------------
    # FIFO cleanup message editing (`deleted from bot server: <t:...:f>`)
    # ------------------------------------------------------------------

    async def apply_deleted_notices(self, notices: list[DeletedPostNotice]) -> None:
        for notice in notices:
            try:
                channel = await self._resolve_channel(notice.channel_id)
                if channel is None:
                    continue

                try:
                    msg = await channel.fetch_message(notice.message_id)
                except discord.DiscordException:
                    continue

                new_content = _inject_deletion_marker(
                    msg.content,
                    notice.discord_marker,
                    notice.gallery_url,
                )
                if new_content == msg.content:
                    continue

                if notice.webhook_id is not None or msg.webhook_id is not None:
                    wh_id = notice.webhook_id or msg.webhook_id
                    assert wh_id is not None
                    thread: discord.Thread | None = channel if isinstance(channel, discord.Thread) else None
                    try:
                        webhook = await self.fetch_webhook(int(wh_id))
                        if thread is not None:
                            await webhook.edit_message(notice.message_id, content=new_content, thread=thread)
                        else:
                            await webhook.edit_message(notice.message_id, content=new_content)
                    except discord.DiscordException as exc:
                        logger.warning("Webhook edit failed for message %d: %s", notice.message_id, exc)
                    continue

                await msg.edit(content=new_content)
            except discord.DiscordException as exc:
                logger.warning("Could not edit deleted-post notice on message %d: %s", notice.message_id, exc)
