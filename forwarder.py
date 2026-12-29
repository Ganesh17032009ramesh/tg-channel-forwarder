"""Userbot message listener and sequential copy/album delivery worker."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from pyrogram import Client, filters
from pyrogram.errors import (
    ChannelPrivate,
    ChatForwardsRestricted,
    ChatWriteForbidden,
    FloodWait,
    PeerIdInvalid,
    RPCError,
    UserBannedInChannel,
)
from pyrogram.types import Message

from database import Database

logger = logging.getLogger(__name__)

_MEDIA_GROUP_TTL_SECONDS = 180.0
_MEDIA_GROUP_SETTLE_SECONDS = 1.2


@dataclass(frozen=True)
class ForwardJob:
    source_chat_id: int
    message_id: int
    is_media_group: bool
    media_group_id: str | None = None


class ForwarderService:
    """Watches configured channels on the user client and copies posts to mapped groups."""

    def __init__(
        self,
        user_client: Client,
        db: Database,
        max_retries: int = 2,
    ) -> None:
        self.user_client = user_client
        self.db = db
        self.max_retries = max_retries
        self._queue: asyncio.Queue[ForwardJob | None] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._seen_media_groups: dict[tuple[int, str], float] = {}

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    def register_handlers(self) -> None:
        @self.user_client.on_message(filters.channel & ~filters.service)
        async def _on_channel_message(_client: Client, message: Message) -> None:
            await self._handle_incoming(message)

    async def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._worker_loop(), name="forwarder-worker"
            )
            logger.info("Forwarder worker started.")

    async def stop(self) -> None:
        if self._worker_task is None:
            return
        await self._queue.put(None)
        try:
            await asyncio.wait_for(self._worker_task, timeout=15)
        except asyncio.TimeoutError:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None
        logger.info("Forwarder worker stopped.")

    def _prune_seen_media_groups(self, now: float) -> None:
        expired = [
            key
            for key, seen_at in self._seen_media_groups.items()
            if now - seen_at > _MEDIA_GROUP_TTL_SECONDS
        ]
        for key in expired:
            self._seen_media_groups.pop(key, None)

    async def _handle_incoming(self, message: Message) -> None:
        if not message.chat:
            return
        if self.db.is_paused():
            return

        source_chat_id = message.chat.id
        targets = self.db.get_active_targets(source_chat_id)
        if not targets:
            return

        media_group_id = (
            str(message.media_group_id) if message.media_group_id is not None else None
        )
        if media_group_id is not None:
            now = time.monotonic()
            self._prune_seen_media_groups(now)
            key = (source_chat_id, media_group_id)
            if key in self._seen_media_groups:
                return
            self._seen_media_groups[key] = now

        job = ForwardJob(
            source_chat_id=source_chat_id,
            message_id=message.id,
            is_media_group=media_group_id is not None,
            media_group_id=media_group_id,
        )
        await self._queue.put(job)
        logger.info(
            "Queued %s %s from %s (%d target group(s))",
            "album" if job.is_media_group else "message",
            job.message_id,
            job.source_chat_id,
            len(targets),
        )

    async def _worker_loop(self) -> None:
        while True:
            job = await self._queue.get()
            if job is None:
                self._queue.task_done()
                break

            try:
                await self._process_job(job)
            except Exception:
                logger.exception(
                    "Unexpected error while processing job %s from %s",
                    job.message_id,
                    job.source_chat_id,
                )
            finally:
                self._queue.task_done()

    async def _process_job(self, job: ForwardJob) -> None:
        if self.db.is_paused():
            logger.info("Skipping queued msg %s because forwarding is paused.", job.message_id)
            return

        if job.is_media_group:
            # Give Telegram a moment to index every item in the album.
            await asyncio.sleep(_MEDIA_GROUP_SETTLE_SECONDS)

        targets = self.db.get_active_targets(job.source_chat_id)
        if not targets:
            return

        delay = self.db.get_delay_seconds()
        for idx, (group_id, group_title) in enumerate(targets):
            if group_id == job.source_chat_id:
                logger.warning("Skipping self-target route %s -> %s", job.source_chat_id, group_id)
                continue
            if self.db.is_paused():
                logger.info("Forwarding paused mid-job; stopping remaining targets.")
                return

            success = await self._copy_to_target(job, group_id, group_title)
            if success:
                self.db.record_success(job.source_chat_id, group_id)
            if idx < len(targets) - 1 and delay > 0:
                await asyncio.sleep(delay)

    async def _copy_to_target(
        self, job: ForwardJob, target_id: int, target_title: str
    ) -> bool:
        for attempt in range(self.max_retries + 1):
            try:
                if job.is_media_group:
                    await self.user_client.copy_media_group(
                        chat_id=target_id,
                        from_chat_id=job.source_chat_id,
                        message_id=job.message_id,
                    )
                else:
                    await self.user_client.copy_message(
                        chat_id=target_id,
                        from_chat_id=job.source_chat_id,
                        message_id=job.message_id,
                    )
                logger.info(
                    "Copied %s %s: %s -> %s (%s)",
                    "album" if job.is_media_group else "msg",
                    job.message_id,
                    job.source_chat_id,
                    target_title,
                    target_id,
                )
                return True
            except FloodWait as exc:
                wait_seconds = int(getattr(exc, "value", 5)) + 1
                logger.warning(
                    "FloodWait (%ds) while sending to %s (%s) [attempt %d/%d]",
                    wait_seconds,
                    target_title,
                    target_id,
                    attempt + 1,
                    self.max_retries + 1,
                )
                if attempt >= self.max_retries:
                    self.db.record_failure(
                        job.source_chat_id,
                        target_id,
                        f"FloodWait ({wait_seconds}s) retries exhausted",
                    )
                    return False
                await asyncio.sleep(wait_seconds)
            except ChatForwardsRestricted:
                msg = "Source channel has content protection enabled (cannot copy)"
                logger.warning("%s: %s", msg, job.source_chat_id)
                self.db.record_failure(job.source_chat_id, target_id, msg)
                return False
            except (ChatWriteForbidden, UserBannedInChannel) as exc:
                msg = f"No permission to send in group ({type(exc).__name__})"
                logger.warning("%s: %s (%s)", msg, target_title, target_id)
                self.db.record_failure(job.source_chat_id, target_id, msg)
                return False
            except (ChannelPrivate, PeerIdInvalid) as exc:
                msg = f"Chat inaccessible ({type(exc).__name__})"
                logger.warning("%s: %s (%s)", msg, target_title, target_id)
                self.db.record_failure(job.source_chat_id, target_id, msg)
                return False
            except RPCError as exc:
                msg = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "RPC error copying to %s (%s) [attempt %d/%d]: %s",
                    target_title,
                    target_id,
                    attempt + 1,
                    self.max_retries + 1,
                    msg,
                )
                if attempt >= self.max_retries:
                    self.db.record_failure(job.source_chat_id, target_id, msg)
                    return False
                await asyncio.sleep(1.5)

        return False
