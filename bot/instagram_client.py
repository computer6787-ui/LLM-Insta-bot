import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    DirectThreadNotFound,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

from bot.mobile_hangout.config import HangoutSettings
from bot.mobile_hangout.models import GroupMessage, InboxThread, Member
from bot.mobile_hangout.storage import HangoutStore


_ATTENTION_ERRORS = (
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)


class InstagramChallengeError(RuntimeError):
    """Raised when Instagram requires human verification or blocks the session."""


class InstagramClient:
    def __init__(self, config: HangoutSettings, client: Client | None = None):
        self.config = config
        self.cl = client or Client()
        self._call_lock = asyncio.Lock()
        self.logged_in = False
        self._thread_id: int | None = None
        self._thread_is_group: dict[int, bool] = {}

    async def _call(self, method: Any, *args: Any, **kwargs: Any) -> Any:
        async with self._call_lock:
            try:
                return await asyncio.to_thread(method, *args, **kwargs)
            except _ATTENTION_ERRORS as error:
                logging.critical(
                    "Instagram requires human attention; stopping all bot activity. "
                    "Resolve the challenge in the official app, then restart."
                )
                raise InstagramChallengeError(
                    "Instagram login challenge or restriction requires manual attention."
                ) from error

    async def login(self) -> None:
        self.config.session_file.parent.mkdir(parents=True, exist_ok=True)
        saved_session: dict[str, Any] = {}
        if self.config.session_file.exists():
            saved_session = await self._call(self.cl.load_settings, self.config.session_file)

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
        if not await self._call(self.cl.dump_settings, self.config.session_file):
            raise RuntimeError("Could not save the Instagram session file.")
        self.logged_in = True
        logging.info("Instagram session authenticated and saved.")

    async def select_group(self, store: HangoutStore) -> None:
        self._require_login()
        configured_id = self.config.instagram_group_id
        if configured_id:
            thread_id = self._parse_thread_id(configured_id)
            try:
                thread = await self._call(self.cl.direct_thread, thread_id, amount=1)
            except DirectThreadNotFound as error:
                raise RuntimeError(
                    "INSTAGRAM_GROUP_ID does not identify a group visible to this account."
                ) from error
            if not thread.is_group:
                raise RuntimeError("INSTAGRAM_GROUP_ID identifies a conversation, not a group.")
            self._thread_id = thread_id
            self._thread_is_group[thread_id] = True
            store.set_state("instagram_thread_id", str(thread_id))
            logging.info("Using configured Instagram group id=%s.", thread_id)
            return

        saved_id = store.get_state("instagram_thread_id", "") or ""
        if saved_id:
            try:
                thread_id = int(saved_id)
                thread = await self._call(self.cl.direct_thread, thread_id, amount=1)
            except (ValueError, DirectThreadNotFound):
                logging.warning("The saved Instagram group is no longer available; choose again.")
            else:
                if thread.is_group:
                    self._thread_id = thread_id
                    self._thread_is_group[thread_id] = True
                    return
                logging.warning("The saved Instagram conversation is not a group; choose again.")
            store.set_state("instagram_thread_id", "")

        threads = await self._call(
            self.cl.direct_threads,
            amount=100,
            thread_message_limit=1,
        )
        groups = [thread for thread in threads if thread.is_group]
        if not groups:
            raise RuntimeError(
                "No Instagram group chats are visible. Add the bot account to the group, then restart."
            )

        print("Select the private Instagram group for this bot:")
        for index, thread in enumerate(groups, start=1):
            title = (thread.thread_title or "").strip() or "Unnamed group"
            thread_id = self._parse_thread_id(thread.id)
            usernames = [
                user.username or str(user.pk)
                for user in thread.users
            ]
            line = (
                f"{index}. {title} (id={thread_id}, {len(usernames)} members: "
                f"{', '.join(usernames)})"
            )
            print(line)
            logging.info("Available Instagram group: %s", line)

        while True:
            try:
                choice = await asyncio.to_thread(input, "Group number (or q to quit): ")
            except EOFError as error:
                raise RuntimeError(
                    "Group selection needs an interactive terminal on first startup."
                ) from error
            choice = choice.strip()
            if choice.casefold() in {"q", "quit"}:
                raise RuntimeError("No Instagram group was selected.")
            if not choice.isdigit() or not 1 <= int(choice) <= len(groups):
                print(f"Enter a number from 1 to {len(groups)}, or q to quit.")
                continue

            selected = groups[int(choice) - 1]
            self._thread_id = self._parse_thread_id(selected.id)
            self._thread_is_group[self._thread_id] = True
            store.set_state("instagram_thread_id", str(self._thread_id))
            logging.info("Instagram group selection saved locally.")
            return

    async def fetch_messages(self) -> list[GroupMessage]:
        self._require_login()
        messages = await self._call(
            self.cl.direct_messages,
            self.thread_id,
            amount=30,
        )
        return [
            self._as_group_message(message, self.thread_id, is_group=True)
            for message in messages
        ]

    async def fetch_inbox(self) -> list[InboxThread]:
        self._require_login()
        threads = await self._call(
            self.cl.direct_threads,
            amount=100,
            thread_message_limit=20,
        )
        if all(self._parse_thread_id(thread.id) != self.thread_id for thread in threads):
            threads.append(
                await self._call(
                    self.cl.direct_thread,
                    self.thread_id,
                    amount=20,
                )
            )
        inbox = []
        for thread in threads:
            thread_id = self._parse_thread_id(thread.id)
            self._thread_is_group[thread_id] = thread.is_group
            members = [
                Member(
                    user_id=str(user.pk),
                    username=user.username or str(user.pk),
                    full_name=user.full_name or "",
                )
                for user in thread.users
            ]
            messages = [
                self._as_group_message(message, thread_id, thread.is_group)
                for message in thread.messages
            ]
            inbox.append(InboxThread(thread_id, thread.is_group, members, messages))
        return inbox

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
        sent = await self._call(
            self.cl.direct_send,
            clean_text,
            thread_ids=[target_thread_id],
        )
        return self._as_group_message(
            sent,
            target_thread_id,
            self._thread_is_group.get(target_thread_id, False),
        )

    async def send_video(self, path: Path, thread_id: int | None = None) -> GroupMessage:
        self._require_login()
        target_thread_id = self.thread_id if thread_id is None else thread_id
        sent = await self._call(
            self.cl.direct_send_video,
            Path(path),
            thread_ids=[target_thread_id],
        )
        return self._as_group_message(
            sent,
            target_thread_id,
            self._thread_is_group.get(target_thread_id, False),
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

    def _require_login(self) -> None:
        if not self.logged_in:
            raise RuntimeError("Instagram client is not logged in.")

    def _as_group_message(
        self,
        message: Any,
        thread_id: int | None = None,
        is_group: bool = True,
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
                and message.reply.is_sent_by_viewer is True
            ),
            thread_id=resolved_thread_id,
            is_group=is_group,
        )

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
