import asyncio
import logging
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.instagram_client import InstagramClient

from .ai_brain import AIBrain, AISettings
from .commands import CommandHandler
from .config import HangoutSettings
from .control import ControlQueue
from .media import GifResult, KlipyService, MediaError, YouTubeService
from .models import GroupMessage, InboxThread
from .scheduler import HangoutScheduler
from .storage import HangoutStore


def inbox_poll_delay(
    last_activity: float | None,
    now: float,
    idle_poll_seconds: int,
) -> float:
    if last_activity is not None and now - last_activity < 180:
        return random.uniform(7, 10)
    return random.uniform(
        max(15, idle_poll_seconds - 5),
        idle_poll_seconds + 5,
    )


class HangoutApp:
    def __init__(self, settings: HangoutSettings, ai_settings: AISettings):
        self.settings = settings
        self.store = HangoutStore(settings.database_path, settings.database_url)
        self._thread_stores: dict[int, HangoutStore] = {}
        self._thread_commands: dict[int, CommandHandler] = {}
        self._inbox_started_at = ""
        self.instagram = InstagramClient(settings)
        self.brain = AIBrain(ai_settings)
        self.control_queue = ControlQueue(
            settings.database_path.parent / "control.sqlite3",
            settings.database_url,
        )
        self._klipy: KlipyService | None = None
        self.youtube = YouTubeService(settings)
        self._youtube_queue: asyncio.Queue[tuple[str, int | None]] = asyncio.Queue()
        self.scheduler = HangoutScheduler(self)
        self.commands = CommandHandler(self)

    async def run(self) -> None:
        interrupted = await asyncio.to_thread(self.control_queue.recover_interrupted)
        if interrupted:
            logging.warning(
                "Recovered %s interrupted control-panel send(s); delivery status is unknown.",
                interrupted,
            )
        await self.instagram.login()
        await self.instagram.select_group(self.store)
        self.store_for_thread(self.instagram.thread_id)
        self._klipy = KlipyService(
            self.settings.klipy_api_key,
            self.instagram.user_id,
            self.store,
        )
        self._inbox_started_at = datetime.now(timezone.utc).isoformat()
        await self.refresh_members()
        await self._bootstrap_recent_messages()
        if self.store.get_state("bot_disclosure_sent") != "true":
            await self.send_text(
                f"Hey squad, I'm @{self.instagram.username}, an AI bot. "
                "I can reply when mentioned and help with ML squad commands—try /help."
            )
            self.store.set_state("bot_disclosure_sent", "true")
        logging.info(
            "Hangout bot connected to the selected private group as @%s.",
            self.instagram.username,
        )

        workers = [
            asyncio.create_task(self._poll_inbox(), name="instagram-inbox-poll"),
            asyncio.create_task(self._refresh_members_loop(), name="group-member-refresh"),
            asyncio.create_task(self.scheduler.run(), name="automatic-post-scheduler"),
            asyncio.create_task(
                self.scheduler.run_fixed_posts(),
                name="fixed-post-scheduler",
            ),
            asyncio.create_task(
                self._youtube_send_worker(),
                name="youtube-send-queue",
            ),
            asyncio.create_task(
                self._control_send_worker(),
                name="control-send-queue",
            ),
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            youtube_worker = workers[4]
            for worker in workers:
                if worker is youtube_worker:
                    continue
                worker.cancel()
            await asyncio.gather(
                *(worker for worker in workers if worker is not youtube_worker),
                return_exceptions=True,
            )
            if not youtube_worker.done():
                await self._youtube_queue.join()
                youtube_worker.cancel()
            await asyncio.gather(youtube_worker, return_exceptions=True)

    def queue_youtube(self, url: str, thread_id: int | None = None) -> None:
        self._youtube_queue.put_nowait((url, thread_id))

    async def _youtube_send_worker(self) -> None:
        while True:
            url, thread_id = await self._youtube_queue.get()
            try:
                await self.youtube.send_or_link(url, self, thread_id=thread_id)
            except MediaError as error:
                await self.send_text(str(error), thread_id=thread_id)
            finally:
                self._youtube_queue.task_done()

    async def _control_send_worker(self) -> None:
        while True:
            item = await asyncio.to_thread(self.control_queue.claim_next)
            if item is None:
                await asyncio.sleep(1)
                continue
            message_id, text = item
            try:
                await self.send_text(text)
            except asyncio.CancelledError:
                await asyncio.to_thread(
                    self.control_queue.mark_failed,
                    message_id,
                    "Send interrupted; delivery may be unknown. Retry may duplicate.",
                )
                raise
            except Exception as error:
                logging.exception("Control panel message %s failed to send.", message_id)
                await asyncio.to_thread(
                    self.control_queue.mark_failed,
                    message_id,
                    f"{type(error).__name__}: {error}",
                )
            else:
                await asyncio.to_thread(self.control_queue.mark_sent, message_id)

    async def send_text(self, text: str, thread_id: int | None = None) -> None:
        target_thread_id = self.instagram.thread_id if thread_id is None else thread_id
        store = self.store_for_thread(target_thread_id)
        for chunk in self._split_text(text):
            sent = await self.instagram.send_text(chunk, target_thread_id)
            store.save_message(
                sent.message_id,
                self.instagram.user_id,
                self.instagram.username,
                sent.text or chunk,
                sent.sent_at,
                True,
            )

    async def send_video(self, path: Path, thread_id: int | None = None) -> None:
        target_thread_id = self.instagram.thread_id if thread_id is None else thread_id
        store = self.store_for_thread(target_thread_id)
        sent = await self.instagram.send_video(path, target_thread_id)
        store.save_message(
            sent.message_id,
            self.instagram.user_id,
            self.instagram.username,
            "[video shared]",
            sent.sent_at,
            True,
        )

    async def send_gif(self, gif: GifResult, thread_id: int | None = None) -> None:
        with TemporaryDirectory(prefix="ml-hangout-gif-") as temp_dir:
            path = Path(temp_dir) / "klipy-animation.mp4"
            await self.klipy.download_mp4(gif.video_url, path)
            await self.send_video(path, thread_id)
        self.klipy.store.record_gif(gif.gif_id, datetime.now(timezone.utc).isoformat())

    async def refresh_members(self) -> None:
        members = await self.instagram.fetch_members()
        changes = self.store.update_members(members, self.instagram.user_id)
        if any(changes.values()):
            logging.info(
                "Group roster changed: joined=%s left=%s renamed=%s",
                len(changes["joined"]),
                len(changes["left"]),
                len(changes["renamed"]),
            )

    async def _bootstrap_recent_messages(self) -> None:
        for thread in await self.instagram.fetch_inbox():
            store = self.store_for_thread(thread.thread_id)
            self._sync_thread_members(thread, store)
            store.save_messages(self._message_records(thread.messages, store))
            store.set_state("inbox_initialized", "true")

    async def _poll_inbox(self) -> None:
        last_human_activity: float | None = None
        while True:
            pending = []
            for thread in await self.instagram.fetch_inbox():
                store = self.store_for_thread(thread.thread_id)
                self._sync_thread_members(thread, store)
                messages = sorted(thread.messages, key=lambda item: item.sent_at)
                new_ids = store.save_messages(self._message_records(messages, store))
                initialized = store.get_state("inbox_initialized") == "true"
                if not initialized:
                    messages = [
                        message
                        for message in messages
                        if message.message_id in new_ids
                        and message.sent_at >= self._inbox_started_at
                    ]
                    store.set_state("inbox_initialized", "true")
                else:
                    messages = [
                        message for message in messages if message.message_id in new_ids
                    ]
                pending.extend((message, store) for message in messages)

            if any(not message.is_bot for message, _ in pending):
                last_human_activity = time.monotonic()

            for message, store in sorted(pending, key=lambda item: item[0].sent_at):
                if message.is_bot:
                    continue
                username = self._username_for(message, store)
                if (
                    message.is_group
                    and message.thread_id == self.instagram.thread_id
                ):
                    self.scheduler.note_human_message(message.sent_at)
                await self._command_handler_for_thread(message.thread_id).handle(
                    message,
                    username,
                )
            await asyncio.sleep(
                inbox_poll_delay(
                    last_human_activity,
                    time.monotonic(),
                    self.settings.poll_seconds,
                )
            )

    async def _refresh_members_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.member_refresh_seconds)
            await self.refresh_members()

    def store_for_thread(self, thread_id: int) -> HangoutStore:
        if thread_id <= 0:
            raise ValueError("Instagram thread IDs must be positive.")
        if thread_id == self.instagram.thread_id:
            self._thread_stores[thread_id] = self.store
            return self.store
        store = self._thread_stores.get(thread_id)
        if store is None:
            path = self.settings.database_path.parent / "inbox" / f"{thread_id}.sqlite3"
            store = HangoutStore(
                path,
                self.settings.database_url,
                schema=f"inbox_{thread_id}",
            )
            self._thread_stores[thread_id] = store
        return store

    def _command_handler_for_thread(self, thread_id: int) -> CommandHandler:
        if thread_id == self.instagram.thread_id:
            return self.commands
        handler = self._thread_commands.get(thread_id)
        if handler is None:
            handler = CommandHandler(self, thread_id)
            self._thread_commands[thread_id] = handler
        return handler

    def _sync_thread_members(self, thread: InboxThread, store: HangoutStore) -> None:
        if not thread.members:
            return
        current = {
            member.user_id: member
            for member in thread.members
            if member.user_id != self.instagram.user_id
        }
        previous = {member.user_id: member for member in store.active_members()}
        if current == previous:
            return
        changes = store.update_members(thread.members, self.instagram.user_id)
        if any(changes.values()):
            logging.info(
                "Inbox thread %s roster changed: joined=%s left=%s renamed=%s",
                thread.thread_id,
                len(changes["joined"]),
                len(changes["left"]),
                len(changes["renamed"]),
            )

    def _message_records(
        self,
        messages: list[GroupMessage],
        store: HangoutStore,
    ) -> list[tuple[str, str, str, str, str, bool]]:
        usernames = {
            member.user_id: member.username
            for member in store.active_members()
        }
        return [
            (
                message.message_id,
                message.user_id,
                self.instagram.username
                if message.is_bot
                else usernames.get(message.user_id, message.user_id or "group member"),
                message.text,
                message.sent_at,
                message.is_bot,
            )
            for message in messages
        ]

    def _username_for(self, message: GroupMessage, store: HangoutStore) -> str:
        if message.is_bot:
            return self.instagram.username
        return next(
            (
                member.username
                for member in store.active_members()
                if member.user_id == message.user_id
            ),
            message.user_id or "group member",
        )

    @property
    def thread_stores(self) -> dict[int, HangoutStore]:
        return dict(self._thread_stores)

    @property
    def klipy(self) -> KlipyService:
        if self._klipy is None:
            raise RuntimeError("Instagram group setup must finish before KLIPY can be used.")
        return self._klipy

    @staticmethod
    def _split_text(text: str, limit: int = 900) -> list[str]:
        remaining = text.strip()
        chunks = []
        while len(remaining) > limit:
            split_at = remaining.rfind("\n", 0, limit)
            if split_at < 1:
                split_at = remaining.rfind(" ", 0, limit)
            if split_at < 1:
                split_at = limit
            chunks.append(remaining[:split_at].strip())
            remaining = remaining[split_at:].strip()
        if remaining:
            chunks.append(remaining)
        return chunks
