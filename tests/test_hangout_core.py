import asyncio
import logging
import os
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from instagrapi import Client
from instagrapi.exceptions import ChallengeRequired, DirectThreadNotFound

from bot.instagram_client import InstagramChallengeError, InstagramClient
from bot.mobile_hangout.app import HangoutApp, inbox_poll_delay
from bot.mobile_hangout.ai_brain import AISettings
from bot.mobile_hangout.commands import COMMANDS, CommandHandler
from bot.mobile_hangout.config import HangoutSettings
from bot.mobile_hangout.database import Database, DatabaseConnection
from bot.mobile_hangout.media import GifResult, KlipyService, MediaError, YouTubeService
from bot.mobile_hangout.models import GroupMessage, InboxThread, Member
from bot.mobile_hangout.scheduler import FIXED_POSTS, HangoutScheduler
from bot.mobile_hangout.storage import HangoutStore


DHAKA_TZ = ZoneInfo("Asia/Dhaka")
HEROES_FILE = Path(__file__).resolve().parents[1] / "heroes.json"


class FakeInstagramClient(Client):
    def __init__(self, fail_login=False):
        super().__init__()
        self.fail_login = fail_login
        self.login_session_ids = []
        self.available_threads = []
        self.known_threads = {}
        self.sent_threads = []

    def load_settings(self, path):
        if not Path(path).exists():
            return {}
        return {"authorization_data": {"sessionid": "saved-session"}}

    def login_by_sessionid(self, session_id):
        self.login_session_ids.append(session_id)
        if self.fail_login:
            raise ChallengeRequired("verification required")
        self.authorization_data = {"ds_user_id": "123"}
        self.username = "squad_bot"
        return True

    def dump_settings(self, path):
        Path(path).write_text("saved", encoding="utf-8")
        return True

    def direct_threads(self, amount=20, thread_message_limit=None):
        del thread_message_limit
        return self.available_threads[:amount]

    def direct_thread(self, thread_id, amount=20):
        del amount
        try:
            return self.known_threads[str(thread_id)]
        except KeyError as error:
            raise DirectThreadNotFound("thread not found") from error

    def direct_send(self, text, thread_ids=None, **kwargs):
        del kwargs
        self.sent_threads.append(thread_ids)
        return SimpleNamespace(
            id="sent-message",
            user_id="123",
            text=text,
            timestamp=datetime.now(timezone.utc),
            is_sent_by_viewer=True,
            reply=None,
        )


class FakeStore:
    def __init__(self):
        self.state = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value


class RecordingPostgresConnection:
    def __init__(self):
        self.query = ""
        self.parameters = ()

    def execute(self, query, parameters=()):
        self.query = query
        self.parameters = parameters
        return self


