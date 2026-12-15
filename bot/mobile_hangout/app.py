import asyncio
import json
import logging
import random
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiofiles
import aiofiles.os
import aiofiles.ospath
import aiofiles.tempfile

from bot.instagram_client import (
    InstagramChallengeError,
    InstagramClient,
    InstagramSendOutcomeUnknown,
)

from .ai_brain import AIBrain, AISettings
from .commands import CommandHandler
from .config import HangoutSettings
from .media import GifResult, KlipyService, MediaError, YouTubeService
from .models import GroupMessage, Member
from .scheduler import HangoutScheduler
from .storage import HangoutStore


@dataclass(frozen=True)
class _YouTubeDownloadJob:
    url: str
    thread_id: int | None


@dataclass(frozen=True)
class _YouTubeSearchJob:
    query: str
    user_id: str
    thread_id: int | None


class _SeenMessageIds:
    def __init__(self, path: Path, limit: int = 20000):
        self.path = path
        self.limit = limit
        self._ids: OrderedDict[str, None] = OrderedDict()
        self._lock = asyncio.Lock()
        self._loaded = False

    async def load(self) -> None:
        if self._loaded:
            return
        async with self._lock:
            if self._loaded:
                return
            if await aiofiles.ospath.exists(str(self.path)):
                async with aiofiles.open(self.path, "r", encoding="utf-8") as file:
                    saved_ids = json.loads(await file.read())
                if not isinstance(saved_ids, list) or not all(
                    isinstance(message_id, str) for message_id in saved_ids
                ):
                    raise ValueError("Saved Instagram message IDs have an invalid format.")
                self._ids.update((message_id, None) for message_id in saved_ids[-self.limit:])
            self._loaded = True

    async def remember(self, message_ids: list[str]) -> set[str]:
        await self.load()
        async with self._lock:
            new_ids = {message_id for message_id in message_ids if message_id not in self._ids}
            for message_id in message_ids:
                if message_id in self._ids:
                    self._ids.move_to_end(message_id)
                    continue
                self._ids[message_id] = None
                while len(self._ids) > self.limit:
                    self._ids.popitem(last=False)
            if new_ids:
                await aiofiles.os.makedirs(str(self.path.parent), exist_ok=True)
                temporary_path = self.path.with_suffix(self.path.suffix + ".tmp")
                async with aiofiles.open(
                    temporary_path,
                    "w",
                    encoding="utf-8",
                ) as file:
                    await file.write(json.dumps(list(self._ids)))
                await aiofiles.os.replace(str(temporary_path), str(self.path))
            return new_ids


