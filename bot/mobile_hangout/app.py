import asyncio
import logging
import random
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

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


class HangoutApp:
    def __init__(self, settings: HangoutSettings, ai_settings: AISettings):
        self.settings = settings
        self.store = HangoutStore(settings.database_path, settings.database_url)
        self._members_by_id: dict[str, Member] = {}
        self._members_by_thread: dict[int, dict[str, Member]] = {}
        self._initialized_group_threads: set[int] = set()
        self._thread_stores: dict[int, HangoutStore] = {}
        self._thread_commands: dict[int, CommandHandler] = {}
        self._reply_semaphore = asyncio.Semaphore(2)
        self._reply_tasks: set[asyncio.Task[None]] = set()
        self._replying_message_ids: set[str] = set()
        self._attention_event = asyncio.Event()
        self._attention_error: InstagramChallengeError | None = None
        self._realtime_connected = False
        self._processed_realtime_ids: OrderedDict[tuple[int, str], None] = OrderedDict()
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
        await self.brain.initialize()
        await self.instagram.login()
        await self.instagram.select_group(self.store)
        await self.instagram.select_dm_thread()
        for thread_id in self.instagram.group_thread_ids:
            self.store_for_thread(thread_id)
        self._klipy = KlipyService(
            self.settings.klipy_api_key,
            self.instagram.user_id,
            self.store,
        )
        await self.refresh_members()
        for thread_id in self.instagram.group_thread_ids:
            store = self.store_for_thread(thread_id)
            disclosure_state = await store.get_state("bot_disclosure_sent")
            if disclosure_state in {"true", "unknown"}:
                continue
            try:
                await self.send_text(
                    f"Hey squad, I'm @{self.instagram.username}, an AI bot. "
                    "I can reply when mentioned and help with ML squad commands—try /help.",
                    thread_id=thread_id,
                )
            except InstagramSendOutcomeUnknown:
                await store.set_state("bot_disclosure_sent", "unknown")
                logging.error(
                    "Bot disclosure delivery is unknown for group %s; it will not be retried automatically.",
                    thread_id,
                )
            else:
                await store.set_state("bot_disclosure_sent", "true")
        logging.info(
            "Hangout bot connected to %s groups as @%s.",
            len(self.instagram.group_thread_ids),
            self.instagram.username,
        )
        realtime_worker = await self._start_realtime()

        workers = [
            asyncio.create_task(
                self._refresh_members_loop(),
                name="group-member-refresh",
            ),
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
        workers.append(realtime_worker)
        try:
            await asyncio.gather(*workers)
        finally:
            youtube_worker = next(
                worker for worker in workers if worker.get_name() == "youtube-send-queue"
            )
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

    async def _start_realtime(self) -> asyncio.Task[None]:
        try:
            await self.instagram.connect_realtime(self._on_realtime_message)
        except InstagramChallengeError:
            raise
        except Exception as error:
            logging.error(
                "Instagram realtime inbox connection failed (%s).",
                type(error).__name__,
            )
            try:
                await self.instagram.disconnect_realtime()
            except Exception as cleanup_error:
                logging.warning(
                    "Instagram realtime cleanup failed (%s).",
                    type(cleanup_error).__name__,
                )
            raise RuntimeError(
                "Instagram realtime inbox connection failed; bot startup stopped."
            ) from error

        self._realtime_connected = True
        logging.info("Instagram realtime connected; inbox polling is disabled.")
        return asyncio.create_task(
            self._realtime_reader_loop(),
            name="instagram-realtime-reader",
        )

    def _on_realtime_message(self, payload: object) -> None:
        task = asyncio.create_task(
            self._process_realtime_message(payload),
            name="instagram-realtime-message",
        )
        self._reply_tasks.add(task)
        task.add_done_callback(self._reply_task_done)

    async def _realtime_reader_loop(self) -> None:
        while True:
            try:
                await self.instagram.realtime_read_once()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                try:
                    if not await self.instagram.realtime_ping():
                        raise ConnectionError("Instagram realtime ping failed.")
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    await self._disable_realtime(error)
                    raise RuntimeError("Instagram realtime connection was lost.") from error
            except Exception as error:
                await self._disable_realtime(error)
                raise RuntimeError("Instagram realtime connection was lost.") from error

    async def _disable_realtime(self, error: Exception) -> None:
        self._realtime_connected = False
        logging.warning(
            "Instagram realtime stopped (%s); inbox processing cannot continue.",
            type(error).__name__,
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
        for thread_id in self.instagram.group_thread_ids:
            if thread_id == getattr(self.instagram, "_thread_id", None):
                members = await self.instagram.fetch_members()
            else:
                members = await self.instagram.fetch_members(thread_id)
            store = self.store_for_thread(thread_id)
            changes = await store.update_members(members, self.instagram.user_id)
            current_members = {
                member.user_id: member
                for member in members
                if member.user_id != self.instagram.user_id
            }
            previous_members = self._members_by_thread.get(thread_id, {})
            announce_changes = thread_id in self._initialized_group_threads
            self._members_by_thread[thread_id] = current_members
            self._initialized_group_threads.add(thread_id)
            if thread_id == getattr(self.instagram, "_thread_id", None):
                self._members_by_id = current_members
            if announce_changes:
                notification_kwargs = (
                    {}
                    if thread_id == getattr(self.instagram, "_thread_id", None)
                    else {"thread_id": thread_id}
                )
                for user_id in changes["joined"]:
                    await self._announce_member_change(
                        current_members[user_id],
                        joining=True,
                        **notification_kwargs,
                    )
                for user_id in changes["left"]:
                    await self._announce_member_change(
                        previous_members[user_id],
                        joining=False,
                        **notification_kwargs,
                    )
            if any(changes.values()):
                logging.info(
                    "Group %s roster changed: joined=%s left=%s renamed=%s",
                    thread_id,
                    len(changes["joined"]),
                    len(changes["left"]),
                    len(changes["renamed"]),
                )

    async def _announce_member_change(
        self,
        member: Member,
        joining: bool,
        thread_id: int | None = None,
    ) -> None:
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
        await self.send_text(message, thread_id=thread_id)
        try:
            gif = await self.klipy.find_new_gif(gif_query)
            await self.send_gif(gif, thread_id=thread_id)
        except MediaError as error:
            logging.warning("Automatic member-event GIF unavailable: %s", error)

    async def _process_realtime_message(self, payload: object) -> None:
        reference = self.instagram.realtime_message_reference(payload)
        if reference is None:
            return
        if reference in self._processed_realtime_ids:
            return
        self._processed_realtime_ids[reference] = None
        if len(self._processed_realtime_ids) > 2000:
            self._processed_realtime_ids.popitem(last=False)
        message = await self.instagram.fetch_realtime_message(payload)
        if message is None or message.is_bot:
            return
        self._schedule_message_reply(message, self._username_for(message))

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
                group_thread_ids = self.instagram.group_thread_ids
                primary_thread_id = getattr(self.instagram, "_thread_id", None)
                use_primary_handler = message.is_group and (
                    not group_thread_ids or message.thread_id == primary_thread_id
                )
                if use_primary_handler:
                    await self.scheduler.note_human_message(message.sent_at)
                if use_primary_handler:
                    handler = self.commands
                else:
                    handler = self._command_handler_for_thread(message.thread_id)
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
        if thread_id == getattr(self.instagram, "_thread_id", None):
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

    def _command_handler_for_thread(self, thread_id: int) -> CommandHandler:
        if thread_id == getattr(self.instagram, "_thread_id", None):
            return self.commands
        handler = self._thread_commands.get(thread_id)
        if handler is None:
            handler = CommandHandler(self, thread_id=thread_id)
            self._thread_commands[thread_id] = handler
        return handler

    def _username_for(self, message: GroupMessage) -> str:
        if message.is_bot:
            return self.instagram.username
        if message.username:
            return message.username
        members = self._members_by_thread.get(message.thread_id, self._members_by_id)
        member = members.get(message.user_id)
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