class HangoutCoreTests(unittest.TestCase):
    @staticmethod
    def make_settings(session_file, session_id="", instagram_group_id=""):
        return HangoutSettings(
            session_id=session_id,
            session_file=session_file,
            database_path=session_file.parent / "hangout.sqlite3",
            heroes_file=HEROES_FILE,
            poll_seconds=30,
            member_refresh_seconds=10800,
            automatic_posts_enabled=True,
            klipy_api_key="",
            youtube_max_duration_seconds=300,
            youtube_max_file_bytes=20 * 1024 * 1024,
            instagram_group_id=instagram_group_id,
        )

    @classmethod
    def make_app(cls, temp_dir):
        session_file = Path(temp_dir) / "instagram_session.json"
        ai_settings = AISettings(
            "https://llm.example/v1",
            "test-key",
            "test-model",
            Path(__file__).resolve().parents[1] / "prompts" / "ml_personality.txt",
            HEROES_FILE,
        )
        return HangoutApp(cls.make_settings(session_file), ai_settings)

    def test_settings_allow_session_and_database_paths_on_persistent_storage(self):
        with TemporaryDirectory() as temp_dir:
            session_file = Path(temp_dir) / "persisted-session.json"
            database_path = Path(temp_dir) / "persisted-hangout.sqlite3"
            with patch.dict(
                os.environ,
                {
                    "INSTAGRAM_SESSION_FILE": str(session_file),
                    "BOT_DATABASE_PATH": str(database_path),
                    "SUPABASE_DB_URL": "postgresql://test.invalid/db",
                },
            ):
                settings = HangoutSettings.from_env()

            self.assertEqual(settings.session_file, session_file)
            self.assertEqual(settings.database_path, database_path)
            self.assertEqual(settings.database_url, "postgresql://test.invalid/db")

    def test_settings_require_supabase_when_deployment_flag_is_enabled(self):
        with patch.dict(
            os.environ,
            {"SUPABASE_DB_URL": "", "SUPABASE_DB_REQUIRED": "true"},
        ):
            with self.assertRaisesRegex(ValueError, "SUPABASE_DB_URL is required"):
                HangoutSettings.from_env()

    def test_postgres_adapter_translates_sqlite_placeholders_and_identity_columns(self):
        raw_connection = RecordingPostgresConnection()
        connection = DatabaseConnection(raw_connection, postgres=True)

        connection.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
        )
        self.assertIn("INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", raw_connection.query)

        connection.execute("SELECT id FROM events WHERE id = ?", (7,))
        self.assertEqual(raw_connection.query, "SELECT id FROM events WHERE id = %s")
        self.assertEqual(raw_connection.parameters, (7,))

    def test_postgres_schema_name_rejects_sql_fragments(self):
        with self.assertRaisesRegex(ValueError, "schema name is invalid"):
            Database(
                Path("unused.sqlite3"),
                "postgresql://test.invalid/db",
                schema='public"; DROP SCHEMA public;--',
            )

    def test_inbox_poll_delay_speeds_up_after_human_activity(self):
        with patch("bot.mobile_hangout.app.random.uniform", return_value=8.5) as uniform:
            self.assertEqual(inbox_poll_delay(100.0, 279.0, 30), 8.5)
        uniform.assert_called_once_with(7, 10)

        with patch("bot.mobile_hangout.app.random.uniform", return_value=30.0) as uniform:
            self.assertEqual(inbox_poll_delay(100.0, 280.0, 30), 30.0)
            self.assertEqual(inbox_poll_delay(None, 100.0, 30), 30.0)
        self.assertEqual(
            [call.args for call in uniform.call_args_list],
            [(25, 35), (25, 35)],
        )

    def test_member_roster_excludes_bot_tracks_changes_and_rotates_tags(self):
        with TemporaryDirectory() as temp_dir:
            store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
            changes = store.update_members(
                [
                    Member("3", "mina", "Mina"),
                    Member("1", "rafi", "Rafi"),
                    Member("99", "bot", "Bot"),
                ],
                "99",
            )
            self.assertEqual(changes["joined"], ["1", "3"])
            tagged_ids = []
            for _ in range(3):
                member = store.next_tag_member()
                self.assertIsNotNone(member)
                if member:
                    tagged_ids.append(member.user_id)
            self.assertEqual(tagged_ids, ["1", "3", "1"])

            changes = store.update_members(
                [Member("3", "mina_new", "Mina"), Member("4", "tani", "Tani")],
                "99",
            )
            self.assertEqual(changes["joined"], ["4"])
            self.assertEqual(changes["left"], ["1"])
            self.assertEqual(changes["renamed"], ["3"])
            self.assertEqual([member.user_id for member in store.active_members()], ["3", "4"])

    def test_match_stats_include_streaks_and_weekly_titles(self):
        with TemporaryDirectory() as temp_dir:
            store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
            store.record_match("1", "Rafi", "win", "2", "Mina")
            store.record_match("1", "Rafi", "win")
            store.record_match("1", "Rafi", "lose")
            stats = {player["user_id"]: player for player in store.match_stats()}

            self.assertEqual(stats["1"]["wins"], 2)
            self.assertEqual(stats["1"]["losses"], 1)
            self.assertEqual(stats["1"]["streak"], "L1")
            self.assertEqual(stats["1"]["weekly_wins"], 2)
            self.assertEqual(stats["2"]["weekly_mvps"], 1)

    def test_instagram_login_reuses_saved_session_and_saves_it_again(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                session_file.write_text("existing", encoding="utf-8")
                client = FakeInstagramClient()
                adapter = InstagramClient(self.make_settings(session_file), client)
                await adapter.login()
                self.assertEqual(client.login_session_ids, ["saved-session"])
                self.assertTrue(adapter.logged_in)
                self.assertEqual(adapter.username, "squad_bot")
                self.assertEqual(session_file.read_text(encoding="utf-8"), "saved")

        asyncio.run(run())

    def test_instagram_login_challenge_stops_with_attention_error(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                client = FakeInstagramClient(fail_login=True)
                adapter = InstagramClient(
                    self.make_settings(session_file, "provided-session"),
                    client,
                )
                with self.assertRaises(InstagramChallengeError):
                    await adapter.login()
                self.assertFalse(adapter.logged_in)

        with self.assertLogs(level=logging.CRITICAL):
            asyncio.run(run())

    def test_group_picker_saves_selection_and_reuses_it_on_restart(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                direct_message = SimpleNamespace(is_group=False)
                group = SimpleNamespace(
                    id="987654",
                    is_group=True,
                    thread_title="ML Squad",
                    users=[
                        SimpleNamespace(username="squad_bot", pk=123),
                        SimpleNamespace(username="rafi", pk=1),
                    ],
                )
                client = FakeInstagramClient()
                client.available_threads = [direct_message, group]
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True

                await adapter.select_group(store)

                self.assertEqual(adapter.thread_id, 987654)
                self.assertEqual(store.get_state("instagram_thread_id"), "987654")

                resumed_client = FakeInstagramClient()
                resumed_client.known_threads["987654"] = group
                resumed = InstagramClient(self.make_settings(session_file), resumed_client)
                resumed.logged_in = True
                with patch("builtins.input", side_effect=AssertionError("picker should not run")):
                    await resumed.select_group(store)
                self.assertEqual(resumed.thread_id, 987654)

        asyncio.run(run())

    def test_inbox_fetch_maps_dm_and_group_threads(self):
        async def run():
            timestamp = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)
            dm_message = SimpleNamespace(
                id="dm-message",
                user_id="1",
                text="hello",
                timestamp=timestamp,
                is_sent_by_viewer=False,
                reply=None,
                thread_id=101,
            )
            group_message = SimpleNamespace(
                id="group-message",
                user_id="2",
                text="@squad_bot hi",
                timestamp=timestamp,
                is_sent_by_viewer=False,
                reply=None,
                thread_id=202,
            )
            dm = SimpleNamespace(
                id="101",
                is_group=False,
                users=[SimpleNamespace(pk=123, username="squad_bot", full_name="Bot"),
                       SimpleNamespace(pk=1, username="rafi", full_name="Rafi")],
                messages=[dm_message],
            )
            group = SimpleNamespace(
                id="202",
                is_group=True,
                users=[SimpleNamespace(pk=123, username="squad_bot", full_name="Bot")],
                messages=[group_message],
            )
            client = FakeInstagramClient()
            client.available_threads = [dm, group]
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 202

            inbox = await adapter.fetch_inbox()

            self.assertEqual(
                [(thread.thread_id, thread.is_group) for thread in inbox],
                [(101, False), (202, True)],
            )
            self.assertEqual(inbox[0].messages[0].text, "hello")
            self.assertEqual(inbox[0].messages[0].thread_id, 101)
            self.assertEqual(inbox[0].members[1].username, "rafi")
            self.assertTrue(inbox[1].messages[0].is_group)

        asyncio.run(run())

    def test_instagram_sends_to_the_requested_inbox_thread(self):
        async def run():
            client = FakeInstagramClient()
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 101
            adapter._thread_is_group = {101: True, 202: False}

            sent = await adapter.send_text("hello DM", thread_id=202)

            self.assertEqual(client.sent_threads, [[202]])
            self.assertEqual(sent.thread_id, 202)
            self.assertFalse(sent.is_group)

        asyncio.run(run())

    def test_instagram_client_serializes_threaded_client_calls(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                adapter = InstagramClient(
                    self.make_settings(Path(temp_dir) / "session.json"),
                    FakeInstagramClient(),
                )
                active_calls = 0
                max_active_calls = 0
                state_lock = threading.Lock()

                def client_call():
                    nonlocal active_calls, max_active_calls
                    with state_lock:
                        active_calls += 1
                        max_active_calls = max(max_active_calls, active_calls)
                    time.sleep(0.02)
                    with state_lock:
                        active_calls -= 1

                await asyncio.gather(
                    adapter._call(client_call),
                    adapter._call(client_call),
                )
                self.assertEqual(max_active_calls, 1)

        asyncio.run(run())

    def test_other_inbox_threads_use_isolated_persistent_stores(self):
        with TemporaryDirectory() as temp_dir:
            app = self.make_app(temp_dir)
            app.instagram._thread_id = 101

            dm_store = app.store_for_thread(202)
            group_store = app.store_for_thread(303)
            dm_store.remember("DM joke")
            group_store.remember("Group joke")

            self.assertIs(app.store_for_thread(101), app.store)
            self.assertEqual(dm_store.memories(), ["DM joke"])
            self.assertEqual(group_store.memories(), ["Group joke"])

    def test_direct_messages_reply_and_send_to_their_own_thread(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "dm.sqlite3")
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "main.sqlite3"),
                    store_for_thread=lambda _: store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=SimpleNamespace(reply=AsyncMock(return_value="Hey there!")),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app, thread_id=202)
                message = GroupMessage(
                    "dm-1",
                    "member-1",
                    "hi",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                    thread_id=202,
                    is_group=False,
                )

                await handler.handle(message, "Rafi")

                self.assertEqual(app.brain.reply.await_count, 1)
                self.assertEqual(app.send_text.await_count, 2)
                self.assertEqual(
                    [call.kwargs["thread_id"] for call in app.send_text.await_args_list],
                    [202, 202],
                )
                self.assertEqual(store.get_state("bot_disclosure_sent"), "true")

        asyncio.run(run())

    def test_first_seen_inbox_thread_does_not_reply_to_old_messages(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.instagram._thread_id = 101
                app.instagram.logged_in = True
                app.instagram.cl.authorization_data = {"ds_user_id": "999"}
                app.instagram.cl.username = "squad_bot"
                old_message = GroupMessage(
                    "old", "member-1", "old hello", "2026-12-14T04:59:00+00:00", False, False,
                    thread_id=202, is_group=False,
                )
                new_message = GroupMessage(
                    "new", "member-1", "new hello", "2026-12-14T05:01:00+00:00", False, False,
                    thread_id=202, is_group=False,
                )
                thread = InboxThread(
                    202,
                    False,
                    [Member("member-1", "rafi", "Rafi"), Member("999", "squad_bot", "Bot")],
                    [old_message, new_message],
                )
                handler = SimpleNamespace(handle=AsyncMock())
                app._thread_stores[101] = app.store
                app._inbox_started_at = "2026-12-14T05:00:00+00:00"

                with patch.object(
                    app.instagram,
                    "fetch_inbox",
                    new_callable=AsyncMock,
                    return_value=[thread],
                ):
                    with patch.object(app, "_command_handler_for_thread", return_value=handler):
                        with patch.object(app.scheduler, "note_human_message", new=Mock()):
                            with patch(
                                "bot.mobile_hangout.app.asyncio.sleep",
                                side_effect=asyncio.CancelledError,
                            ):
                                with self.assertRaises(asyncio.CancelledError):
                                    await app._poll_inbox()

                handler.handle.assert_awaited_once_with(new_message, "rafi")
                thread_store = app.store_for_thread(202)
                self.assertEqual(len(thread_store.recent_chat()), 2)

        asyncio.run(run())

    def test_settings_no_longer_require_a_group_thread_id(self):
        with patch("bot.mobile_hangout.config.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            settings = HangoutSettings.from_env()
        self.assertFalse(hasattr(settings, "thread_id"))
        self.assertFalse(hasattr(settings, "ambient_reply_chance"))
        self.assertEqual(settings.youtube_max_duration_seconds, 300)

    def test_only_mentions_and_replies_get_conversational_responses(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "hangout.sqlite3"),
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=SimpleNamespace(reply=AsyncMock(return_value="Hey!")),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)

                with patch.object(handler.games, "check_guess", return_value="Correct!") as check_guess:
                    await handler.handle(
                        GroupMessage("1", "member-1", "😒💢", "2026-01-01T00:00:00+00:00", False, False),
                        "Rafi",
                    )
                check_guess.assert_not_called()
                app.brain.reply.assert_not_awaited()
                app.send_text.assert_not_awaited()

                await handler.handle(
                    GroupMessage("2", "member-1", "@squad_bot hi", "2026-01-01T00:01:00+00:00", False, False),
                    "Rafi",
                )
                await handler.handle(
                    GroupMessage("3", "member-1", "Are you there?", "2026-01-01T00:02:00+00:00", False, True),
                    "Rafi",
                )
                self.assertEqual(app.brain.reply.await_count, 2)
                self.assertEqual(app.send_text.await_count, 2)

        asyncio.run(run())

    def test_group_picker_replaces_a_stale_saved_group(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                store.set_state("instagram_thread_id", "123")
                group = SimpleNamespace(
                    id="987654",
                    is_group=True,
                    thread_title="ML Squad",
                    users=[],
                )
                client = FakeInstagramClient()
                client.available_threads = [group]
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True

                with patch("builtins.input", return_value="1"):
                    await adapter.select_group(store)

                self.assertEqual(adapter.thread_id, 987654)
                self.assertEqual(store.get_state("instagram_thread_id"), "987654")

        asyncio.run(run())

    def test_group_picker_reports_no_groups_and_automatically_selects_first_group(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                client = FakeInstagramClient()
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True
                with self.assertRaisesRegex(RuntimeError, "No Instagram group chats"):
                    await adapter.select_group(store)

                client.available_threads = [
                    SimpleNamespace(
                        id="987654",
                        is_group=True,
                        thread_title="ML Squad",
                        users=[],
                    )
                ]
                await adapter.select_group(store)
                self.assertEqual(adapter.thread_id, 987654)

        asyncio.run(run())

    def test_group_picker_uses_configured_group_without_terminal_input(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                group = SimpleNamespace(id="987654", is_group=True)
                client = FakeInstagramClient()
                client.known_threads["987654"] = group
                adapter = InstagramClient(
                    self.make_settings(session_file, instagram_group_id="987654"),
                    client,
                )
                adapter.logged_in = True

                with patch("builtins.input", side_effect=AssertionError("must not prompt")):
                    await adapter.select_group(store)

                self.assertEqual(adapter.thread_id, 987654)
                self.assertEqual(store.get_state("instagram_thread_id"), "987654")

        asyncio.run(run())

    def test_group_picker_falls_back_when_configured_group_is_invalid(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                group = SimpleNamespace(
                    id="987654",
                    is_group=True,
                    thread_title="ML Squad",
                    users=[],
                )
                client = FakeInstagramClient()
                client.available_threads = [group]
                adapter = InstagramClient(
                    self.make_settings(session_file, instagram_group_id="1"),
                    client,
                )
                adapter.logged_in = True

                with self.assertLogs(level=logging.WARNING) as captured:
                    await adapter.select_group(store)

                self.assertIn("choosing a visible group instead", captured.output[0])
                self.assertEqual(adapter.thread_id, 987654)
                self.assertEqual(store.get_state("instagram_thread_id"), "987654")

        asyncio.run(run())

    def test_group_picker_does_not_swallow_instagram_challenge(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                store.set_state("instagram_thread_id", "123")
                client = FakeInstagramClient()
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True
                with patch.object(
                    client,
                    "direct_thread",
                    side_effect=ChallengeRequired("verification required"),
                ):
                    with self.assertRaises(InstagramChallengeError):
                        await adapter.select_group(store)

        with self.assertLogs(level=logging.CRITICAL):
            asyncio.run(run())

    def test_due_automatic_post_is_rescheduled_until_dhaka_active_hours(self):
        async def run():
            app = SimpleNamespace(store=FakeStore())
            scheduler = HangoutScheduler(app)
            overnight = datetime(2026, 12, 14, 4, 30, tzinfo=DHAKA_TZ)
            with patch("bot.mobile_hangout.scheduler.random.randint", return_value=17):
                await scheduler._send_auto_post_if_due(overnight)
            next_time = datetime.fromisoformat(app.store.state["auto_next_at"])
            next_local = next_time.astimezone(DHAKA_TZ)
            self.assertEqual((next_local.hour, next_local.minute), (6, 17))

        asyncio.run(run())

    def test_auto_post_backoff_after_two_ignored_posts_resets_on_reply(self):
        async def run():
            store = FakeStore()
            app = SimpleNamespace(store=store)
            scheduler = HangoutScheduler(app)
            now = datetime(2026, 12, 14, 10, 15, tzinfo=DHAKA_TZ)
            now_utc = now.astimezone(timezone.utc)
            store.set_state("auto_next_at", (now_utc - timedelta(minutes=1)).isoformat())
            store.set_state("auto_waiting_since", (now_utc - timedelta(hours=1)).isoformat())

            with patch.object(scheduler, "_make_auto_post", new_callable=AsyncMock) as make_post:
                with patch("bot.mobile_hangout.scheduler.random.randint", return_value=20):
                    await scheduler._send_auto_post_if_due(now)
                    self.assertEqual(store.get_state("auto_ignored_posts"), "1")

                    store.set_state("auto_next_at", (now_utc - timedelta(minutes=1)).isoformat())
                    store.set_state("auto_waiting_since", now_utc.isoformat())
                    await scheduler._send_auto_post_if_due(now)
                    self.assertEqual(store.get_state("auto_ignored_posts"), "2")
                    stored_next = store.get_state("auto_next_at")
                    if stored_next is None:
                        raise AssertionError("The scheduler did not persist its next automatic post.")
                    next_local = datetime.fromisoformat(stored_next).astimezone(DHAKA_TZ)
                    self.assertEqual((next_local.hour, next_local.minute), (13, 20))
                    self.assertEqual(make_post.await_count, 2)

            scheduler.note_human_message((now_utc + timedelta(minutes=1)).isoformat())
            self.assertEqual(store.get_state("auto_ignored_posts"), "0")
            self.assertEqual(store.get_state("auto_waiting_since"), "")

        asyncio.run(run())

    def test_fixed_posts_are_hardcoded_once_per_slot_in_dhaka_time(self):
        async def run():
            store = FakeStore()
            app = SimpleNamespace(
                settings=SimpleNamespace(automatic_posts_enabled=True),
                store=store,
                send_text=AsyncMock(),
            )
            scheduler = HangoutScheduler(app)

            with patch(
                "bot.mobile_hangout.scheduler.random.choice",
                side_effect=lambda messages: messages[0],
            ):
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 6, 1, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 10, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 13, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 16, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 18, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 21, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 22, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 15, 1, 0, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 15, 2, 0, tzinfo=DHAKA_TZ)
                )

            self.assertEqual(app.send_text.await_count, 8)
            self.assertEqual(
                [call.args[0] for call in app.send_text.await_args_list],
                [
                    FIXED_POSTS[6][0],
                    FIXED_POSTS[10][0],
                    FIXED_POSTS[13][0],
                    FIXED_POSTS[16][0],
                    FIXED_POSTS[18][0],
                    FIXED_POSTS[21][0],
                    FIXED_POSTS[22][0],
                    FIXED_POSTS[1][0],
                ],
            )

        asyncio.run(run())

    def test_automatic_posts_use_ai_for_greetings_and_topics(self):
        async def run():
            member = Member("1", "rafi", "Rafi")
            brain = SimpleNamespace(
                reply=AsyncMock(return_value="Good morning! Want to queue up?")
            )
            klipy = SimpleNamespace(
                find_new_gif=AsyncMock(
                    return_value=SimpleNamespace(
                        video_url="https://static.klipy.com/meme.mp4",
                        gif_id="gif-1",
                    )
                )
            )
            store = SimpleNamespace(
                next_tag_member=Mock(return_value=member),
                record_gif=Mock(),
                recent_chat=Mock(return_value=[]),
            )
            send_text = AsyncMock()
            scheduler = HangoutScheduler(
                SimpleNamespace(
                    store=store,
                    brain=brain,
                    klipy=klipy,
                    send_text=send_text,
                    send_gif=AsyncMock(),
                )
            )

            with patch("bot.mobile_hangout.scheduler.random.random", return_value=0.1):
                await scheduler._make_auto_post(
                    datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
                )

            self.assertIn("Good morning", send_text.await_args.args[0])
            self.assertIn("@rafi", send_text.await_args.args[0])
            scheduler.app.send_gif.assert_awaited_once()
            self.assertEqual(brain.reply.await_count, 1)
            klipy.find_new_gif.assert_awaited_once()

            store.next_tag_member.return_value = None
            send_text.reset_mock()
            brain.reply.return_value = "What's your favorite role?"
            await scheduler._make_auto_post(
                datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
            )
            self.assertEqual(send_text.await_args.args[0], "What's your favorite role?")
            self.assertEqual(brain.reply.await_count, 2)
            self.assertEqual(scheduler.app.send_gif.await_count, 1)

        asyncio.run(run())

    def test_squad_reminders_return_to_their_originating_threads(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                now = datetime(2026, 12, 14, 10, 0, tzinfo=DHAKA_TZ)
                starts_at = (now + timedelta(minutes=5)).astimezone(timezone.utc).isoformat()
                stores = {
                    101: HangoutStore(Path(temp_dir) / "group.sqlite3"),
                    202: HangoutStore(Path(temp_dir) / "dm.sqlite3"),
                }
                for thread_store in stores.values():
                    thread_store.create_squad(starts_at, "member-1")
                app = SimpleNamespace(
                    thread_stores=stores,
                    send_text=AsyncMock(),
                )
                scheduler = HangoutScheduler(app)

                await scheduler._send_squad_reminder(now)

                self.assertEqual(app.send_text.await_count, 2)
                self.assertEqual(
                    [call.kwargs["thread_id"] for call in app.send_text.await_args_list],
                    [101, 202],
                )

        asyncio.run(run())

    def test_help_uses_registered_commands_and_invalid_squad_gets_usage(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "hangout.sqlite3"),
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=SimpleNamespace(reply=AsyncMock()),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                help_message = GroupMessage("1", "member-1", "/help", "2026-01-01T00:00:00+00:00", False, False)
                await handler.handle(help_message, "Rafi")
                help_text = app.send_text.await_args.args[0]
                for command in COMMANDS:
                    self.assertIn(command.usage, help_text)
                    self.assertIn(command.category, help_text)
                self.assertNotIn("/mute", help_text)
                self.assertNotIn("/unmute", help_text)
                self.assertIn("━━━━━━━━━━━━━━━━━━━━", help_text)
                self.assertLessEqual(len(help_text), 900)

                invalid_squad = GroupMessage(
                    "2", "member-1", "/squad tonight", "2026-01-01T00:01:00+00:00", False, False
                )
                await handler.handle(invalid_squad, "Rafi")
                self.assertIn("HH:MM", app.send_text.await_args.args[0])
                app.brain.reply.assert_not_awaited()

        asyncio.run(run())

    def test_external_media_urls_are_validated(self):
        gif_url = "https://media.example/gif.gif"
        self.assertEqual(
            KlipyService._gif_url(
                {"file": {"md": {"gif": {"url": gif_url}}}}
            ),
            gif_url,
        )
        self.assertEqual(
            KlipyService._mp4_url(
                {"file": {"md": {"mp4": {"url": "https://static.klipy.com/clip.mp4"}}}}
            ),
            "https://static.klipy.com/clip.mp4",
        )
        self.assertEqual(KlipyService._gif_url({"file": "unexpected"}), "")
        self.assertTrue(YouTubeService._is_allowed_url("https://youtu.be/clip"))
        self.assertFalse(YouTubeService._is_allowed_url("https://youtube.com:invalid/clip"))
        self.assertFalse(YouTubeService._is_allowed_url("https://example.com/clip"))

    def test_gif_command_sends_media_instead_of_url_text(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                gif = GifResult(
                    "gif-1",
                    "Reaction",
                    "https://static.klipy.com/reaction.mp4",
                )
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "hangout.sqlite3"),
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    klipy=SimpleNamespace(find_new_gif=AsyncMock(return_value=gif)),
                    send_gif=AsyncMock(),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                message = GroupMessage(
                    "gif-1",
                    "member-1",
                    "/gif clutch win",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                )

                await handler.handle(message, "Rafi")

                app.klipy.find_new_gif.assert_awaited_once_with("clutch win")
                app.send_gif.assert_awaited_once_with(gif, thread_id=None)
                app.send_text.assert_not_awaited()

        asyncio.run(run())

    def test_send_gif_uploads_downloaded_mp4_as_thread_video(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                gif = GifResult(
                    "gif-1",
                    "Reaction",
                    "https://static.klipy.com/reaction.mp4",
                )
                klipy = SimpleNamespace(store=app.store)

                async def download_mp4(url, destination):
                    self.assertEqual(url, gif.video_url)
                    destination.write_bytes(b"mp4-data")

                klipy.download_mp4 = AsyncMock(side_effect=download_mp4)
                app._klipy = klipy
                uploaded = []

                async def send_video(path, thread_id=None):
                    uploaded.append((path.exists(), path.read_bytes(), thread_id))

                app.send_video = AsyncMock(side_effect=send_video)
                await app.send_gif(gif, thread_id=202)

                klipy.download_mp4.assert_awaited_once()
                app.send_video.assert_awaited_once()
                self.assertEqual(uploaded, [(True, b"mp4-data", 202)])
                self.assertIn("gif-1", app.store.recent_gif_ids("2000-01-01T00:00:00+00:00"))

        asyncio.run(run())

    def test_klipy_download_rejects_untrusted_urls_and_oversized_files(self):
        async def run():
            service = KlipyService("key", "customer", Mock())
            with TemporaryDirectory() as temp_dir:
                destination = Path(temp_dir) / "animation.mp4"
                with patch("bot.mobile_hangout.media.aiohttp.ClientSession") as client_session:
                    with self.assertRaises(MediaError):
                        await service.download_mp4(
                            "https://example.com/animation.mp4",
                            destination,
                        )
                    client_session.assert_not_called()

                class OversizedResponse:
                    status = 200
                    headers = {"Content-Length": str(20 * 1024 * 1024 + 1)}

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                class FakeSession:
                    def get(self, url):
                        self.url = url
                        return OversizedResponse()

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                with patch(
                    "bot.mobile_hangout.media.aiohttp.ClientSession",
                    return_value=FakeSession(),
                ):
                    with self.assertRaises(MediaError):
                        await service.download_mp4(
                            "https://static.klipy.com/animation.mp4",
                            destination,
                        )
                self.assertFalse(destination.exists())

        asyncio.run(run())

    def test_youtube_command_queues_download_after_fast_acknowledgement(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "hangout.sqlite3"),
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    queue_youtube=Mock(),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                message = GroupMessage(
                    "yt-1",
                    "member-1",
                    "/yt https://youtu.be/clip",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                )

                await handler.handle(message, "Rafi")

                app.queue_youtube.assert_called_once_with(
                    "https://youtu.be/clip",
                    thread_id=None,
                )
                self.assertIn("checking it now", app.send_text.await_args.args[0])

        asyncio.run(run())

    def test_youtube_download_format_is_capped_at_480p(self):
        class CaptureYoutubeDL:
            options = None

            def __init__(self, options):
                CaptureYoutubeDL.options = options

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, url, download):
                return {"duration": 301}

        with TemporaryDirectory() as temp_dir:
            service = YouTubeService(self.make_settings(Path(temp_dir) / "session.json"))
            with patch("bot.mobile_hangout.media.YoutubeDL", CaptureYoutubeDL):
                self.assertIsNone(
                    service._download_if_small(
                        "https://youtu.be/clip",
                        Path(temp_dir),
                    )
                )

        self.assertIn("[height<=480]", CaptureYoutubeDL.options["format"])
        self.assertIn(
            "bestvideo[ext=mp4][vcodec^=avc1][height<=480]+bestaudio[ext=m4a]",
            CaptureYoutubeDL.options["format"],
        )
        self.assertNotIn("[height<=720]", CaptureYoutubeDL.options["format"])


if __name__ == "__main__":
    unittest.main()
