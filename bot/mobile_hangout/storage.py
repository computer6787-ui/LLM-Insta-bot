import asyncio
import json
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncGenerator, Iterable, TypedDict

from .database import Database, DatabaseConnection
from .models import Member


_MEMORY_SEARCH_STOP_WORDS = {
    "about", "ache", "are", "ase", "did", "do", "does", "er", "for", "i",
    "inside", "is", "it", "ki", "me", "mone", "my", "our", "recall",
    "remember", "remind", "said", "save", "saved", "say", "tell", "the",
    "that", "this", "to", "we", "what", "when", "where", "who", "why", "you",
}
_MEMORY_SEARCH_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


class _PlayerStats(TypedDict):
    user_id: str
    username: str
    wins: int
    losses: int
    mvps: int
    hangman_points: int
    weekly_wins: int
    weekly_mvps: int
    streak: str
    _streak_open: bool
    _streak_count: int
    _streak_outcome: str


class HangoutStore:
    def __init__(
        self,
        path: Path,
        database_url: str = "",
        schema: str = "public",
    ):
        self.path = Path(path)
        self.database = Database(self.path, database_url, schema)
        self._initialize_lock = asyncio.Lock()
        self.game_lock = asyncio.Lock()
        self._initialized = False
        self._state: dict[str, str] = {}
        self._members: dict[str, Member] = {}
        self._messages: OrderedDict[str, tuple[str, str, str, str, str, bool]] = OrderedDict()
        self._squads: list[dict[str, object]] = []
        self._squad_members: dict[int, OrderedDict[str, tuple[str, str, str]]] = {}
        self._next_squad_id = 1
        self._roast_preferences: dict[str, bool] = {}
        self._gif_history: dict[str, str] = {}

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            async with self.database.connection() as connection:
                await connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS matches (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        username TEXT NOT NULL,
                        outcome TEXT NOT NULL CHECK(outcome IN ('win', 'lose')),
                        mvp_user_id TEXT,
                        mvp_username TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS memory_containers (
                        user_id TEXT PRIMARY KEY,
                        notes TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS memory_migrations (
                        migration TEXT PRIMARY KEY
                    );
                    CREATE TABLE IF NOT EXISTS game_points (
                        user_id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        hangman_points INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                await self._migrate_memory_containers(connection)
            self._initialized = True

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[DatabaseConnection, None]:
        await self.initialize()
        async with self.database.connection() as connection:
            yield connection

    async def _migrate_memory_containers(
        self,
        connection: DatabaseConnection,
    ) -> None:
        migration = "user_memory_containers_v1"
        cursor = await connection.execute(
            "SELECT migration FROM memory_migrations WHERE migration = ?",
            (migration,),
        )
        if await cursor.fetchone():
            return

        if self.database.is_postgres:
            cursor = await connection.execute(
                "SELECT to_regclass('memories') AS memories, "
                "to_regclass('memory_owners') AS owners"
            )
            tables = await cursor.fetchone()
            has_legacy_owners = bool(tables["memories"] and tables["owners"])
        else:
            cursor = await connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('memories', 'memory_owners')"
            )
            tables = {row["name"] for row in await cursor.fetchall()}
            has_legacy_owners = {"memories", "memory_owners"} <= tables

        if has_legacy_owners:
            cursor = await connection.execute(
                "SELECT memory_owners.user_id, memories.text "
                "FROM memory_owners "
                "JOIN memories ON memories.id = memory_owners.memory_id "
                "ORDER BY memories.id"
            )
            notes_by_user: dict[str, list[str]] = {}
            for row in await cursor.fetchall():
                notes_by_user.setdefault(row["user_id"], []).append(row["text"])

            for user_id, old_notes in notes_by_user.items():
                notes = await self._load_memory_container(
                    connection,
                    user_id,
                    create=True,
                    lock=True,
                )
                if notes is None:
                    raise RuntimeError("Memory container could not be loaded.")
                changed = False
                for note in old_notes:
                    if note not in notes:
                        notes.append(note)
                        changed = True
                if changed:
                    await self._save_memory_container(connection, user_id, notes)

        await connection.execute(
            "INSERT INTO memory_migrations(migration) VALUES(?) "
            "ON CONFLICT DO NOTHING",
            (migration,),
        )

    async def _load_memory_container(
        self,
        connection: DatabaseConnection,
        user_id: str,
        *,
        create: bool = False,
        lock: bool = False,
    ) -> list[str] | None:
        if create:
            await connection.execute(
                "INSERT INTO memory_containers(user_id, notes) VALUES(?, '[]') "
                "ON CONFLICT DO NOTHING",
                (user_id,),
            )
        query = "SELECT notes FROM memory_containers WHERE user_id = ?"
        if lock and self.database.is_postgres:
            query += " FOR UPDATE"
        cursor = await connection.execute(query, (user_id,))
        row = await cursor.fetchone()
        return None if row is None else json.loads(row["notes"])

    async def _save_memory_container(
        self,
        connection: DatabaseConnection,
        user_id: str,
        notes: list[str],
    ) -> None:
        await connection.execute(
            "UPDATE memory_containers SET notes = ? WHERE user_id = ?",
            (json.dumps(notes, ensure_ascii=False), user_id),
        )

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        return self._state.get(key, default)

    async def set_state(self, key: str, value: str) -> None:
        self._state[key] = value

    async def get_json_state(self, key: str, default: object) -> object:
        value = await self.get_state(key)
        return default if value is None else json.loads(value)

    async def set_json_state(self, key: str, value: object) -> None:
        await self.set_state(key, json.dumps(value, ensure_ascii=False))

    async def update_members(
        self,
        members: Iterable[Member],
        bot_user_id: str,
    ) -> dict[str, list[str]]:
        current = {
            member.user_id: member
            for member in members
            if member.user_id != bot_user_id
        }
        changes = {
            "joined": sorted(current.keys() - self._members.keys()),
            "left": sorted(self._members.keys() - current.keys()),
            "renamed": sorted(
                user_id
                for user_id in current.keys() & self._members.keys()
                if current[user_id].username != self._members[user_id].username
            ),
        }
        self._members = current
        return changes

    async def active_members(self) -> list[Member]:
        return [self._members[key] for key in sorted(self._members)]

    async def next_tag_member(self) -> Member | None:
        members = await self.active_members()
        if not members:
            return None
        previous = await self.get_state("last_tagged_user_id", "") or ""
        next_member = next(
            (member for member in members if member.user_id > previous),
            members[0],
        )
        await self.set_state("last_tagged_user_id", next_member.user_id)
        return next_member

    async def save_message(
        self,
        message_id: str,
        user_id: str,
        username: str,
        text: str,
        sent_at: str,
        is_bot: bool,
    ) -> bool:
        return bool(
            await self.save_messages(
                [(message_id, user_id, username, text, sent_at, is_bot)]
            )
        )

    async def save_messages(
        self,
        messages: Iterable[tuple[str, str, str, str, str, bool]],
    ) -> set[str]:
        new_ids: set[str] = set()
        for record in messages:
            message_id = record[0]
            if message_id in self._messages:
                continue
            self._messages[message_id] = record
            new_ids.add(message_id)
        while len(self._messages) > 500:
            self._messages.popitem(last=False)
        return new_ids

    async def recent_chat(
        self,
        limit: int = 12,
        before: str | None = None,
    ) -> list[tuple[str, str]]:
        messages = sorted(self._messages.values(), key=lambda item: (item[4], item[0]))
        if before is not None:
            messages = [message for message in messages if message[4] < before]
        return [
            (message[2], message[3])
            for message in messages[-max(0, limit):]
        ]

    async def recent_gif_ids(self, since: str) -> set[str]:
        return {
            gif_id
            for gif_id, used_at in self._gif_history.items()
            if used_at >= since
        }

    async def record_gif(self, gif_id: str, used_at: str) -> None:
        cutoff = (datetime.fromisoformat(used_at) - timedelta(days=7)).isoformat()
        self._gif_history = {
            item_id: item_time
            for item_id, item_time in self._gif_history.items()
            if item_time >= cutoff
        }
        self._gif_history[gif_id] = used_at

    async def create_squad(self, starts_at: str, created_by: str) -> int:
        squad_id = self._next_squad_id
        self._next_squad_id += 1
        self._squads.append(
            {
                "id": squad_id,
                "starts_at": starts_at,
                "created_by": created_by,
            }
        )
        self._squad_members[squad_id] = OrderedDict()
        return squad_id

    async def latest_squad(self) -> dict[str, object] | None:
        return dict(self._squads[-1]) if self._squads else None

    async def join_squad(
        self,
        squad_id: int,
        user_id: str,
        username: str,
        role: str,
    ) -> bool:
        participants = self._squad_members.get(squad_id)
        if participants is None or user_id in participants:
            return False
        participants[user_id] = (username, role, user_id)
        return True

    async def squad_members(self, squad_id: int) -> list[tuple[str, str, str]]:
        participants = self._squad_members.get(squad_id, {})
        return [participants[key] for key in sorted(participants)]

    async def record_match(
        self,
        user_id: str,
        username: str,
        outcome: str,
        mvp_user_id: str | None = None,
        mvp_username: str | None = None,
    ) -> None:
        if outcome not in {"win", "lose"}:
            raise ValueError("Match outcome must be win or lose.")
        async with self._connection() as connection:
            await connection.execute(
                "INSERT INTO matches(user_id, username, outcome, mvp_user_id, mvp_username, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    username,
                    outcome,
                    mvp_user_id,
                    mvp_username,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    async def award_hangman_point(self, user_id: str, username: str) -> None:
        async with self._connection() as connection:
            await connection.execute(
                "INSERT INTO game_points(user_id, username, hangman_points) "
                "VALUES(?, ?, 1) ON CONFLICT(user_id) DO UPDATE SET "
                "username = excluded.username, "
                "hangman_points = game_points.hangman_points + 1",
                (user_id, username),
            )

    async def match_stats(self) -> list[dict[str, object]]:
        now = datetime.now(timezone.utc)
        week_start = now - timedelta(days=7)
        async with self._connection() as connection:
            cursor = await connection.execute(
                "SELECT user_id, username, outcome, mvp_user_id, mvp_username, created_at "
                "FROM matches ORDER BY created_at DESC, id DESC"
            )
            rows = await cursor.fetchall()
            cursor = await connection.execute(
                "SELECT user_id, username, hangman_points FROM game_points"
            )
            point_rows = await cursor.fetchall()

        totals: dict[str, _PlayerStats] = {}

        def player_for(user_id: str, username: str) -> _PlayerStats:
            return totals.setdefault(
                user_id,
                {
                    "user_id": user_id,
                    "username": username,
                    "wins": 0,
                    "losses": 0,
                    "mvps": 0,
                    "hangman_points": 0,
                    "weekly_wins": 0,
                    "weekly_mvps": 0,
                    "streak": "",
                    "_streak_open": True,
                    "_streak_count": 0,
                    "_streak_outcome": "",
                },
            )

        for row in rows:
            user_id = row["user_id"]
            player = player_for(user_id, row["username"])
            player["username"] = row["username"]
            player["wins" if row["outcome"] == "win" else "losses"] += 1
            created_at = datetime.fromisoformat(row["created_at"])
            if created_at >= week_start and row["outcome"] == "win":
                player["weekly_wins"] += 1

            if player["_streak_open"]:
                if player["_streak_count"] == 0:
                    player["_streak_outcome"] = row["outcome"]
                if row["outcome"] == player["_streak_outcome"]:
                    player["_streak_count"] += 1
                else:
                    player["_streak_open"] = False

            if row["mvp_user_id"]:
                mvp = player_for(
                    row["mvp_user_id"],
                    row["mvp_username"] or row["mvp_user_id"],
                )
                mvp["username"] = row["mvp_username"] or mvp["username"]
                mvp["mvps"] += 1
                if created_at >= week_start:
                    mvp["weekly_mvps"] += 1

        for row in point_rows:
            player = player_for(row["user_id"], row["username"])
            player["username"] = row["username"]
            player["hangman_points"] = row["hangman_points"]

        for player in totals.values():
            count = player["_streak_count"]
            outcome = player["_streak_outcome"]
            player.pop("_streak_open")
            player.pop("_streak_count")
            player.pop("_streak_outcome")
            player["streak"] = f"{'W' if outcome == 'win' else 'L'}{count}" if count else "-"
        ordered = sorted(
            totals.values(),
            key=lambda player: (
                -player["wins"],
                -player["mvps"],
                -player["hangman_points"],
                player["username"].lower(),
            ),
        )
        return [dict(player) for player in ordered]

    async def set_roast_enabled(self, user_id: str, enabled: bool) -> None:
        self._roast_preferences[user_id] = enabled

    async def roast_enabled(self, user_id: str) -> bool:
        return self._roast_preferences.get(user_id, False)

    async def remember(self, text: str, user_id: str) -> bool:
        async with self._connection() as connection:
            notes = await self._load_memory_container(
                connection,
                user_id,
                create=True,
                lock=True,
            )
            if notes is None:
                raise RuntimeError("Memory container could not be loaded.")
            if text in notes:
                return False
            notes.append(text)
            await self._save_memory_container(connection, user_id, notes)
        return True

    async def forget(self, text: str, user_id: str) -> bool:
        async with self._connection() as connection:
            notes = await self._load_memory_container(
                connection,
                user_id,
                create=True,
                lock=True,
            )
            if notes is None:
                raise RuntimeError("Memory container could not be loaded.")
            remaining = [note for note in notes if note.casefold() != text.casefold()]
            if len(remaining) == len(notes):
                return False
            await self._save_memory_container(connection, user_id, remaining)
        return True

    async def memories(self, user_id: str) -> list[str]:
        async with self._connection() as connection:
            notes = await self._load_memory_container(connection, user_id)
        return notes or []

    async def search_memories(self, query: str, user_id: str) -> list[str]:
        terms = list(
            dict.fromkeys(
                term
                for term in _MEMORY_SEARCH_TOKEN.findall(query.casefold())
                if (len(term) > 1 or term.isdigit())
                and term not in _MEMORY_SEARCH_STOP_WORDS
            )
        )[:8]
        async with self._connection() as connection:
            notes = await self._load_memory_container(connection, user_id)
        if not notes:
            return []
        if not terms:
            return list(reversed(notes[-5:]))

        ranked = [
            (
                sum(term in note.casefold() for term in terms),
                index,
                note,
            )
            for index, note in enumerate(notes)
        ]
        ranked = [item for item in ranked if item[0] > 0]
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [note for _, _, note in ranked[:5]]