class HangoutApp:
    def __init__(self, settings: HangoutSettings, ai_settings: AISettings):
        self.settings = settings
        self.store = HangoutStore(settings.database_path, settings.database_url)
        self._members_by_id: dict[str, Member] = {}
        self._group_members_initialized = False
        self._thread_stores: dict[int, HangoutStore] = {}
        self._reply_semaphore = asyncio.Semaphore(2)
        self._reply_tasks: set[asyncio.Task[None]] = set()
        self._replying_message_ids: set[str] = set()
        self._attention_event = asyncio.Event()
        self._attention_error: InstagramChallengeError | None = None
        self._realtime_event = asyncio.Event()
        self._realtime_connected = False
        self._seen_message_ids = _SeenMessageIds(
            settings.database_path.parent / "seen_message_ids.json"
        )
        self.instagram = InstagramClient(settings)
        self.brain = AIBrain(ai_settings)
        self._klipy: KlipyService | None = None
        self.youtube = YouTubeService(settings)
        self._youtube_queue: asyncio.Queue[
            _YouTubeDownloadJob | _YouTubeSearchJob
        ] = asyncio.Queue()
        self.scheduler = HangoutScheduler(self)
        self.commands = CommandHandler(self)

    async def run(self) -> None:
        await self._seen_message_ids.load()
        await self.brain.initialize()
        await self.instagram.login()
        await self.instagram.select_group(self.store)
        await self.instagram.select_dm_thread()
        self.store_for_thread(self.instagram.thread_id)
        self._klipy = KlipyService(
            self.settings.klipy_api_key,
            self.instagram.user_id,
            self.store,
        )
        await self.refresh_members()
        await self._bootstrap_recent_messages()
        disclosure_state = await self.store.get_state("bot_disclosure_sent")
        if disclosure_state not in {"true", "unknown"}:
            try:
                await self.send_text(
                    f"Hey squad, I'm @{self.instagram.username}, an AI bot. "
                    "I can reply when mentioned and help with ML squad commands—try /help."
                )
            except InstagramSendOutcomeUnknown:
                await self.store.set_state("bot_disclosure_sent", "unknown")
                logging.error(
                    "Bot disclosure delivery is unknown; it will not be retried automatically."
                )
            else:
                await self.store.set_state("bot_disclosure_sent", "true")
        logging.info(
            "Hangout bot connected to the selected private group as @%s.",
            self.instagram.username,
        )
        realtime_worker = await self._start_realtime()

        workers = [
            asyncio.create_task(
                self._poll_selected_group(),
                name="instagram-selected-group-poll",
            ),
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
                self._raise_on_instagram_attention(),
                name="instagram-attention-stop",
            ),
        ]
        if realtime_worker is not None:
            workers.append(realtime_worker)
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
            reply_tasks = tuple(self._reply_tasks)
            for task in reply_tasks:
                task.cancel()
            await asyncio.gather(*reply_tasks, return_exceptions=True)
            if not youtube_worker.done():
                await self._youtube_queue.join()
                youtube_worker.cancel()
            await asyncio.gather(youtube_worker, return_exceptions=True)
            if self._realtime_connected:
                try:
                    await self.instagram.disconnect_realtime()
                except Exception as error:
                    logging.warning(
                        "Instagram realtime shutdown failed (%s).",
                        type(error).__name__,
                    )
                self._realtime_connected = False

    async def _start_realtime(self) -> asyncio.Task[None] | None:
        try:
            await self.instagram.connect_realtime(self._on_realtime_message)
        except InstagramChallengeError:
            raise
        except Exception as error:
            logging.warning(
                "Instagram realtime unavailable (%s); using %s-second inbox polling fallback.",
                type(error).__name__,
                self.settings.poll_seconds,
            )
            try:
                await self.instagram.disconnect_realtime()
            except Exception as cleanup_error:
                logging.warning(
                    "Instagram realtime cleanup failed (%s).",
                    type(cleanup_error).__name__,
                )
            return None

        self._realtime_connected = True
        logging.info(
            "Instagram realtime connected; inbox polling remains as a %s-second fallback.",
            self.settings.poll_seconds,
        )
        return asyncio.create_task(
            self._realtime_reader_loop(),
            name="instagram-realtime-reader",
        )

    def _on_realtime_message(self, _payload: object) -> None:
        self._realtime_event.set()

    async def _realtime_reader_loop(self) -> None:
        while True:
            try:
                await self.instagram.realtime_read_once()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                try:
                    await self.instagram.realtime_ping()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    await self._disable_realtime(error)
                    return
            except Exception as error:
                await self._disable_realtime(error)
                return

    async def _disable_realtime(self, error: Exception) -> None:
        self._realtime_connected = False
        self._realtime_event.set()
        logging.warning(
            "Instagram realtime stopped (%s); falling back to inbox polling every %s seconds.",
            type(error).__name__,
            self.settings.poll_seconds,
        )
        try:
            await self.instagram.disconnect_realtime()
        except Exception as cleanup_error:
            logging.warning(
                "Instagram realtime cleanup failed (%s).",
                type(cleanup_error).__name__,
            )

    def queue_youtube(self, url: str, thread_id: int | None = None) -> None:
        self._youtube_queue.put_nowait(_YouTubeDownloadJob(url, thread_id))

    def queue_youtube_search(
        self,
        query: str,
        user_id: str,
        thread_id: int | None = None,
    ) -> None:
        self._youtube_queue.put_nowait(_YouTubeSearchJob(query, user_id, thread_id))

    async def _youtube_send_worker(self) -> None:
        while True:
            job = await self._youtube_queue.get()
            try:
                if isinstance(job, _YouTubeSearchJob):
                    results = await self.youtube.search(job.query)
                    if not results:
                        await self.send_text(
                            "No matching YouTube videos found. Try different search terms or paste a YouTube link.",
                            thread_id=job.thread_id,
                        )
                    else:
                        store = (
                            self.store
                            if job.thread_id is None
                            else self.store_for_thread(job.thread_id)
                        )
                        await store.set_json_state(
                            f"youtube_search_results:{job.user_id}",
                            results,
                        )
                        lines = [f'YouTube results for "{job.query}":']
                        for index, result in enumerate(results, start=1):
                            lines.append(f'{index}. {result["title"]}\n{result["url"]}')
                        lines.append("Choose one with /yt 1-4.")
                        await self.send_text("\n".join(lines), thread_id=job.thread_id)
                else:
                    await self.youtube.send_or_link(
                        job.url,
                        self,
                        thread_id=job.thread_id,
                    )
            except MediaError as error:
                await self.send_text(str(error), thread_id=job.thread_id)
            except InstagramSendOutcomeUnknown:
                logging.error(
                    "Instagram video send outcome is unknown; the clip will not be retried."
                )
            finally:
                self._youtube_queue.task_done()

    async def send_text(self, text: str, thread_id: int | None = None) -> None:
        target_thread_id = self.instagram.thread_id if thread_id is None else thread_id
        store = self.store_for_thread(target_thread_id)
        for chunk in self._split_text(text):
            sent = await self.instagram.send_text(chunk, target_thread_id)
            await store.save_message(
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
        await store.save_message(
            sent.message_id,
            self.instagram.user_id,
            self.instagram.username,
            "[video shared]",
            sent.sent_at,
            True,
        )

    async def send_gif(self, gif: GifResult, thread_id: int | None = None) -> None:
        async with aiofiles.tempfile.TemporaryDirectory(
            prefix="ml-hangout-gif-",
        ) as temp_dir:
            path = Path(temp_dir) / "klipy-animation.mp4"
            await self.klipy.download_mp4(gif.video_url, path)
            await self.send_video(path, thread_id)
        await self.klipy.store.record_gif(
            gif.gif_id,
            datetime.now(timezone.utc).isoformat(),
        )

    async def refresh_members(self) -> None:
        members = await self.instagram.fetch_members()
        changes = await self.store.update_members(members, self.instagram.user_id)
        current_members = {
            member.user_id: member
            for member in members
            if member.user_id != self.instagram.user_id
        }
        announce_changes = self._group_members_initialized
        previous_members = self._members_by_id
        self._members_by_id = current_members
        self._group_members_initialized = True
        if announce_changes:
            for user_id in changes["joined"]:
                await self._announce_member_change(current_members[user_id], joining=True)
            for user_id in changes["left"]:
                await self._announce_member_change(previous_members[user_id], joining=False)
        if any(changes.values()):
            logging.info(
                "Group roster changed: joined=%s left=%s renamed=%s",
                len(changes["joined"]),
                len(changes["left"]),
                len(changes["renamed"]),
            )

    async def _announce_member_change(self, member: Member, joining: bool) -> None:
        if joining:
            message = random.choice(
                (
                    f"🚨 Plot twist: @{member.username} just entered the lobby! Hide the feed, "
                    "queue the dramatic music, and save them a seat. Welcome to the chaos! 🎉",
                    f"✨ A new legend has spawned: @{member.username}! The squad is now "
                    "officially 37% more powerful. Welcome aboard! 🫡",
                    f"📣 Everyone act casual—@{member.username} has arrived! Too late, "
                    "the welcome committee is already making a scene. 🎊",
                )
            )
            gif_query = "funny dramatic welcome celebration"
        else:
            message = random.choice(
                (
                    f"🎬 And just like that, @{member.username} exits the lobby. "
                    "Cue the slow-motion wave and one unnecessarily dramatic soundtrack. Farewell! 👋",
                    f"🫡 @{member.username} has left the battlefield! The squad will remember "
                    "the brave taps, the missed pings, and the good times. Until next queue! 🥲",
                    f"🚪 @{member.username} has left the chat—somebody close the lobby door "
                    "before the dramatic wind gets in. You will be missed! 👋",
                )
            )
            gif_query = "funny dramatic goodbye farewell"
        await self.send_text(message)
        try:
            gif = await self.klipy.find_new_gif(gif_query)
            await self.send_gif(gif)
        except MediaError as error:
            logging.warning("Automatic member-event GIF unavailable: %s", error)

    async def _bootstrap_recent_messages(self) -> None:
        messages = sorted(
            self._selected_group_messages(await self.instagram.fetch_messages()),
            key=lambda message: (message.sent_at, message.message_id),
        )
        await self._remember_messages(messages)

    async def _poll_selected_group(self) -> None:
        while True:
            messages = sorted(
                self._selected_group_messages(
                    await self.instagram.fetch_messages()
                ),
                key=lambda message: (message.sent_at, message.message_id),
            )
            new_ids = await self._remember_messages(messages)

            for message in messages:
                if message.is_bot or message.message_id not in new_ids:
                    continue
                self._schedule_message_reply(message, self._username_for(message))
            await self._wait_for_inbox_activity()

    async def _remember_messages(self, messages: list[GroupMessage]) -> set[str]:
        new_ids = await self._seen_message_ids.remember(
            [message.message_id for message in messages]
        )
        for message in messages:
            await self.store_for_thread(message.thread_id).save_message(
                message.message_id,
                message.user_id,
                self._username_for(message),
                message.text,
                message.sent_at,
                message.is_bot,
            )
        return new_ids

    async def _wait_for_inbox_activity(self) -> None:
        if not self._realtime_connected:
            await asyncio.sleep(self.settings.poll_seconds)
            return
        try:
            await asyncio.wait_for(
                self._realtime_event.wait(),
                timeout=self.settings.poll_seconds,
            )
        except TimeoutError:
            pass
        self._realtime_event.clear()

    def _schedule_message_reply(self, message: GroupMessage, username: str) -> None:
        if message.message_id in self._replying_message_ids:
            return
        self._replying_message_ids.add(message.message_id)
        task = asyncio.create_task(
            self._handle_message_reply(message, username),
            name="instagram-group-message-reply",
        )
        self._reply_tasks.add(task)
        task.add_done_callback(self._reply_task_done)

    async def _handle_message_reply(
        self,
        message: GroupMessage,
        username: str,
    ) -> None:
        try:
            async with self._reply_semaphore:
                if message.is_group:
                    await self.scheduler.note_human_message(message.sent_at)
                    handler = self.commands
                else:
                    handler = CommandHandler(self, thread_id=message.thread_id)
                await handler.handle(message, username)
        finally:
            self._replying_message_ids.discard(message.message_id)

    def _reply_task_done(self, task: asyncio.Task[None]) -> None:
        self._reply_tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except InstagramChallengeError as error:
            self._attention_error = error
            self._attention_event.set()
        except Exception:
            logging.exception("Instagram group message reply task failed.")

    async def _raise_on_instagram_attention(self) -> None:
        await self._attention_event.wait()
        if self._attention_error is not None:
            raise self._attention_error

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
            store = HangoutStore(
                self.settings.database_path,
                self.settings.database_url,
            )
            self._thread_stores[thread_id] = store
        return store

    def _selected_group_messages(
        self,
        messages: list[GroupMessage],
    ) -> list[GroupMessage]:
        selected_thread_id = self.instagram.thread_id
        selected_dm_thread_id = self.instagram.dm_thread_id
        return [
            message
            for message in messages
            if (
                message.is_group
                and message.thread_id == selected_thread_id
            )
            or (
                not message.is_group
                and selected_dm_thread_id is not None
                and message.thread_id == selected_dm_thread_id
            )
        ]

    def _username_for(self, message: GroupMessage) -> str:
        if message.is_bot:
            return self.instagram.username
        if message.username:
            return message.username
        member = self._members_by_id.get(message.user_id)
        return member.username if member else message.user_id or "group member"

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
