import asyncio
import json
import logging
import os
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from aiograpi import Client
from aiograpi.exceptions import (
    ChallengeRequired,
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientRequestTimeout,
    ClientThrottledError,
    ConnectProxyError,
    DirectThreadNotFound,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)
from yt_dlp.utils import DownloadError

from bot.instagram_client import (
    InstagramChallengeError,
    InstagramClient,
    InstagramSendOutcomeUnknown,
)
from bot.mobile_hangout.app import HangoutApp
from bot.mobile_hangout.ai_brain import AISettings, _final_reply
from bot.mobile_hangout.commands import COMMANDS, CommandHandler
from bot.mobile_hangout.config import HangoutSettings
from bot.mobile_hangout.database import Database, DatabaseConnection
from bot.mobile_hangout.games import GameService, _ActiveTicTacToe
from bot.mobile_hangout.media import GifResult, KlipyService, MediaError, YouTubeService
from bot.mobile_hangout.models import GroupMessage, Member
from bot.mobile_hangout.scheduler import FIXED_POSTS, HangoutScheduler
from bot.mobile_hangout.storage import HangoutStore


DHAKA_TZ = ZoneInfo("Asia/Dhaka")
HEROES_FILE = Path(__file__).resolve().parents[1] / "heroes.json"


class FakeInstagramClient(Client):
    def __init__(self, fail_login=False):
        self.fail_login = fail_login
        self.login_session_ids = []
        self.available_threads = []
        self.known_threads = {}
        self.direct_threads_calls = []
        self.direct_message_calls = []
        self.thread_messages_by_id = {}
        self.thread_messages = []
        self.sent_threads = []
        self.authorization_data = {}
        self.username = ""
        self.settings = {}

    def set_settings(self, settings):
        self.settings = settings
        self.authorization_data = settings.get("authorization_data", {})

    def get_settings(self):
        return {"authorization_data": self.authorization_data}

    async def login_by_sessionid(self, session_id):
        self.login_session_ids.append(session_id)
        if self.fail_login:
            raise ChallengeRequired("verification required")
        self.authorization_data = {"ds_user_id": "123"}
        self.username = "squad_bot"
        return True

    async def direct_threads(self, amount=20, thread_message_limit=None):
        self.direct_threads_calls.append((amount, thread_message_limit))
        if amount == 0:
            return self.available_threads
        return self.available_threads[:amount]

    async def direct_thread(self, thread_id, amount=20):
        del amount
        try:
            return self.known_threads[str(thread_id)]
        except KeyError as error:
            raise DirectThreadNotFound("thread not found") from error

    async def direct_messages(self, thread_id, amount=20):
        self.direct_message_calls.append((thread_id, amount))
        messages = self.thread_messages_by_id.get(thread_id, self.thread_messages)
        return messages[:amount]

    async def direct_send(self, text, thread_ids=None, **kwargs):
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

    async def get_state(self, key, default=None):
        return self.state.get(key, default)

    async def set_state(self, key, value):
        self.state[key] = value


class RecordingPostgresConnection:
    def __init__(self):
        self.query = ""
        self.parameters = ()

    async def execute(self, query, parameters=()):
        self.query = query
        self.parameters = parameters
        return self


