import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import aiofiles
import aiofiles.os
import aiofiles.ospath
from aiograpi import Client
from aiograpi.exceptions import (
    ChallengeRequired,
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientRequestTimeout,
    ClientThrottledError,
    ConnectProxyError,
    DirectMessageNotFound,
    DirectThreadNotFound,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

from bot.mobile_hangout.config import HangoutSettings
from bot.mobile_hangout.models import GroupMessage, Member
from bot.mobile_hangout.storage import HangoutStore


_ATTENTION_ERRORS = (
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)
_TRANSIENT_NETWORK_ERRORS = (
    asyncio.TimeoutError,
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientRequestTimeout,
    ClientThrottledError,
    ConnectProxyError,
)


class InstagramChallengeError(RuntimeError):
    """Raised when Instagram requires human verification or blocks the session."""


class InstagramSendOutcomeUnknown(RuntimeError):
    """Raised when a send failed and retrying could duplicate a delivered message."""


class InstagramClient:
    def __init__(self, config: HangoutSettings, client: Client | None = None):
        self.config = config
        self.cl = client or Client()
        self._call_lock = asyncio.Lock()
        self.logged_in = False
        self._thread_id: int | None = None
        self._group_thread_ids: list[int] = []
        self._dm_thread_id: int | None = None
        self._dm_username = ""
        self._thread_is_group: dict[int, bool] = {}

    async def _call(
        self,
        method: Any,
        *args: Any,
        retry_network: bool = True,
        **kwargs: Any,
    ) -> Any:
        retry_delay = 30
        while True:
            try:
                lock_wait_started = time.perf_counter()
                async with self._call_lock:
                    call_started = time.perf_counter()
                    try:
                        return await method(*args, **kwargs)
                    finally:
                        logging.debug(
                            "Instagram API call %s: lock wait %.2fs, request %.2fs.",
                            getattr(method, "__name__", type(method).__name__),
                            call_started - lock_wait_started,
                            time.perf_counter() - call_started,
                        )
            except _ATTENTION_ERRORS as error:
                logging.critical(
                    "Instagram requires human attention; stopping all bot activity. "
                    "Resolve the challenge in the official app, then restart."
                )
                raise InstagramChallengeError(
                    "Instagram login challenge or restriction requires manual attention."
                ) from error
            except _TRANSIENT_NETWORK_ERRORS as error:
                if not retry_network:
                    logging.warning(
                        "Instagram send failed (%s); delivery may be unknown, "
                        "so it will not be retried automatically.",
                        type(error).__name__,
                    )
                    raise InstagramSendOutcomeUnknown(
                        "Instagram send outcome is unknown; automatic retry was skipped."
                    ) from error
                logging.warning(
                    "Temporary Instagram network error (%s); retrying in %s seconds.",
                    type(error).__name__,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 300)

    async def login(self) -> None:
        await aiofiles.os.makedirs(
            str(self.config.session_file.parent),
            exist_ok=True,
        )
        saved_session: dict[str, Any] = {}
        if await aiofiles.ospath.exists(str(self.config.session_file)):
            async with aiofiles.open(
                self.config.session_file,
                "r",
                encoding="utf-8",
            ) as file:
                saved_session = json.loads(await file.read())
            self.cl.set_settings(saved_session)

        saved_session_id = (
            saved_session.get("authorization_data", {}).get("sessionid")
            or saved_session.get("cookies", {}).get("sessionid")
        )
        session_id = self.config.session_id or saved_session_id
        if not session_id:
            raise RuntimeError(
                "Set INSTAGRAM_SESSIONID in .env once, or provide an existing saved Instagram session."
            )

        logging.info("Logging into the configured Instagram account.")
        if not await self._call(self.cl.login_by_sessionid, session_id):
            raise RuntimeError("Instagram rejected the session ID.")
        async with aiofiles.open(
            self.config.session_file,
            "w",
            encoding="utf-8",
        ) as file:
            await file.write(json.dumps(self.cl.get_settings(), indent=4))
        self.logged_in = True
        logging.info("Instagram session authenticated and saved.")

    async def select_group(self, store: HangoutStore) -> None:
        self._require_login()
        self._thread_id = None
        self._group_thread_ids.clear()
        configured_id = self.config.instagram_group_id
        if configured_id:
            try:
                thread_id = self._parse_thread_id(configured_id)
            except RuntimeError:
                logging.warning(
                    "INSTAGRAM_GROUP_ID=%r is invalid; choosing a visible group instead.",
                    configured_id,
                )
            else:
                try:
                    thread = await self._call(self.cl.direct_thread, thread_id, amount=1)
                except DirectThreadNotFound:
                    logging.warning(
                        "Configured Instagram group id=%s is unavailable; choosing a visible group instead.",
                        thread_id,
                    )
                else:
                    if thread.is_group:
                        self._thread_id = thread_id
                        self._register_group(thread_id)
                        await self._save_selected_group(store, thread_id)
                        await self._select_second_group()
                        logging.info("Using configured Instagram group id=%s.", thread_id)
                        return
                    logging.warning(
                        "Configured Instagram thread id=%s is not a group; choosing a visible group instead.",
                        thread_id,
                    )

        group_file = self.config.database_path.parent / "instagram_group_id.txt"
        if await aiofiles.ospath.exists(str(group_file)):
            async with aiofiles.open(group_file, "r", encoding="utf-8") as file:
                saved_id = (await file.read()).strip()
        else:
            saved_id = await store.get_state("instagram_thread_id", "") or ""
        if saved_id:
            try:
                thread_id = int(saved_id)
                thread = await self._call(self.cl.direct_thread, thread_id, amount=1)
            except (ValueError, DirectThreadNotFound):
                logging.warning("The saved Instagram group is no longer available; choose again.")
            else:
                if thread.is_group:
                    self._thread_id = thread_id
                    self._register_group(thread_id)
                    await self._select_second_group()
                    return
                logging.warning("The saved Instagram conversation is not a group; choose again.")
            await store.set_state("instagram_thread_id", "")
            await aiofiles.os.makedirs(str(group_file.parent), exist_ok=True)
            async with aiofiles.open(group_file, "w", encoding="utf-8") as file:
                await file.write("")

        threads = await self._call(
            self.cl.direct_threads,
            amount=100,
            thread_message_limit=1,
        )
        groups = [thread for thread in threads if thread.is_group]
        if not groups:
            raise RuntimeError(
                "No Instagram group chats are visible. Add the bot account to a group, then restart."
            )

        for thread in groups:
            title = (thread.thread_title or "").strip() or "Unnamed group"
            thread_id = self._parse_thread_id(thread.id)
            logging.info("Available Instagram group: title=%r id=%s", title, thread_id)

        selected = groups[0]
        self._thread_id = self._parse_thread_id(selected.id)
        self._register_group(self._thread_id)
        await self._save_selected_group(store, self._thread_id)
        await self._select_second_group()
        title = (selected.thread_title or "").strip() or "Unnamed group"
        logging.info(
            "Automatically selected first visible Instagram group: title=%r id=%s. "
            "Set INSTAGRAM_GROUP_ID to choose the primary group and "
            "INSTAGRAM_GROUP_ID_2 to add a second group.",
            title,
            self._thread_id,
        )

    def _register_group(self, thread_id: int) -> None:
        if thread_id not in self._group_thread_ids:
            self._group_thread_ids.append(thread_id)
        self._thread_is_group[thread_id] = True

    async def _select_second_group(self) -> None:
        configured_id = self.config.instagram_group_id_2
        if not configured_id:
            return
        try:
            thread_id = self._parse_thread_id(configured_id)
        except RuntimeError as error:
            raise RuntimeError("INSTAGRAM_GROUP_ID_2 must be a positive numeric thread ID.") from error
        if thread_id == self.thread_id:
            raise RuntimeError("INSTAGRAM_GROUP_ID_2 must be different from the primary group.")
        try:
            thread = await self._call(self.cl.direct_thread, thread_id, amount=1)
        except DirectThreadNotFound as error:
            raise RuntimeError(
                f"Configured second Instagram group id={thread_id} is unavailable."
            ) from error
        if not thread.is_group:
            raise RuntimeError(
                f"Configured second Instagram thread id={thread_id} is not a group."
            )
        self._register_group(thread_id)
        logging.info("Using configured second Instagram group id=%s.", thread_id)

    async def select_dm_thread(self) -> None:
        self._require_login()
        target_username = self.config.instagram_dm_username.strip().lstrip("@").casefold()
        if not target_username:
            self._dm_thread_id = None
            return

        dm_file = self.config.database_path.parent / "instagram_dm_thread_id.txt"
        if await aiofiles.ospath.exists(str(dm_file)):
            async with aiofiles.open(dm_file, "r", encoding="utf-8") as file:
                saved_id = (await file.read()).strip()
            try:
                thread_id = self._parse_thread_id(saved_id) if saved_id else None
            except RuntimeError:
                thread_id = None
                logging.warning(
                    "The saved Instagram DM thread ID is invalid; resolving it again."
                )
            if thread_id is not None:
                try:
                    thread = await self._call(
                        self.cl.direct_thread,
                        thread_id,
                        amount=1,
                    )
                except DirectThreadNotFound:
                    logging.warning(
                        "The saved Instagram DM conversation is unavailable; resolving it again."
                    )
                else:
                    username = self._dm_username_for_thread(thread, target_username)
                    if not thread.is_group and username:
                        self._set_dm_thread(thread_id, username)
                        return
                    logging.warning(
                        "The saved Instagram DM conversation no longer matches "
                        "the configured username."
                    )

        threads = await self._call(
            self.cl.direct_threads,
            amount=100,
            thread_message_limit=1,
        )
        for thread in threads:
            if thread.is_group:
                continue
            username = self._dm_username_for_thread(thread, target_username)
            if username:
                thread_id = self._parse_thread_id(thread.id)
                self._set_dm_thread(thread_id, username)
                await aiofiles.os.makedirs(str(dm_file.parent), exist_ok=True)
                async with aiofiles.open(dm_file, "w", encoding="utf-8") as file:
                    await file.write(str(thread_id))
                return

        raise RuntimeError(
            f"No visible Instagram DM conversation found for @{self.config.instagram_dm_username}."
        )

    def _set_dm_thread(self, thread_id: int, username: str) -> None:
        self._dm_thread_id = thread_id
        self._dm_username = username
        self._thread_is_group[thread_id] = False
        logging.info("Monitoring the configured DM conversation for @%s.", username)

    @staticmethod
    def _dm_username_for_thread(thread: Any, target_username: str) -> str:
        return next(
            (
                user.username
                for user in thread.users
                if isinstance(user.username, str)
                and user.username.casefold() == target_username
            ),
            "",
        )

    async def _save_selected_group(self, store: HangoutStore, thread_id: int) -> None:
        await store.set_state("instagram_thread_id", str(thread_id))
        path = self.config.database_path.parent / "instagram_group_id.txt"
        await aiofiles.os.makedirs(str(path.parent), exist_ok=True)
        async with aiofiles.open(path, "w", encoding="utf-8") as file:
            await file.write(str(thread_id))

    @staticmethod
    def realtime_message_reference(payload: Any) -> tuple[int, str] | None:
        message = InstagramClient._realtime_event_message(payload)
        if not isinstance(message, dict):
            return None

        thread_id = message.get("thread_id")
        message_id = (
            message.get("item_id")
            or message.get("message_id")
            or message.get("id")
        )
        path = message.get("path")
        if isinstance(path, str):
            parts = path.strip("/").split("/")
            try:
                thread_index = parts.index("threads")
                item_index = parts.index("items", thread_index + 1)
            except ValueError:
                pass
            else:
                if thread_index + 1 < item_index and item_index + 1 < len(parts):
                    thread_id = parts[thread_index + 1]
                    message_id = parts[item_index + 1]

        if (
            isinstance(thread_id, bool)
            or not str(thread_id or "").isdigit()
            or isinstance(message_id, bool)
            or not str(message_id or "").isdigit()
        ):
            logging.debug("Ignoring Instagram realtime event without message identifiers.")
            return None

        resolved_thread_id = int(thread_id)
        if resolved_thread_id <= 0 or int(message_id) <= 0:
            return None
        return resolved_thread_id, str(message_id)

    async def fetch_realtime_message(self, payload: Any) -> GroupMessage | None:
        reference = self.realtime_message_reference(payload)
        if reference is None:
            logging.debug("Ignoring Instagram realtime event without message identifiers.")
            return None
        resolved_thread_id, message_id = reference
        if resolved_thread_id in self.group_thread_ids:
            is_group = True
            username = ""
        elif resolved_thread_id == self._dm_thread_id:
            is_group = False
            username = self._dm_username
        else:
            return None

        event_message = self._realtime_event_message(payload)
        if isinstance(event_message, dict):
            message = self._message_from_realtime_payload(
                event_message,
                resolved_thread_id,
                message_id,
                is_group,
                username,
            )
            if message is not None:
                return message

        started = time.perf_counter()
        try:
            try:
                direct_message = await self._call(
                    self.cl.direct_message,
                    resolved_thread_id,
                    int(message_id),
                    amount=1,
                )
            except DirectMessageNotFound:
                logging.debug(
                    "The notified Instagram message %s is no longer the latest item.",
                    message_id,
                )
                return None
            if str(direct_message.id) != message_id:
                logging.debug("Instagram returned a different item than the realtime event.")
                return None
            return self._as_group_message(
                direct_message,
                resolved_thread_id,
                is_group=is_group,
                username=username,
            )
        finally:
            elapsed = time.perf_counter() - started
            if elapsed >= 5:
                logging.warning(
                    "Instagram realtime message API fetch took %.2f seconds.",
                    elapsed,
                )
            else:
                logging.debug(
                    "Instagram realtime message API fetch took %.2f seconds.",
                    elapsed,
                )

    def _message_from_realtime_payload(
        self,
        data: dict[str, Any],
        thread_id: int,
        message_id: str,
        is_group: bool,
        username: str,
    ) -> GroupMessage | None:
        sender_id = data.get("user_id")
        timestamp = data.get("timestamp")
        text = data.get("text")
        is_sent_by_viewer = data.get("is_sent_by_viewer")
        if (
            isinstance(sender_id, bool)
            or not isinstance(sender_id, (str, int))
            or not str(sender_id)
            or isinstance(timestamp, bool)
            or not isinstance(timestamp, (str, int))
            or not str(timestamp).isdecimal()
            or (text is not None and not isinstance(text, str))
            or (
                is_sent_by_viewer is not None
                and not isinstance(is_sent_by_viewer, bool)
            )
        ):
            return None

        try:
            sent_at = datetime.fromtimestamp(
                int(timestamp) // 1_000_000,
                timezone.utc,
            ).isoformat()
        except (OverflowError, OSError, ValueError):
            return None

        reply = data.get("replied_to_message")
        reply_id = ""
        reply_text = ""
        reply_user_id = None
        if reply is not None:
            if not isinstance(reply, dict):
                return None
            raw_reply_id = reply.get("item_id") or reply.get("id")
            reply_user_id = reply.get("user_id")
            raw_reply_text = reply.get("text")
            if (
                isinstance(raw_reply_id, bool)
                or not isinstance(raw_reply_id, (str, int))
                or not str(raw_reply_id).isdigit()
                or isinstance(reply_user_id, bool)
                or not isinstance(reply_user_id, (str, int))
                or not str(reply_user_id)
                or (raw_reply_text is not None and not isinstance(raw_reply_text, str))
            ):
                return None
            reply_id = str(raw_reply_id)
            reply_text = raw_reply_text or ""

        sender_id = str(sender_id)
        bot_id = str(self.cl.user_id) if self.cl.user_id is not None else ""
        return GroupMessage(
            message_id=message_id,
            user_id=sender_id,
            text=text or "",
            sent_at=sent_at,
            is_bot=is_sent_by_viewer is True or sender_id == bot_id,
            replies_to_bot=bool(reply_user_id and bot_id and str(reply_user_id) == bot_id),
            thread_id=thread_id,
            is_group=is_group,
            username=username,
            reply_message_id=reply_id,
            reply_text=reply_text,
        )

    async def connect_realtime(self, on_message: Callable[[Any], None]) -> None:
        self._require_login()
        self.cl.realtime_on("message", on_message)
        self.cl.realtime_on("direct", on_message)
        try:
            realtime = await self.cl.realtime_connect()
            await realtime.direct_subscribe(amount=1)
        except _ATTENTION_ERRORS as error:
            try:
                await self.cl.realtime_disconnect()
            except Exception as cleanup_error:
                logging.warning(
                    "Instagram realtime cleanup failed (%s).",
                    type(cleanup_error).__name__,
                )
            logging.critical(
                "Instagram requires human attention; stopping all bot activity. "
                "Resolve the challenge in the official app, then restart."
            )
            raise InstagramChallengeError(
                "Instagram login challenge or restriction requires manual attention."
            ) from error

    async def realtime_read_once(self) -> Any:
        return await self.cl.realtime_read_once()

    async def realtime_ping(self) -> bool:
        return await self.cl.realtime_ping()

    async def disconnect_realtime(self) -> None:
        await self.cl.realtime_disconnect()

    async def fetch_members(self, thread_id: int | None = None) -> list[Member]:
        self._require_login()
        target_thread_id = self.thread_id if thread_id is None else thread_id
        thread = await self._call(
            self.cl.direct_thread,
            target_thread_id,
            amount=1,
        )
        if not thread.is_group:
            raise RuntimeError("The selected Instagram conversation is no longer a group.")
        return [
            Member(
                user_id=str(user.pk),
                username=user.username or str(user.pk),
                full_name=user.full_name or "",
            )
            for user in thread.users
        ]

    async def send_text(self, text: str, thread_id: int | None = None) -> GroupMessage:
        self._require_login()
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("Instagram messages cannot be empty.")
        target_thread_id = self.thread_id if thread_id is None else thread_id
        started = time.perf_counter()
        try:
            sent = await self._call(
                self.cl.direct_send,
                clean_text,
                thread_ids=[target_thread_id],
                retry_network=False,
            )
            return self._as_group_message(
                sent,
                target_thread_id,
                self._thread_is_group.get(target_thread_id, False),
            )
        finally:
            logging.info(
                "Instagram text send took %.2f seconds.",
                time.perf_counter() - started,
            )

    async def send_video(self, path: Path, thread_id: int | None = None) -> GroupMessage:
        self._require_login()
        target_thread_id = self.thread_id if thread_id is None else thread_id
        started = time.perf_counter()
        try:
            sent = await self._call(
                self.cl.direct_send_video,
                Path(path),
                thread_ids=[target_thread_id],
                retry_network=False,
            )
            return self._as_group_message(
                sent,
                target_thread_id,
                self._thread_is_group.get(target_thread_id, False),
            )
        finally:
            logging.info(
                "Instagram video send took %.2f seconds.",
                time.perf_counter() - started,
            )

    async def unsend_message(self, thread_id: int, message_id: str) -> bool:
        self._require_login()
        if not message_id.isdigit():
            raise ValueError("Instagram message IDs must be numeric.")
        return await self._call(
            self.cl.direct_message_unsend,
            thread_id,
            int(message_id),
            retry_network=False,
        )

    @property
    def user_id(self) -> str:
        if not self.logged_in or not self.cl.user_id:
            raise RuntimeError("Instagram client is not logged in.")
        return str(self.cl.user_id)

    @property
    def username(self) -> str:
        if not self.logged_in or not self.cl.username:
            raise RuntimeError("Instagram client is not logged in.")
        return str(self.cl.username)

    @property
    def thread_id(self) -> int:
        if self._thread_id is None:
            raise RuntimeError("Select the Instagram group before using the client.")
        return self._thread_id

    @property
    def dm_thread_id(self) -> int | None:
        return self._dm_thread_id

    @property
    def group_thread_ids(self) -> tuple[int, ...]:
        if self._group_thread_ids:
            return tuple(self._group_thread_ids)
        return (self._thread_id,) if self._thread_id is not None else ()

    def _require_login(self) -> None:
        if not self.logged_in:
            raise RuntimeError("Instagram client is not logged in.")

    def _as_group_message(
        self,
        message: Any,
        thread_id: int | None = None,
        is_group: bool = True,
        username: str = "",
    ) -> GroupMessage:
        user_id = message.user_id or self.cl.user_id
        if user_id is None:
            raise RuntimeError("Instagram message did not include a sender user ID.")
        resolved_thread_id = (
            thread_id if thread_id is not None else self._parse_thread_id(message.thread_id)
        )
        return GroupMessage(
            message_id=str(message.id),
            user_id=str(user_id),
            text=message.text or "",
            sent_at=self._timestamp(message.timestamp),
            is_bot=message.is_sent_by_viewer is True,
            replies_to_bot=(
                message.reply is not None
                and message.reply.user_id is not None
                and self.cl.user_id is not None
                and str(message.reply.user_id) == str(self.cl.user_id)
            ),
            thread_id=resolved_thread_id,
            is_group=is_group,
            username=username,
            reply_message_id=str(message.reply.id) if message.reply is not None else "",
            reply_text=(
                message.reply.text
                if message.reply is not None and message.reply.text is not None
                else ""
            ),
        )

    @staticmethod
    def _realtime_event_message(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        message = payload.get("message")
        if not isinstance(message, dict):
            message = payload if isinstance(payload.get("path"), str) else None
        if not isinstance(message, dict):
            return None
        value = message.get("value")
        if isinstance(value, dict):
            return {**message, **value}
        return message

    @staticmethod
    def _parse_thread_id(value: Any) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or not str(value).isdigit()
            or int(value) <= 0
        ):
            raise RuntimeError("Instagram returned an invalid inbox thread ID.")
        return int(value)

    @staticmethod
    def _timestamp(value: Any) -> str:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat()
        return str(value)