class HangoutCoreTests(unittest.TestCase):
    def test_ai_reply_removes_tagged_reasoning_and_keeps_final_answer(self):
        reply = _final_reply(
            "<think>Private reasoning must not be sent.</think>"
            "<answer>The answer is 42.</answer>"
        )

        self.assertEqual(reply, "The answer is 42.")

    def test_ai_reply_with_unmarked_reasoning_is_withheld(self):
        for content in (
            "**Analysis:** I should reason through this first.",
            "Let's think through the answer step by step.",
            "<think>unfinished reasoning",
            (
                'The user typed "shei hint". We need to interpret. Possibly Bangla? '
                '"shei" means "that" in Bengali. We should reply in Banglish.'
            ),
            (
                'The user message: "jibone emn govir ghono chul drkar j hat o dekha jabe na". '
                "This appears to be Bangla or Banglish. Need to detect language."
            ),
        ):
            with self.subTest(content=content):
                self.assertIsNone(_final_reply(content))

    @staticmethod
    def make_settings(session_file, session_id="", youtube_cookie_file=None):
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
            youtube_cookie_file=youtube_cookie_file,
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

    def test_invalid_active_hangman_state_is_rejected(self):
        with TemporaryDirectory() as temp_dir:
            async def run():
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.set_json_state("active_hangman", {"answer": "Layla"})
                games = GameService(store, HEROES_FILE)

                with self.assertRaisesRegex(ValueError, "invalid shape"):
                    await games.start_hangman()
                with self.assertRaisesRegex(ValueError, "invalid shape"):
                    await games.guess_hangman("Layla", "member-1", "Rafi")

            asyncio.run(run())

    def test_secondary_group_commands_use_their_own_thread_without_rescheduling(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.instagram.cl = FakeInstagramClient()
                app.instagram.cl.username = "squad_bot"
                app.instagram.logged_in = True
                app.instagram._thread_id = 101
                app.instagram._group_thread_ids = [101, 202]
                app.send_text = AsyncMock()
                app.scheduler.note_human_message = AsyncMock()
                message = GroupMessage(
                    "secondary-group-1",
                    "member-1",
                    "/unknown",
                    "2026-12-14T05:03:00+00:00",
                    False,
                    False,
                    thread_id=202,
                    is_group=True,
                )

                await app._handle_message_reply(message, "rafi")

                self.assertTrue(
                    any(
                        call.args[0] == "Unknown command—try /help."
                        and call.kwargs.get("thread_id") == 202
                        for call in app.send_text.await_args_list
                    )
                )
                self.assertTrue(
                    all(
                        call.kwargs.get("thread_id") == 202
                        for call in app.send_text.await_args_list
                    )
                )
                app.scheduler.note_human_message.assert_not_awaited()
                self.assertIsNot(app._thread_commands[202].store, app.store)

        asyncio.run(run())

    def test_hero_catalog_includes_roster_roles_skills_and_specs(self):
        async def run():
            games = GameService(
                HangoutStore(Path("unused.sqlite3")),
                HEROES_FILE,
            )
            heroes = await games._load_heroes()
            catalog = json.loads(HEROES_FILE.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(heroes), 100)
            self.assertTrue(
                all(
                    hero["roles"]
                    and hero["lanes"]
                    and hero.get("specialties")
                    and hero.get("ratings")
                    and hero.get("skills")
                    for hero in catalog
                )
            )

        asyncio.run(run())

    def test_group_discovery_registers_every_visible_group_and_keeps_primary_selection(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.set_state("instagram_thread_id", "202")
                groups = [
                    SimpleNamespace(id="101", is_group=True, thread_title="First"),
                    SimpleNamespace(id="202", is_group=True, thread_title="Scheduled"),
                ]
                client = FakeInstagramClient()
                client.available_threads = groups
                adapter = InstagramClient(
                    self.make_settings(session_file),
                    client,
                )
                adapter.logged_in = True

                await adapter.select_group(store)

                self.assertEqual(adapter.group_thread_ids, (101, 202))
                self.assertEqual(adapter.thread_id, 202)
                self.assertEqual(client.direct_threads_calls, [(0, 1)])

        asyncio.run(run())

    def test_ttt_bot_wins_before_blocking_and_uses_center(self):
        self.assertEqual(
            GameService._bot_move(["O", "O", "", "X", "X", "", "", "", ""]),
            2,
        )
        self.assertEqual(
            GameService._bot_move(["X", "X", "", "O", "", "", "", "", ""]),
            2,
        )
        self.assertEqual(
            GameService._bot_move(["X", "", "", "", "", "", "", "", ""]),
            4,
        )

    def test_ttt_detects_a_win_and_a_full_board_draw(self):
        active: _ActiveTicTacToe = {
            "board": ["X", "X", "X", "O", "O", "", "", "", ""],
            "players": {
                "X": {"user_id": "member-1", "username": "Rafi"},
                "O": {"user_id": "member-2", "username": "Mina"},
            },
            "mode": "friend",
            "status": "playing",
            "turn": "X",
            "updated_at": 0,
        }
        result = GameService._ttt_result(active)
        assert result is not None
        self.assertIn("Rafi wins", result)

        active["board"] = ["X", "O", "X", "X", "O", "O", "O", "X", "X"]
        self.assertEqual(GameService._ttt_result(active), "It's a draw! GG.")

    def test_ttt_challenge_restricts_moves_and_expires(self):
        with TemporaryDirectory() as temp_dir:
            async def run():
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                games = GameService(store, HEROES_FILE)
                challenge = await games.start_ttt("member-1", "Rafi", "@Mina")
                self.assertIn("Mina", challenge)
                self.assertIn("Type /accept", challenge)

                rejected = await games.accept_ttt("member-3", "Other")
                self.assertIn("Only the challenged player", rejected)
                accepted = await games.accept_ttt("member-2", "Mina")
                self.assertIn("Rafi's turn", accepted)
                rejected_move = await games.move_ttt("member-3", 3)
                self.assertIn("aren't assigned", rejected_move)
                moved = await games.move_ttt("member-1", 3)
                self.assertIn("❌", moved)
                self.assertIn("Mina's turn", moved)

                active = await games._load_ttt()
                assert active is not None
                active["updated_at"] = 0
                await store.set_json_state("active_ttt", active)
                expired = await games.move_ttt("member-1", 2)
                self.assertIn("No active tic-tac-toe match", expired)

            asyncio.run(run())

    def test_realtime_event_accepts_a_discovered_non_primary_group(self):
        async def run():
            client = FakeInstagramClient()
            client._user_id = 99
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 202
            adapter._group_thread_ids = [202, 303]
            timestamp = int(
                datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc).timestamp()
                * 1_000_000
            )

            message = await adapter.fetch_realtime_message(
                {
                    "message": {
                        "path": "/direct_v2/threads/303/items/12345",
                        "item_id": "12345",
                        "user_id": "2",
                        "text": "Hi from the second group",
                        "timestamp": str(timestamp),
                        "is_sent_by_viewer": False,
                    }
                }
            )

            self.assertIsNotNone(message)
            self.assertEqual(message.thread_id, 303)
            self.assertTrue(message.is_group)
            self.assertEqual(message.text, "Hi from the second group")
            self.assertEqual(client.direct_message_calls, [])

        asyncio.run(run())

    def test_hangman_reveals_letters_awards_persistent_stats_point(self):
        with TemporaryDirectory() as temp_dir:
            async def run():
                database_path = Path(temp_dir) / "hangout.sqlite3"
                store = HangoutStore(database_path)
                games = GameService(store, HEROES_FILE)
                hero = {"name": "Miya", "roles": ["Marksman"], "lanes": ["Gold"]}
                with patch("bot.mobile_hangout.games.random.choice", return_value=hero):
                    started = await games.start_hangman()
                    self.assertIn("_ _ _ _", started)
                    self.assertIn("Hint: Marksman / Gold", started)
                    await games.guess_hangman("m", "member-1", "Rafi")
                    wrong = await games.guess_hangman("z", "member-2", "Mina")
                    self.assertIn("❤️❤️❤️❤️❤️🤍", wrong)
                    await games.guess_hangman("i", "member-3", "Tani")
                    await games.guess_hangman("y", "member-4", "Sami")
                    won = await games.guess_hangman("a", "member-1", "Rafi")

                self.assertIn("Rafi got it", won)
                self.assertEqual((await store.match_stats())[0]["hangman_points"], 1)
                restarted = HangoutStore(database_path)
                self.assertEqual((await restarted.match_stats())[0]["hangman_points"], 1)

                app = SimpleNamespace(
                    store=restarted,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=SimpleNamespace(reply=AsyncMock()),
                )
                handler = CommandHandler(app)
                stats = await handler.stats(
                    GroupMessage("1", "member-1", "/stats", "2026-01-01T00:00:00+00:00", False, False),
                    "Rafi",
                    "",
                )
                self.assertIn("Hangman 1", stats)

            asyncio.run(run())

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
                    "INSTAGRAM_DM_USERNAME": "@chosen_user",
                },
            ):
                settings = HangoutSettings.from_env()

            self.assertEqual(settings.session_file, session_file)
            self.assertEqual(settings.database_path, database_path)
            self.assertEqual(settings.database_url, "postgresql://test.invalid/db")
            self.assertEqual(settings.instagram_dm_username, "chosen_user")

    def test_settings_require_supabase_when_deployment_flag_is_enabled(self):
        with patch.dict(
            os.environ,
            {"SUPABASE_DB_URL": "", "SUPABASE_DB_REQUIRED": "true"},
        ):
            with self.assertRaisesRegex(ValueError, "SUPABASE_DB_URL is required"):
                HangoutSettings.from_env()

    def test_settings_reject_supabase_project_https_url_as_database_uri(self):
        with patch.dict(
            os.environ,
            {"SUPABASE_DB_URL": "https://project.supabase.co"},
        ):
            with self.assertRaisesRegex(
                ValueError,
                "must be a PostgreSQL connection URI",
            ):
                HangoutSettings.from_env()

    def test_postgres_adapter_translates_sqlite_placeholders_and_identity_columns(self):
        async def run():
            raw_connection = RecordingPostgresConnection()
            connection = DatabaseConnection(raw_connection, postgres=True)

            await connection.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
            )
            self.assertIn(
                "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
                raw_connection.query,
            )

            await connection.execute("SELECT id FROM events WHERE id = ?", (7,))
            self.assertEqual(raw_connection.query, "SELECT id FROM events WHERE id = %s")
            self.assertEqual(raw_connection.parameters, (7,))

        asyncio.run(run())

    def test_postgres_schema_name_rejects_sql_fragments(self):
        with self.assertRaisesRegex(ValueError, "schema name is invalid"):
            Database(
                Path("unused.sqlite3"),
                "postgresql://test.invalid/db",
                schema='public"; DROP SCHEMA public;--',
            )

    def test_runtime_state_and_message_history_do_not_open_database(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "hangout.sqlite3"
                store = HangoutStore(path)
                await store.set_state("runtime-only", "value")
                await store.save_messages(
                    [("message-1", "member-1", "Rafi", "hello", "2026-01-01T00:00:00+00:00", False)]
                )
                self.assertEqual(await store.get_state("runtime-only"), "value")
                self.assertEqual(await store.recent_chat(), [("Rafi", "hello")])
                self.assertFalse(path.exists())

        asyncio.run(run())

    def test_slow_database_operation_is_logged_as_warning(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                database = Database(Path(temp_dir) / "hangout.sqlite3")
                with patch(
                    "bot.mobile_hangout.database.perf_counter",
                    side_effect=[10.0, 11.25],
                ):
                    with self.assertLogs("root", level="WARNING") as captured:
                        async with database.connection():
                            pass

                self.assertIn(
                    "Slow database operation (SQLite) took 1.25 seconds.",
                    "\n".join(captured.output),
                )

        asyncio.run(run())

    def test_only_match_stats_and_memories_persist_between_store_instances(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "hangout.sqlite3"
                first_store = HangoutStore(path)
                await first_store.set_state("runtime-only", "value")
                await first_store.save_message(
                    "message-1",
                    "member-1",
                    "Rafi",
                    "do not persist this",
                    "2026-01-01T00:00:00+00:00",
                    False,
                )
                await first_store.record_match("member-1", "Rafi", "win")
                self.assertTrue(await first_store.remember("inside joke", "member-1"))
                self.assertTrue(await first_store.remember("plays Gusion", "member-1"))

                restarted_store = HangoutStore(path)
                self.assertIsNone(await restarted_store.get_state("runtime-only"))
                self.assertEqual(await restarted_store.recent_chat(), [])
                self.assertEqual((await restarted_store.match_stats())[0]["wins"], 1)
                self.assertEqual(
                    await restarted_store.memories("member-1"),
                    ["inside joke", "plays Gusion"],
                )
                self.assertEqual(await restarted_store.memories("member-2"), [])
                async with restarted_store.database.connection() as connection:
                    cursor = await connection.execute(
                        "SELECT user_id, notes FROM memory_containers WHERE user_id = ?",
                        ("member-1",),
                    )
                    container = await cursor.fetchone()
                self.assertEqual(container["user_id"], "member-1")
                self.assertEqual(
                    json.loads(container["notes"]),
                    ["inside joke", "plays Gusion"],
                )

        asyncio.run(run())

    def test_memory_search_returns_the_most_relevant_saved_notes(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.remember("Lord was at 2% health", "member-1")
                await store.remember("Miya takes the gold lane", "member-1")

                results = await store.search_memories(
                    "What did I tell you about Lord at 2%?",
                    "member-1",
                )

                self.assertEqual(results, ["Lord was at 2% health"])

        asyncio.run(run())

    def test_memory_search_finds_named_hero_facts_from_natural_questions(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                note = "Farabi's main hero is Gusion"
                await store.remember(note, "member-1")

                self.assertEqual(
                    await store.search_memories(
                        "whats farabis main hero",
                        "member-1",
                    ),
                    [note],
                )
                self.assertEqual(
                    await store.search_memories(
                        "What's Farabi's main hero?",
                        "member-1",
                    ),
                    [note],
                )
                self.assertEqual(
                    await store.search_memories("Who plays Gusion?", "member-1"),
                    [note],
                )

        asyncio.run(run())

    def test_saved_memories_are_private_to_the_user_who_saved_them(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.remember("I play Gusion", "member-1")
                await store.remember("I play Tigreal", "member-2")
                self.assertTrue(await store.remember("I play Gusion", "member-3"))

                first_user = await store.search_memories("What do I play?", "member-1")
                second_user = await store.search_memories("What do I play?", "member-2")

                self.assertEqual(first_user, ["I play Gusion"])
                self.assertEqual(second_user, ["I play Tigreal"])
                self.assertEqual(await store.memories("member-3"), ["I play Gusion"])
                self.assertFalse(await store.forget("I play Gusion", "member-2"))
                self.assertTrue(await store.forget("I play Gusion", "member-1"))

        asyncio.run(run())

    def test_legacy_memories_are_not_recalled_until_saved_with_an_owner(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "hangout.sqlite3"
                with sqlite3.connect(path) as connection:
                    connection.execute(
                        "CREATE TABLE memories ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "text TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
                    )
                    connection.execute(
                        "INSERT INTO memories(text, created_at) VALUES(?, ?)",
                        ("old note", "2026-01-01T00:00:00+00:00"),
                    )
                connection.close()

                store = HangoutStore(path)
                self.assertEqual(await store.search_memories("old note", "member-1"), [])
                self.assertTrue(await store.remember("old note", "member-2"))
                self.assertEqual(await store.memories("member-1"), [])
                self.assertEqual(await store.memories("member-2"), ["old note"])

        asyncio.run(run())

    def test_legacy_owned_memories_migrate_into_user_containers(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "hangout.sqlite3"
                with sqlite3.connect(path) as connection:
                    connection.execute(
                        "CREATE TABLE memories ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "text TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
                    )
                    connection.execute(
                        "CREATE TABLE memory_owners ("
                        "memory_id INTEGER NOT NULL, user_id TEXT NOT NULL, "
                        "PRIMARY KEY(memory_id, user_id))"
                    )
                    connection.execute(
                        "INSERT INTO memories(text, created_at) VALUES(?, ?)",
                        ("owned legacy note", "2026-01-01T00:00:00+00:00"),
                    )
                    connection.execute(
                        "INSERT INTO memory_owners(memory_id, user_id) VALUES(?, ?)",
                        (1, "member-1"),
                    )
                connection.close()

                store = HangoutStore(path)
                self.assertEqual(
                    await store.memories("member-1"),
                    ["owned legacy note"],
                )
                self.assertEqual(await store.memories("member-2"), [])

        asyncio.run(run())

    def test_member_roster_excludes_bot_tracks_changes_and_rotates_tags(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                changes = await store.update_members(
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
                    member = await store.next_tag_member()
                    self.assertIsNotNone(member)
                    if member:
                        tagged_ids.append(member.user_id)
                self.assertEqual(tagged_ids, ["1", "3", "1"])

                changes = await store.update_members(
                    [Member("3", "mina_new", "Mina"), Member("4", "tani", "Tani")],
                    "99",
                )
                self.assertEqual(changes["joined"], ["4"])
                self.assertEqual(changes["left"], ["1"])
                self.assertEqual(changes["renamed"], ["3"])
                self.assertEqual(
                    [member.user_id for member in await store.active_members()],
                    ["3", "4"],
                )

        asyncio.run(run())

    def test_member_refresh_updates_in_memory_lookup_without_database_reads(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.instagram.cl = FakeInstagramClient()
                app.instagram.cl.authorization_data = {"ds_user_id": "99"}
                app.instagram.cl.username = "squad_bot"
                app.instagram.logged_in = True
                app.instagram._thread_id = 101
                fetch_members = AsyncMock(
                    side_effect=[
                        [Member("1", "rafi", "Rafi"), Member("99", "squad_bot", "Bot")],
                        [
                            Member("1", "rafi_new", "Rafi"),
                            Member("2", "mina", "Mina"),
                            Member("99", "squad_bot", "Bot"),
                        ],
                    ]
                )
                message = GroupMessage(
                    "message-1",
                    "1",
                    "hello",
                    "2026-12-14T05:00:00+00:00",
                    False,
                    False,
                )

                with patch.object(app.instagram, "fetch_members", new=fetch_members):
                    with patch.object(
                        app,
                        "_announce_member_change",
                        new=AsyncMock(),
                    ) as announce:
                        await app.refresh_members()
                        self.assertEqual(app._members_by_id.keys(), {"1"})
                        announce.assert_not_awaited()
                        with patch.object(
                            app.store,
                            "active_members",
                            new=AsyncMock(side_effect=AssertionError("database lookup")),
                        ):
                            self.assertEqual(app._username_for(message), "rafi")

                        await app.refresh_members()
                        self.assertEqual(app._members_by_id["1"].username, "rafi_new")
                        self.assertEqual(app._members_by_id.keys(), {"1", "2"})
                        announce.assert_awaited_once_with(
                            Member("2", "mina", "Mina"),
                            joining=True,
                        )
                    self.assertEqual(fetch_members.await_count, 2)

        asyncio.run(run())

    def test_member_join_and_leave_announcements_use_fixed_text_and_gifs(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                gif = GifResult("gif-1", "celebrate", "https://static.klipy.com/gif.mp4")
                app._klipy = SimpleNamespace(find_new_gif=AsyncMock(return_value=gif))
                app.send_text = AsyncMock()
                app.send_gif = AsyncMock()

                with patch(
                    "bot.mobile_hangout.app.random.choice",
                    side_effect=lambda choices: choices[0],
                ):
                    await app._announce_member_change(
                        Member("1", "mina", "Mina"),
                        joining=True,
                    )
                    await app._announce_member_change(
                        Member("2", "rafi", "Rafi"),
                        joining=False,
                    )

                self.assertIn("@mina", app.send_text.await_args_list[0].args[0])
                self.assertIn("Welcome", app.send_text.await_args_list[0].args[0])
                self.assertIn("@rafi", app.send_text.await_args_list[1].args[0])
                self.assertIn("Farewell", app.send_text.await_args_list[1].args[0])
                self.assertEqual(
                    [call.args[0] for call in app._klipy.find_new_gif.await_args_list],
                    [
                        "funny dramatic welcome celebration",
                        "funny dramatic goodbye farewell",
                    ],
                )
                self.assertEqual(app.send_gif.await_count, 2)

        asyncio.run(run())

    def test_unsend_is_admin_only_and_targets_replied_message(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = SimpleNamespace(
                    store=HangoutStore(Path(temp_dir) / "hangout.sqlite3"),
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(
                        username="squad_bot",
                        unsend_message=AsyncMock(return_value=True),
                    ),
                    brain=SimpleNamespace(reply=AsyncMock()),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                message = GroupMessage(
                    "command-1",
                    "admin-id",
                    "/unsend",
                    "2026-01-01T00:00:00+00:00",
                    False,
                    False,
                    thread_id=123,
                    reply_message_id="456",
                )

                await handler.handle(message, "Fabarizz.Here_")
                app.instagram.unsend_message.assert_awaited_once_with(123, "456")
                self.assertEqual(app.send_text.await_args.args[0], "Message unsent.")

                await handler.handle(message, "another_user")
                self.assertEqual(app.instagram.unsend_message.await_count, 1)
                self.assertIn("Only @fabarizz.here_", app.send_text.await_args.args[0])
                app.brain.reply.assert_not_awaited()

        asyncio.run(run())

    def test_instagram_reply_target_is_extracted_and_unsend_validates_id(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                adapter = InstagramClient(self.make_settings(Path(temp_dir) / "session.json"))
                adapter.logged_in = True
                adapter.cl._user_id = 99
                adapter.cl.direct_message_unsend = AsyncMock(return_value=True)
                message = adapter._as_group_message(
                    SimpleNamespace(
                        id="command-1",
                        user_id="1",
                        text="/unsend",
                        timestamp=datetime.now(timezone.utc),
                        is_sent_by_viewer=False,
                        reply=SimpleNamespace(
                            id="456",
                            user_id="99",
                            text="quoted message",
                        ),
                    ),
                    thread_id=123,
                )

                self.assertEqual(message.reply_message_id, "456")
                self.assertEqual(message.reply_text, "quoted message")
                self.assertTrue(message.replies_to_bot)
                self.assertTrue(await adapter.unsend_message(123, message.reply_message_id))
                adapter.cl.direct_message_unsend.assert_awaited_once_with(123, 456)
                with self.assertRaisesRegex(ValueError, "numeric"):
                    await adapter.unsend_message(123, "not-an-id")

        asyncio.run(run())

    def test_match_stats_include_streaks_and_weekly_titles(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.record_match("1", "Rafi", "win", "2", "Mina")
                await store.record_match("1", "Rafi", "win")
                await store.record_match("1", "Rafi", "lose")
                stats = {
                    player["user_id"]: player
                    for player in await store.match_stats()
                }

                self.assertEqual(stats["1"]["wins"], 2)
                self.assertEqual(stats["1"]["losses"], 1)
                self.assertEqual(stats["1"]["streak"], "L1")
                self.assertEqual(stats["1"]["weekly_wins"], 2)
                self.assertEqual(stats["2"]["weekly_mvps"], 1)

        asyncio.run(run())

    def test_instagram_login_reuses_saved_session_and_saves_it_again(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                session_file.write_text(
                    json.dumps(
                        {"authorization_data": {"sessionid": "saved-session"}}
                    ),
                    encoding="utf-8",
                )
                client = FakeInstagramClient()
                adapter = InstagramClient(self.make_settings(session_file), client)
                await adapter.login()
                self.assertEqual(client.login_session_ids, ["saved-session"])
                self.assertTrue(adapter.logged_in)
                self.assertEqual(adapter.username, "squad_bot")
                saved_session = json.loads(session_file.read_text(encoding="utf-8"))
                self.assertEqual(saved_session["authorization_data"]["ds_user_id"], "123")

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
                self.assertEqual(await store.get_state("instagram_thread_id"), "987654")

                resumed_client = FakeInstagramClient()
                resumed_client.known_threads["987654"] = group
                resumed = InstagramClient(self.make_settings(session_file), resumed_client)
                resumed.logged_in = True
                with patch("builtins.input", side_effect=AssertionError("picker should not run")):
                    await resumed.select_group(store)
                self.assertEqual(resumed.thread_id, 987654)

        asyncio.run(run())

    def test_realtime_event_fetches_only_its_selected_group_message(self):
        async def run():
            timestamp = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)
            group_message = SimpleNamespace(
                id="12345",
                user_id="2",
                text="@squad_bot hi",
                timestamp=timestamp,
                is_sent_by_viewer=False,
                reply=None,
                thread_id=202,
            )
            client = FakeInstagramClient()
            client.thread_messages = [group_message]
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 202
            client.direct_message = AsyncMock(return_value=group_message)

            message = await adapter.fetch_realtime_message(
                {
                    "message": {
                        "path": "/direct_v2/threads/202/items/12345",
                        "thread_id": 202,
                        "item_id": "54321",
                    }
                }
            )

            client.direct_message.assert_awaited_once_with(202, 12345, amount=5)
            self.assertEqual(client.direct_threads_calls, [])
            self.assertEqual(message.text, "@squad_bot hi")
            self.assertEqual(message.thread_id, 202)
            self.assertTrue(message.is_group)

        asyncio.run(run())

    def test_incomplete_realtime_event_fetch_is_bounded(self):
        async def run():
            async def slow_fetch(*args, **kwargs):
                await asyncio.sleep(10)

            client = FakeInstagramClient()
            client.direct_message = AsyncMock(side_effect=slow_fetch)
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 202
            payload = {
                "message": {
                    "path": "/direct_v2/threads/202/items/12345",
                    "item_id": "12345",
                }
            }

            with patch(
                "bot.instagram_client._REALTIME_MESSAGE_FETCH_TIMEOUT_SECONDS",
                0.01,
            ):
                message = await adapter.fetch_realtime_message(payload)

            self.assertIsNone(message)
            client.direct_message.assert_awaited_once_with(202, 12345, amount=5)

        asyncio.run(run())

    def test_complete_realtime_payload_skips_instagram_message_fetch(self):
        async def run():
            client = FakeInstagramClient()
            client._user_id = 99
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 202
            client.direct_message = AsyncMock()
            timestamp = int(
                datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc).timestamp()
                * 1_000_000
            )

            message = await adapter.fetch_realtime_message(
                {
                    "message": {
                        "path": "/direct_v2/threads/202/items/12345",
                        "item_id": "12345",
                        "user_id": "2",
                        "text": "Hi",
                        "timestamp": str(timestamp),
                        "is_sent_by_viewer": False,
                        "replied_to_message": {
                            "item_id": "54321",
                            "user_id": "99",
                            "text": "Hey",
                        },
                    }
                }
            )

            client.direct_message.assert_not_awaited()
            self.assertEqual(message.message_id, "12345")
            self.assertEqual(message.text, "Hi")
            self.assertEqual(message.sent_at, "2026-12-14T05:00:00+00:00")
            self.assertTrue(message.replies_to_bot)
            self.assertEqual(message.reply_message_id, "54321")
            self.assertEqual(message.reply_text, "Hey")

        asyncio.run(run())

    def test_dm_thread_selection_matches_username_and_reuses_saved_id(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                target_thread = SimpleNamespace(
                    id="303",
                    is_group=False,
                    users=[
                        SimpleNamespace(pk=2, username="fabarizz.here_"),
                        SimpleNamespace(pk=99, username="squad_bot"),
                    ],
                    messages=[],
                )
                client = FakeInstagramClient()
                client.available_threads = [
                    SimpleNamespace(
                        id="202",
                        is_group=False,
                        users=[SimpleNamespace(pk=3, username="another_user")],
                        messages=[],
                    ),
                    target_thread,
                ]
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True

                await adapter.select_dm_thread()
                self.assertEqual(adapter.dm_thread_id, 303)
                self.assertEqual(client.direct_threads_calls, [(100, 1)])

                resumed_client = FakeInstagramClient()
                resumed_client.known_threads["303"] = target_thread
                resumed = InstagramClient(
                    self.make_settings(session_file),
                    resumed_client,
                )
                resumed.logged_in = True
                await resumed.select_dm_thread()

                self.assertEqual(resumed.dm_thread_id, 303)
                self.assertEqual(resumed_client.direct_threads_calls, [])
                self.assertEqual(resumed_client.direct_message_calls, [])

        asyncio.run(run())

    def test_instagram_realtime_connects_and_subscribes_to_direct_events(self):
        async def run():
            client = FakeInstagramClient()
            client.realtime_on = Mock()
            realtime = SimpleNamespace(direct_subscribe=AsyncMock())
            client.realtime_connect = AsyncMock(return_value=realtime)
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            handler = Mock()

            await adapter.connect_realtime(handler)

            self.assertEqual(
                client.realtime_on.call_args_list,
                [
                    unittest.mock.call("message", handler),
                    unittest.mock.call("direct", handler),
                ],
            )
            client.realtime_connect.assert_awaited_once_with()
            realtime.direct_subscribe.assert_awaited_once_with(amount=1)

        asyncio.run(run())

    def test_direct_realtime_inbox_thread_event_is_accepted_as_a_group_message(self):
        async def run():
            timestamp = int(
                datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc).timestamp()
                * 1_000_000
            )
            client = FakeInstagramClient()
            client._user_id = 99
            client.direct_message = AsyncMock()
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 101
            payload = {
                "path": "/direct_v2/inbox/threads/101/items/12345",
                "thread_id": "101",
                "value": {
                    "item_id": "12345",
                    "user_id": "2",
                    "text": "/help",
                    "timestamp": timestamp,
                    "is_sent_by_viewer": False,
                },
            }

            message = await adapter.fetch_realtime_message(payload)

            client.direct_message.assert_not_awaited()
            self.assertEqual(message.thread_id, 101)
            self.assertEqual(message.message_id, "12345")
            self.assertEqual(message.text, "/help")
            self.assertTrue(message.is_group)

        asyncio.run(run())

    def test_instagram_realtime_attention_challenge_is_not_silenced(self):
        async def run():
            client = FakeInstagramClient()
            client.realtime_on = Mock()
            client.realtime_connect = AsyncMock(
                return_value=SimpleNamespace(
                    direct_subscribe=AsyncMock(
                        side_effect=ChallengeRequired("verification required")
                    )
                )
            )
            client.realtime_disconnect = AsyncMock()
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True

            with self.assertLogs("root", level="CRITICAL"):
                with self.assertRaises(InstagramChallengeError):
                    await adapter.connect_realtime(Mock())

            client.realtime_disconnect.assert_awaited_once_with()

        asyncio.run(run())

    def test_instagram_sends_to_the_requested_inbox_thread(self):
        async def run():
            client = FakeInstagramClient()
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 101
            adapter._thread_is_group = {101: True, 202: False}

            with self.assertLogs("root", level="INFO") as captured:
                sent = await adapter.send_text("private message", thread_id=202)

            self.assertEqual(client.sent_threads, [[202]])
            self.assertEqual(sent.thread_id, 202)
            self.assertFalse(sent.is_group)
            output = "\n".join(captured.output)
            self.assertIn("Instagram text send took", output)
            self.assertNotIn("private message", output)

    def test_instagram_video_send_logs_duration_without_path(self):
        async def run():
            client = FakeInstagramClient()
            client.direct_send_video = AsyncMock(
                return_value=SimpleNamespace(
                    id="sent-video",
                    user_id="123",
                    text="",
                    timestamp=datetime.now(timezone.utc),
                    is_sent_by_viewer=True,
                    reply=None,
                )
            )
            adapter = InstagramClient(self.make_settings(Path("session.json")), client)
            adapter.logged_in = True
            adapter._thread_id = 101
            adapter._thread_is_group = {101: True}

            with self.assertLogs("root", level="INFO") as captured:
                await adapter.send_video(Path("private-video.mp4"))

            output = "\n".join(captured.output)
            self.assertIn("Instagram video send took", output)
            self.assertNotIn("private-video.mp4", output)

        asyncio.run(run())

        asyncio.run(run())

    def test_instagram_client_serializes_async_client_calls(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                adapter = InstagramClient(
                    self.make_settings(Path(temp_dir) / "session.json"),
                    FakeInstagramClient(),
                )
                active_calls = 0
                max_active_calls = 0

                async def client_call():
                    nonlocal active_calls, max_active_calls
                    active_calls += 1
                    max_active_calls = max(max_active_calls, active_calls)
                    await asyncio.sleep(0.02)
                    active_calls -= 1

                await asyncio.gather(
                    adapter._call(client_call),
                    adapter._call(client_call),
                )
                self.assertEqual(max_active_calls, 1)

        asyncio.run(run())

    def test_instagram_client_retries_transient_network_errors_with_backoff(self):
        async def run():
            adapter = InstagramClient(
                self.make_settings(Path("session.json")),
                FakeInstagramClient(),
            )
            delays = []

            async def record_delay(seconds):
                delays.append(seconds)

            request = AsyncMock(
                side_effect=[
                    ClientConnectionError("connection lost"),
                    ClientRequestTimeout("request timed out"),
                    ClientIncompleteReadError("response incomplete"),
                    ClientThrottledError("temporarily throttled"),
                    ConnectProxyError("connection failed"),
                    "ready",
                ]
            )

            with patch(
                "bot.instagram_client.asyncio.sleep",
                new=AsyncMock(side_effect=record_delay),
            ):
                with self.assertLogs("root", level="WARNING"):
                    result = await adapter._call(request)

            self.assertEqual(result, "ready")
            self.assertEqual(delays, [30, 60, 120, 240, 300])
            self.assertEqual(request.await_count, 6)

        asyncio.run(run())

    def test_instagram_send_is_not_retried_after_ambiguous_network_error(self):
        async def run():
            client = FakeInstagramClient()
            adapter = InstagramClient(
                self.make_settings(Path("session.json")),
                client,
            )
            adapter.logged_in = True
            adapter._thread_id = 101
            client.direct_send = AsyncMock(
                side_effect=ClientConnectionError("connection lost")
            )
            sleep = AsyncMock()

            with patch("bot.instagram_client.asyncio.sleep", new=sleep):
                with self.assertLogs("root", level="WARNING"):
                    with self.assertRaises(InstagramSendOutcomeUnknown):
                        await adapter.send_text("hello")

            client.direct_send.assert_awaited_once()
            sleep.assert_not_awaited()

        asyncio.run(run())

    def test_realtime_message_is_handled_once_with_no_history_fetch(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                message = GroupMessage(
                    "message-1",
                    "member-1",
                    "What about this?",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    True,
                    thread_id=101,
                    reply_text="The previous message",
                )
                app.instagram.fetch_realtime_message = AsyncMock(return_value=message)
                app.commands.handle = AsyncMock()
                app.scheduler.note_human_message = AsyncMock()

                payload = {
                    "message": {
                        "path": "/direct_v2/threads/101/items/1",
                        "thread_id": 101,
                        "item_id": "1",
                    }
                }
                await app._process_realtime_message(payload)
                await app._process_realtime_message(payload)
                await asyncio.gather(*tuple(app._reply_tasks))

                app.instagram.fetch_realtime_message.assert_awaited_once()
                app.commands.handle.assert_awaited_once_with(message, "member-1")

        asyncio.run(run())

    def test_private_dm_reply_is_sent_to_its_thread_without_rescheduling_group_posts(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.instagram.cl = FakeInstagramClient()
                app.instagram.cl.authorization_data = {"ds_user_id": "99"}
                app.instagram.cl.username = "squad_bot"
                app.instagram.logged_in = True
                app.instagram._thread_id = 101
                app.brain.reply = AsyncMock(return_value="Hello from the bot.")
                app.send_text = AsyncMock()
                message = GroupMessage(
                    "dm-1",
                    "member-1",
                    "Hi there",
                    "2026-12-14T05:03:00+00:00",
                    False,
                    False,
                    thread_id=303,
                    is_group=False,
                    username="rafi",
                )
                note_human_message = AsyncMock()

                with patch.object(
                    app.scheduler,
                    "note_human_message",
                    new=note_human_message,
                ):
                    await app._handle_message_reply(message, "rafi")

                self.assertEqual(app.send_text.await_count, 2)
                self.assertTrue(
                    all(
                        call.kwargs["thread_id"] == 303
                        for call in app.send_text.await_args_list
                    )
                )
                app.brain.reply.assert_awaited_once()
                note_human_message.assert_not_awaited()

        asyncio.run(run())

    def test_realtime_events_are_processed_without_an_inbox_poll(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app._realtime_connected = True
                message = GroupMessage(
                    "event-message",
                    "member-1",
                    "hi",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                )
                app.instagram.fetch_realtime_message = AsyncMock(return_value=message)
                app.commands.handle = AsyncMock()
                app.scheduler.note_human_message = AsyncMock()
                app._on_realtime_message(
                    {
                        "message": {
                            "path": "/direct_v2/threads/101/items/1",
                            "item_id": "1",
                        }
                    }
                )
                await asyncio.gather(*tuple(app._reply_tasks))
                await asyncio.sleep(0)
                if app._reply_tasks:
                    await asyncio.gather(*tuple(app._reply_tasks))
                app.instagram.fetch_realtime_message.assert_awaited_once()
                app.commands.handle.assert_awaited_once_with(message, "member-1")

        asyncio.run(run())

    def test_realtime_connect_failure_stops_startup_without_polling(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.instagram.connect_realtime = AsyncMock(
                    side_effect=OSError("realtime unavailable")
                )
                app.instagram.disconnect_realtime = AsyncMock()

                with self.assertLogs("root", level="WARNING") as captured:
                    with self.assertRaisesRegex(RuntimeError, "startup stopped"):
                        await app._start_realtime()

                self.assertFalse(app._realtime_connected)
                app.instagram.disconnect_realtime.assert_awaited_once_with()
                self.assertIn("inbox connection failed", "\n".join(captured.output))

        asyncio.run(run())

    def test_startup_does_not_send_a_greeting(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.brain = SimpleNamespace(initialize=AsyncMock())
                app.instagram = SimpleNamespace(
                    login=AsyncMock(),
                    select_group=AsyncMock(),
                    select_dm_thread=AsyncMock(),
                    group_thread_ids=(101,),
                    username="squad_bot",
                    user_id="bot-1",
                )
                app.store = SimpleNamespace()
                app.store_for_thread = Mock()
                app.refresh_members = AsyncMock()
                app.send_text = AsyncMock()
                app._start_realtime = AsyncMock(
                    side_effect=RuntimeError("stop after startup setup")
                )

                with self.assertRaisesRegex(RuntimeError, "stop after startup"):
                    await app.run()

                app.send_text.assert_not_awaited()

        asyncio.run(run())

    def test_realtime_failure_stops_inbox_processing(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app._realtime_connected = True
                app.instagram.realtime_read_once = AsyncMock(
                    side_effect=OSError("realtime disconnected")
                )
                app.instagram.disconnect_realtime = AsyncMock()

                with self.assertLogs("root", level="WARNING") as captured:
                    with self.assertRaisesRegex(RuntimeError, "connection was lost"):
                        await app._realtime_reader_loop()

                self.assertFalse(app._realtime_connected)
                app.instagram.disconnect_realtime.assert_awaited_once_with()
                self.assertIn("cannot continue", "\n".join(captured.output))

        asyncio.run(run())

    def test_reply_tasks_are_deduplicated_and_limited_to_two(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                active = 0
                max_active = 0
                two_started = asyncio.Event()
                release = asyncio.Event()

                async def handle_message(message, username):
                    nonlocal active, max_active
                    if not message.message_id or username != "member":
                        raise AssertionError("reply task received invalid message context")
                    active += 1
                    max_active = max(max_active, active)
                    if active == 2:
                        two_started.set()
                    try:
                        await release.wait()
                    finally:
                        active -= 1

                app.commands.handle = AsyncMock(side_effect=handle_message)
                app.scheduler.note_human_message = AsyncMock()
                messages = [
                    GroupMessage(
                        str(index),
                        f"member-{index}",
                        f"message {index}",
                        "2026-12-14T05:01:00+00:00",
                        False,
                        False,
                    )
                    for index in range(3)
                ]

                for message in messages:
                    app._schedule_message_reply(message, "member")
                app._schedule_message_reply(messages[0], "member")

                await asyncio.wait_for(two_started.wait(), timeout=1)
                self.assertEqual(app.commands.handle.await_count, 2)
                release.set()
                await asyncio.gather(*tuple(app._reply_tasks))
                await asyncio.sleep(0)

                self.assertEqual(max_active, 2)
                self.assertEqual(app.commands.handle.await_count, 3)
                self.assertEqual(app.scheduler.note_human_message.await_count, 3)
                self.assertFalse(app._reply_tasks)
                self.assertFalse(app._replying_message_ids)

        asyncio.run(run())

    def test_reply_task_exceptions_are_logged(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                app.commands.handle = AsyncMock(
                    side_effect=RuntimeError("test reply failure")
                )
                app.scheduler.note_human_message = AsyncMock()
                message = GroupMessage(
                    "failed-reply",
                    "member-1",
                    "hello",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                )

                with self.assertLogs(level="ERROR") as captured:
                    app._schedule_message_reply(message, "member")
                    await asyncio.gather(*tuple(app._reply_tasks), return_exceptions=True)
                    await asyncio.sleep(0)

                self.assertIn(
                    "Instagram group message reply task failed.",
                    captured.output[0],
                )
                self.assertFalse(app._reply_tasks)
                self.assertFalse(app._replying_message_ids)

        asyncio.run(run())

    def test_instagram_attention_error_in_reply_task_stops_the_app(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                error = InstagramChallengeError("manual attention required")

                async def fail_reply():
                    raise error

                watcher = asyncio.create_task(app._raise_on_instagram_attention())
                reply_task = asyncio.create_task(fail_reply())
                app._reply_tasks.add(reply_task)
                reply_task.add_done_callback(app._reply_task_done)

                with self.assertRaises(InstagramChallengeError):
                    await watcher

                await asyncio.gather(reply_task, return_exceptions=True)

        asyncio.run(run())

    def test_settings_no_longer_require_a_group_thread_id(self):
        with patch("bot.mobile_hangout.config.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            settings = HangoutSettings.from_env()
        self.assertFalse(hasattr(settings, "thread_id"))
        self.assertFalse(hasattr(settings, "instagram_group_id"))
        self.assertFalse(hasattr(settings, "ambient_reply_chance"))
        self.assertEqual(settings.youtube_max_duration_seconds, 300)
        self.assertIsNone(settings.youtube_cookie_file)
        self.assertEqual(settings.instagram_dm_username, "fabarizz.here_")

        with patch("bot.mobile_hangout.config.load_dotenv"), patch.dict(
            os.environ,
            {"YOUTUBE_COOKIE_FILE": "youtube_cookies.txt"},
            clear=True,
        ):
            settings = HangoutSettings.from_env()
        self.assertEqual(settings.youtube_cookie_file, HEROES_FILE.parent / "youtube_cookies.txt")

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

                await handler.handle(
                    GroupMessage("1", "member-1", "😒💢", "2026-01-01T00:00:00+00:00", False, False),
                    "Rafi",
                )
                app.brain.reply.assert_not_awaited()
                app.send_text.assert_not_awaited()

                await handler.handle(
                    GroupMessage("2", "member-1", "@squad_bot hi", "2026-01-01T00:01:00+00:00", False, False),
                    "Rafi",
                )
                await handler.handle(
                    GroupMessage(
                        "3",
                        "member-1",
                        "I agree",
                        "2026-01-01T00:02:00+00:00",
                        False,
                        False,
                        reply_message_id="other-member-message",
                        reply_text="Another member's message",
                    ),
                    "Rafi",
                )
                await handler.handle(
                    GroupMessage(
                        "4",
                        "member-1",
                        "What do you think?",
                        "2026-01-01T00:03:00+00:00",
                        False,
                        True,
                        reply_message_id="bot-message",
                        reply_text="Earlier bot message",
                    ),
                    "Rafi",
                )
                await handler.handle(
                    GroupMessage(
                        "5",
                        "member-1",
                        "@squad_bot what do you think?",
                        "2026-01-01T00:04:00+00:00",
                        False,
                        False,
                        reply_message_id="other-member-message",
                        reply_text="Another member's message",
                    ),
                    "Rafi",
                )
                self.assertEqual(app.brain.reply.await_count, 3)
                self.assertEqual(app.send_text.await_count, 3)
                self.assertEqual(
                    app.brain.reply.await_args_list[0].args[2],
                    [],
                )
                self.assertEqual(
                    app.brain.reply.await_args_list[1].args[2],
                    [("Replied-to message", "Earlier bot message")],
                )
                self.assertEqual(
                    app.brain.reply.await_args_list[2].args[2],
                    [("Replied-to message", "Another member's message")],
                )

        asyncio.run(run())

    def test_ai_failure_does_not_send_a_canned_group_reply(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                brain = SimpleNamespace(reply=AsyncMock(return_value=None))
                send_text = AsyncMock()
                app = SimpleNamespace(
                    store=store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=brain,
                    send_text=send_text,
                )
                handler = CommandHandler(app)
                message = GroupMessage(
                    "message-1",
                    "member-1",
                    "@squad_bot hi",
                    "2026-01-01T00:01:00+00:00",
                    False,
                    False,
                )

                await handler.handle(message, "Rafi")

                brain.reply.assert_awaited_once()
                send_text.assert_not_awaited()

        asyncio.run(run())

    def test_only_memory_related_replies_query_saved_notes(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                store.search_memories = AsyncMock(return_value=["Lord was at 2% health"])
                brain = SimpleNamespace(reply=AsyncMock(return_value=None))
                app = SimpleNamespace(
                    store=store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=brain,
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                casual = GroupMessage(
                    "message-1",
                    "member-1",
                    "@squad_bot hi",
                    "2026-01-01T00:01:00+00:00",
                    False,
                    False,
                )
                joke_request = GroupMessage(
                    "message-2",
                    "member-1",
                    "@squad_bot tell me a joke",
                    "2026-01-01T00:01:30+00:00",
                    False,
                    False,
                )
                generic_what = GroupMessage(
                    "message-3",
                    "member-1",
                    "@squad_bot what's the best movie?",
                    "2026-01-01T00:01:45+00:00",
                    False,
                    False,
                )
                recall = GroupMessage(
                    "message-4",
                    "member-1",
                    "@squad_bot what did I tell you about Lord?",
                    "2026-01-01T00:02:00+00:00",
                    False,
                    False,
                )
                main_hero = GroupMessage(
                    "message-5",
                    "member-1",
                    "@squad_bot whats farabis main hero?",
                    "2026-01-01T00:02:15+00:00",
                    False,
                    False,
                )
                who_plays = GroupMessage(
                    "message-6",
                    "member-1",
                    "@squad_bot who plays Gusion?",
                    "2026-01-01T00:02:30+00:00",
                    False,
                    False,
                )

                await handler.handle(casual, "Rafi")
                await handler.handle(joke_request, "Rafi")
                await handler.handle(generic_what, "Rafi")
                store.search_memories.assert_not_awaited()
                for message in (recall, main_hero, who_plays):
                    await handler.handle(message, "Rafi")

                self.assertEqual(store.search_memories.await_count, 3)
                for message in (recall, main_hero, who_plays):
                    store.search_memories.assert_any_await(message.text, message.user_id)
                self.assertEqual(brain.reply.await_args.kwargs["memories"], ["Lord was at 2% health"])

        asyncio.run(run())

    def test_story_and_roast_use_only_the_replied_to_message(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                app = SimpleNamespace(
                    store=store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    brain=SimpleNamespace(reply=AsyncMock(return_value="A fun reply.")),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                message = GroupMessage(
                    "message-1",
                    "member-1",
                    "/story",
                    "2026-01-01T00:00:00+00:00",
                    False,
                    False,
                    reply_text="Quoted squad message",
                )

                await store.set_roast_enabled("member-1", True)
                await handler.story(message, "Rafi", "")
                await handler.roast(message, "Rafi", "me")

                self.assertEqual(app.brain.reply.await_count, 2)
                for call in app.brain.reply.await_args_list:
                    self.assertEqual(
                        call.args[2],
                        [("Replied-to message", "Quoted squad message")],
                    )

        asyncio.run(run())

    def test_group_picker_replaces_a_stale_saved_group(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.set_state("instagram_thread_id", "123")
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
                self.assertEqual(await store.get_state("instagram_thread_id"), "987654")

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

    def test_group_picker_does_not_swallow_instagram_challenge(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                session_file = Path(temp_dir) / "instagram_session.json"
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                await store.set_state("instagram_thread_id", "123")
                client = FakeInstagramClient()
                adapter = InstagramClient(self.make_settings(session_file), client)
                adapter.logged_in = True
                attention_errors = (
                    ChallengeRequired("verification required"),
                    FeedbackRequired("feedback required"),
                    LoginRequired("login required"),
                    PleaseWaitFewMinutes("please wait"),
                )
                for error in attention_errors:
                    with patch.object(client, "direct_thread", side_effect=error):
                        with self.assertRaises(InstagramChallengeError):
                            await adapter.select_group(store)

        with self.assertLogs(level=logging.CRITICAL):
            asyncio.run(run())

    def test_due_automatic_post_is_rescheduled_until_dhaka_active_hours(self):
        async def run():
            app = SimpleNamespace(store=FakeStore())
            scheduler = HangoutScheduler(app)
            overnight = datetime(2026, 12, 14, 4, 30, tzinfo=DHAKA_TZ)
            await scheduler._send_auto_post_if_due(overnight)
            next_time = datetime.fromisoformat(app.store.state["auto_next_at"])
            next_local = next_time.astimezone(DHAKA_TZ)
            self.assertEqual((next_local.hour, next_local.minute), (6, 0))

        asyncio.run(run())

    def test_auto_posts_reschedule_after_thirty_minutes(self):
        async def run():
            store = FakeStore()
            app = SimpleNamespace(store=store)
            scheduler = HangoutScheduler(app)
            now = datetime(2026, 12, 14, 10, 15, tzinfo=DHAKA_TZ)
            await store.set_state(
                "auto_next_at",
                (now.astimezone(timezone.utc) - timedelta(minutes=1)).isoformat(),
            )

            with patch.object(
                scheduler,
                "_make_auto_post",
                new=AsyncMock(return_value=True),
            ):
                await scheduler._send_auto_post_if_due(now)

            next_time = datetime.fromisoformat(await store.get_state("auto_next_at"))
            next_local = next_time.astimezone(DHAKA_TZ)
            self.assertEqual((next_local.hour, next_local.minute), (10, 45))

        asyncio.run(run())

    def test_auto_post_backoff_after_two_ignored_posts_resets_on_reply(self):
        async def run():
            store = FakeStore()
            app = SimpleNamespace(store=store)
            scheduler = HangoutScheduler(app)
            now = datetime(2026, 12, 14, 10, 15, tzinfo=DHAKA_TZ)
            now_utc = now.astimezone(timezone.utc)
            await store.set_state("auto_next_at", (now_utc - timedelta(minutes=1)).isoformat())
            await store.set_state("auto_waiting_since", (now_utc - timedelta(hours=1)).isoformat())

            with patch.object(scheduler, "_make_auto_post", new_callable=AsyncMock) as make_post:
                await scheduler._send_auto_post_if_due(now)
                self.assertEqual(await store.get_state("auto_ignored_posts"), "1")

                await store.set_state("auto_next_at", (now_utc - timedelta(minutes=1)).isoformat())
                await store.set_state("auto_waiting_since", now_utc.isoformat())
                await scheduler._send_auto_post_if_due(now)
                self.assertEqual(await store.get_state("auto_ignored_posts"), "2")
                stored_next = await store.get_state("auto_next_at")
                if stored_next is None:
                    raise AssertionError("The scheduler did not persist its next automatic post.")
                next_local = datetime.fromisoformat(stored_next).astimezone(DHAKA_TZ)
                self.assertEqual((next_local.hour, next_local.minute), (13, 15))
                self.assertEqual(make_post.await_count, 2)

            await scheduler.note_human_message((now_utc + timedelta(minutes=1)).isoformat())
            self.assertEqual(await store.get_state("auto_ignored_posts"), "0")
            self.assertEqual(await store.get_state("auto_waiting_since"), "")

        asyncio.run(run())

    def test_scheduler_does_not_mark_failed_ai_post_as_waiting(self):
        async def run():
            store = FakeStore()
            scheduler = HangoutScheduler(SimpleNamespace(store=store))
            now = datetime(2026, 12, 14, 10, 15, tzinfo=DHAKA_TZ)
            now_utc = now.astimezone(timezone.utc)
            await store.set_state(
                "auto_next_at",
                (now_utc - timedelta(minutes=1)).isoformat(),
            )

            with patch.object(
                scheduler,
                "_make_auto_post",
                new=AsyncMock(return_value=False),
            ):
                with patch(
                    "bot.mobile_hangout.scheduler.random.randint",
                    return_value=20,
                ):
                    await scheduler._send_auto_post_if_due(now)

            self.assertEqual(await store.get_state("auto_waiting_since", ""), "")

        asyncio.run(run())

    def test_scheduler_stops_on_instagram_attention_errors(self):
        async def run():
            scheduler = HangoutScheduler(SimpleNamespace())
            scheduler._tick = AsyncMock(
                side_effect=InstagramChallengeError("manual attention required")
            )

            with self.assertRaises(InstagramChallengeError):
                await scheduler.run()

        asyncio.run(run())

    def test_scheduled_post_mute_uses_local_file_not_database(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                scheduler = HangoutScheduler(
                    SimpleNamespace(
                        settings=SimpleNamespace(database_path=root / "hangout.sqlite3")
                    )
                )
                now = datetime(2026, 12, 14, 6, 0, tzinfo=DHAKA_TZ)

                self.assertFalse(await scheduler._is_muted(now))
                mute_file = root / "auto_muted_until.txt"
                mute_file.write_text("permanent", encoding="utf-8")
                self.assertTrue(await scheduler._is_muted(now))
                mute_file.write_text("", encoding="utf-8")
                self.assertFalse(await scheduler._is_muted(now))
                self.assertFalse((root / "hangout.sqlite3").exists())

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
                    datetime(2026, 12, 14, 6, 4, tzinfo=DHAKA_TZ)
                )
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 6, 5, tzinfo=DHAKA_TZ)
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

    def test_fixed_posts_are_sent_to_every_discovered_group(self):
        async def run():
            stores = {101: FakeStore(), 202: FakeStore()}
            send_text = AsyncMock()
            app = SimpleNamespace(
                store=stores[101],
                instagram=SimpleNamespace(group_thread_ids=(101, 202)),
                store_for_thread=lambda thread_id: stores[thread_id],
                send_text=send_text,
            )
            scheduler = HangoutScheduler(app)

            with patch(
                "bot.mobile_hangout.scheduler.random.choice",
                side_effect=lambda messages: messages[0],
            ):
                await scheduler._send_fixed_post_if_due(
                    datetime(2026, 12, 14, 6, 1, tzinfo=DHAKA_TZ)
                )

            self.assertEqual(
                [call.kwargs["thread_id"] for call in send_text.await_args_list],
                [101, 202],
            )
            self.assertEqual(
                [call.args[0] for call in send_text.await_args_list],
                [FIXED_POSTS[6][0], FIXED_POSTS[6][0]],
            )
            self.assertEqual(stores[101].state["fixed_post_sent_06"], "2026-12-14")
            self.assertEqual(stores[202].state["fixed_post_sent_06"], "2026-12-14")

        asyncio.run(run())

    def test_fixed_post_is_not_retried_after_unknown_send_outcome(self):
        async def run():
            store = FakeStore()
            app = SimpleNamespace(
                store=store,
                send_text=AsyncMock(
                    side_effect=InstagramSendOutcomeUnknown("delivery unknown")
                ),
            )
            scheduler = HangoutScheduler(app)
            post_time = datetime(2026, 12, 14, 6, 1, tzinfo=DHAKA_TZ)

            with self.assertRaises(InstagramSendOutcomeUnknown):
                await scheduler._send_fixed_post_if_due(post_time)
            await scheduler._send_fixed_post_if_due(post_time)

            app.send_text.assert_awaited_once()
            self.assertEqual(
                store.state["fixed_post_sent_06"],
                "unknown:2026-12-14",
            )

        asyncio.run(run())

    def test_squad_reminder_is_not_retried_after_unknown_send_outcome(self):
        async def run():
            now = datetime(2026, 12, 14, 10, 0, tzinfo=DHAKA_TZ)
            starts_at = (now + timedelta(minutes=5)).astimezone(timezone.utc).isoformat()
            store = SimpleNamespace(
                latest_squad=AsyncMock(
                    return_value={"id": 7, "starts_at": starts_at}
                ),
                get_state=AsyncMock(side_effect=["", "unknown:7"]),
                squad_members=AsyncMock(return_value=[]),
                set_state=AsyncMock(),
            )
            app = SimpleNamespace(
                thread_stores={101: store},
                send_text=AsyncMock(
                    side_effect=InstagramSendOutcomeUnknown("delivery unknown")
                ),
            )
            scheduler = HangoutScheduler(app)

            with self.assertRaises(InstagramSendOutcomeUnknown):
                await scheduler._send_squad_reminder(now)
            await scheduler._send_squad_reminder(now)

            app.send_text.assert_awaited_once()
            store.set_state.assert_awaited_once_with(
                "reminded_squad_id",
                "unknown:7",
            )

        asyncio.run(run())

    def test_fixed_posts_are_not_sent_after_the_five_minute_retry_window(self):
        async def run():
            app = SimpleNamespace(
                store=FakeStore(),
                send_text=AsyncMock(),
            )
            scheduler = HangoutScheduler(app)

            await scheduler._send_fixed_post_if_due(
                datetime(2026, 12, 14, 10, 5, tzinfo=DHAKA_TZ)
            )

            app.send_text.assert_not_awaited()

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
                next_tag_member=AsyncMock(return_value=member),
                record_gif=AsyncMock(),
                recent_chat=AsyncMock(return_value=[]),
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
                posted = await scheduler._make_auto_post(
                    datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
                )
            self.assertTrue(posted)

            self.assertIn("Good morning", send_text.await_args.args[0])
            self.assertIn("@rafi", send_text.await_args.args[0])
            scheduler.app.send_gif.assert_awaited_once()
            self.assertEqual(brain.reply.await_count, 1)
            klipy.find_new_gif.assert_awaited_once()

            store.next_tag_member.return_value = None
            send_text.reset_mock()
            brain.reply.return_value = "What's your favorite role?"
            posted = await scheduler._make_auto_post(
                datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
            )
            self.assertTrue(posted)
            self.assertEqual(send_text.await_args.args[0], "What's your favorite role?")
            self.assertEqual(brain.reply.await_count, 2)
            self.assertEqual(scheduler.app.send_gif.await_count, 1)

            send_text.reset_mock()
            brain.reply.return_value = None
            posted = await scheduler._make_auto_post(
                datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
            )
            self.assertFalse(posted)
            send_text.assert_not_awaited()

        asyncio.run(run())

    def test_automatic_topic_posts_are_sent_to_every_discovered_group(self):
        async def run():
            stores = {101: FakeStore(), 202: FakeStore()}
            stores[101].next_tag_member = AsyncMock(return_value=None)
            stores[101].recent_chat = AsyncMock(return_value=[])
            send_text = AsyncMock()
            scheduler = HangoutScheduler(
                SimpleNamespace(
                    store=stores[101],
                    instagram=SimpleNamespace(group_thread_ids=(101, 202)),
                    store_for_thread=lambda thread_id: stores[thread_id],
                    brain=SimpleNamespace(
                        reply=AsyncMock(return_value="What's your favorite role?")
                    ),
                    send_text=send_text,
                )
            )

            posted = await scheduler._make_auto_post(
                datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
            )

            self.assertTrue(posted)
            self.assertEqual(
                [call.kwargs["thread_id"] for call in send_text.await_args_list],
                [101, 202],
            )
            self.assertEqual(
                [call.args[0] for call in send_text.await_args_list],
                ["What's your favorite role?"] * 2,
            )

        asyncio.run(run())

    def test_automatic_greetings_and_gifs_are_sent_to_every_discovered_group(self):
        async def run():
            member = Member("1", "rafi", "Rafi")
            store = FakeStore()
            store.next_tag_member = AsyncMock(return_value=member)
            store.recent_chat = AsyncMock(return_value=[])
            send_text = AsyncMock()
            send_gif = AsyncMock()
            app = SimpleNamespace(
                store=store,
                instagram=SimpleNamespace(group_thread_ids=(101, 202)),
                store_for_thread=lambda thread_id: FakeStore(),
                brain=SimpleNamespace(
                    reply=AsyncMock(return_value="Good morning, squad!")
                ),
                klipy=SimpleNamespace(
                    find_new_gif=AsyncMock(
                        return_value=SimpleNamespace(
                            video_url="https://static.klipy.com/meme.mp4",
                            gif_id="gif-1",
                        )
                    )
                ),
                send_text=send_text,
                send_gif=send_gif,
            )
            scheduler = HangoutScheduler(app)

            with patch("bot.mobile_hangout.scheduler.random.random", return_value=0.1):
                posted = await scheduler._make_auto_post(
                    datetime(2026, 12, 14, 8, 0, tzinfo=DHAKA_TZ)
                )

            self.assertTrue(posted)
            self.assertEqual(
                [call.kwargs["thread_id"] for call in send_text.await_args_list],
                [101, 202],
            )
            self.assertEqual(
                [call.kwargs["thread_id"] for call in send_gif.await_args_list],
                [101, 202],
            )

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
                    await thread_store.create_squad(starts_at, "member-1")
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
                self.assertLessEqual(len(help_text), 1400)

                invalid_squad = GroupMessage(
                    "2", "member-1", "/squad tonight", "2026-01-01T00:01:00+00:00", False, False
                )
                await handler.handle(invalid_squad, "Rafi")
                self.assertIn("HH:MM", app.send_text.await_args.args[0])
                app.brain.reply.assert_not_awaited()

        asyncio.run(run())

    def test_ttt_and_hangman_commands_do_not_call_ai(self):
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
                messages = (
                    GroupMessage("1", "member-1", "/ttt", "2026-01-01T00:00:00+00:00", False, False),
                    GroupMessage("2", "member-1", "/move 5", "2026-01-01T00:00:01+00:00", False, False),
                    GroupMessage("3", "member-1", "/quit", "2026-01-01T00:00:02+00:00", False, False),
                    GroupMessage("4", "member-1", "/hangman", "2026-01-01T00:00:03+00:00", False, False),
                    GroupMessage("5", "member-1", "/g a", "2026-01-01T00:00:04+00:00", False, False),
                )
                for message in messages[:3]:
                    await handler.handle(message, "Rafi")
                with patch(
                    "bot.mobile_hangout.games.random.choice",
                    return_value={"name": "Miya", "roles": ["Marksman"], "lanes": ["Gold"]},
                ):
                    for message in messages[3:]:
                        await handler.handle(message, "Rafi")

                app.brain.reply.assert_not_awaited()
                self.assertEqual(app.send_text.await_count, len(messages))
                self.assertIn("🎯 Guess the hero", app.send_text.await_args.args[0])

        asyncio.run(run())

    def test_disclosure_is_not_retried_after_unknown_send_outcome(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                app = SimpleNamespace(
                    store=store,
                    store_for_thread=lambda thread_id: store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    send_text=AsyncMock(
                        side_effect=InstagramSendOutcomeUnknown("delivery unknown")
                    ),
                )
                handler = CommandHandler(app, thread_id=101)

                with self.assertRaises(InstagramSendOutcomeUnknown):
                    await handler._ensure_disclosure()
                await handler._ensure_disclosure()

                app.send_text.assert_awaited_once()
                self.assertEqual(await store.get_state("bot_disclosure_sent"), "unknown")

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
                self.assertIn(
                    "gif-1",
                    await app.store.recent_gif_ids("2000-01-01T00:00:00+00:00"),
                )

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

    def test_youtube_command_queues_search_and_selection_downloads_result(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                store = HangoutStore(Path(temp_dir) / "hangout.sqlite3")
                app = SimpleNamespace(
                    store=store,
                    settings=SimpleNamespace(heroes_file=HEROES_FILE),
                    instagram=SimpleNamespace(username="squad_bot"),
                    queue_youtube=Mock(),
                    queue_youtube_search=Mock(),
                    send_text=AsyncMock(),
                )
                handler = CommandHandler(app)
                search = GroupMessage(
                    "yt-search",
                    "member-1",
                    "/yt chill study music",
                    "2026-12-14T05:01:00+00:00",
                    False,
                    False,
                )

                await handler.handle(search, "Rafi")

                app.queue_youtube_search.assert_called_once_with(
                    "chill study music",
                    "member-1",
                    thread_id=None,
                )
                self.assertIn("Searching YouTube", app.send_text.await_args.args[0])

                await store.set_json_state(
                    "youtube_search_results:member-1",
                    [
                        {"title": "First", "url": "https://youtu.be/first"},
                        {"title": "Second", "url": "https://youtu.be/second"},
                    ],
                )
                choice = GroupMessage(
                    "yt-choice",
                    "member-1",
                    "/yt 2",
                    "2026-12-14T05:02:00+00:00",
                    False,
                    False,
                )

                await handler.handle(choice, "Rafi")

                app.queue_youtube.assert_called_once_with(
                    "https://youtu.be/second",
                    thread_id=None,
                )
                self.assertEqual(
                    await store.get_json_state("youtube_search_results:member-1", []),
                    [],
                )

        asyncio.run(run())

    def test_youtube_download_runs_in_a_worker_thread(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                service = YouTubeService(
                    self.make_settings(Path(temp_dir) / "session.json")
                )
                url = "https://youtu.be/clip"
                downloaded = Path(temp_dir) / "clip.mp4"
                app = SimpleNamespace(send_video=AsyncMock())

                async def run_in_thread(function, *args, **kwargs):
                    self.assertIs(function.__self__, service)
                    self.assertIs(function.__func__, YouTubeService._download_if_small)
                    self.assertEqual(args[0], url)
                    return downloaded

                to_thread = AsyncMock(side_effect=run_in_thread)

                with patch(
                    "bot.mobile_hangout.media.asyncio.to_thread",
                    new=to_thread,
                ):
                    await service.send_or_link(url, app)

                to_thread.assert_awaited_once()
                app.send_video.assert_awaited_once_with(downloaded)

        asyncio.run(run())

    def test_youtube_signin_verification_sends_original_link(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                service = YouTubeService(
                    self.make_settings(Path(temp_dir) / "session.json")
                )
                url = "https://youtu.be/clip"
                app = SimpleNamespace(
                    send_text=AsyncMock(),
                    send_video=AsyncMock(),
                )
                downloader = AsyncMock(
                    side_effect=DownloadError(
                        "Sign in to confirm you're not a bot"
                    )
                )

                with patch(
                    "bot.mobile_hangout.media.asyncio.to_thread",
                    new=downloader,
                ):
                    await service.send_or_link(url, app)

                reply = app.send_text.await_args.args[0]
                self.assertIn("requires sign-in verification", reply)
                self.assertIn(url, reply)
                app.send_video.assert_not_awaited()

        asyncio.run(run())

    def test_youtube_download_format_is_capped_at_480p(self):
        class CaptureYoutubeDL:
            options = None
            cookiefile_was_writable = False
            cookiefile_contents = None

            def __init__(self, options):
                CaptureYoutubeDL.options = options
                cookiefile = options.get("cookiefile")
                if cookiefile:
                    CaptureYoutubeDL.cookiefile_contents = Path(cookiefile).read_text(
                        encoding="utf-8"
                    )

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                cookiefile = CaptureYoutubeDL.options.get("cookiefile")
                if cookiefile:
                    Path(cookiefile).write_text("updated cookies", encoding="utf-8")
                    CaptureYoutubeDL.cookiefile_was_writable = True
                return False

            def extract_info(self, url, download):
                return {"duration": 301}

        with TemporaryDirectory() as temp_dir:
            cookie_file = Path(temp_dir) / "youtube_cookies.txt"
            cookie_file.write_text("test cookies", encoding="utf-8")
            service = YouTubeService(
                self.make_settings(
                    Path(temp_dir) / "session.json",
                    youtube_cookie_file=cookie_file,
                )
            )
            with patch("bot.mobile_hangout.media.YoutubeDL", CaptureYoutubeDL):
                self.assertIsNone(
                    service._download_if_small(
                        "https://youtu.be/clip",
                        Path(temp_dir),
                    )
                )
            self.assertEqual(cookie_file.read_text(encoding="utf-8"), "test cookies")

        self.assertIn("[height<=480]", CaptureYoutubeDL.options["format"])
        self.assertTrue(CaptureYoutubeDL.options["force_ipv4"])
        self.assertNotEqual(CaptureYoutubeDL.options["cookiefile"], str(cookie_file))
        self.assertEqual(CaptureYoutubeDL.cookiefile_contents, "test cookies")
        self.assertTrue(CaptureYoutubeDL.cookiefile_was_writable)
        self.assertIn(
            "bestvideo[ext=mp4][vcodec^=avc1][height<=480]+bestaudio[ext=m4a]",
            CaptureYoutubeDL.options["format"],
        )
        self.assertNotIn("[height<=720]", CaptureYoutubeDL.options["format"])

    def test_youtube_search_returns_only_public_video_results(self):
        class CaptureYoutubeDL:
            requested_url = None
            requested_download = None
            cookiefile_was_writable = False
            cookiefile_contents = None

            def __init__(self, options):
                CaptureYoutubeDL.options = options
                self.options = options
                cookiefile = options.get("cookiefile")
                if cookiefile:
                    CaptureYoutubeDL.cookiefile_contents = Path(cookiefile).read_text(
                        encoding="utf-8"
                    )

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                cookiefile = self.options.get("cookiefile")
                if cookiefile:
                    Path(cookiefile).write_text("updated cookies", encoding="utf-8")
                    CaptureYoutubeDL.cookiefile_was_writable = True
                return False

            def extract_info(self, url, download):
                CaptureYoutubeDL.requested_url = url
                CaptureYoutubeDL.requested_download = download
                return {
                    "entries": [
                        {"title": "Skip external", "url": "https://example.com/"},
                        *[
                            {
                                "title": f" Song {index} \n official video ",
                                "url": f"https://www.youtube.com/watch?v=song{index}",
                            }
                            for index in range(5)
                        ],
                    ]
                }

        async def run():
            with TemporaryDirectory() as temp_dir:
                cookie_file = Path(temp_dir) / "youtube_cookies.txt"
                cookie_file.write_text("test cookies", encoding="utf-8")
                service = YouTubeService(
                    self.make_settings(
                        Path(temp_dir) / "session.json",
                        youtube_cookie_file=cookie_file,
                    )
                )
                with patch("bot.mobile_hangout.media.YoutubeDL", CaptureYoutubeDL):
                    results = await service.search("study songs")
                    return results, cookie_file, cookie_file.read_text(encoding="utf-8")

        results, cookie_file, cookie_contents = asyncio.run(run())

        self.assertEqual(CaptureYoutubeDL.requested_url, "ytsearch4:study songs")
        self.assertFalse(CaptureYoutubeDL.requested_download)
        self.assertTrue(CaptureYoutubeDL.options["extract_flat"])
        self.assertNotEqual(CaptureYoutubeDL.options["cookiefile"], str(cookie_file))
        self.assertEqual(CaptureYoutubeDL.cookiefile_contents, "test cookies")
        self.assertTrue(CaptureYoutubeDL.cookiefile_was_writable)
        self.assertEqual(cookie_contents, "test cookies")
        self.assertEqual(len(results), 4)
        self.assertEqual(results[0]["title"], "Song 0 official video")
        self.assertTrue(
            all(
                YouTubeService._is_allowed_url(result["url"])
                for result in results
            )
        )

    def test_youtube_search_worker_sends_and_saves_choices(self):
        async def run():
            with TemporaryDirectory() as temp_dir:
                app = self.make_app(temp_dir)
                results = [
                    {"title": "First song", "url": "https://youtu.be/first"},
                    {"title": "Second song", "url": "https://youtu.be/second"},
                ]
                app.youtube.search = AsyncMock(return_value=results)
                app.send_text = AsyncMock()
                app.queue_youtube_search("song", "member-1")

                worker = asyncio.create_task(app._youtube_send_worker())
                try:
                    await app._youtube_queue.join()
                finally:
                    worker.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await worker

                self.assertEqual(
                    await app.store.get_json_state(
                        "youtube_search_results:member-1",
                        [],
                    ),
                    results,
                )
                sent_text = app.send_text.await_args.args[0]
                self.assertIn("1. First song", sent_text)
                self.assertIn("2. Second song", sent_text)
                self.assertIn("/yt 1-4", sent_text)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
