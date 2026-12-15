import asyncio
import json
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncGenerator, Iterable, TypedDict

from .database import Database, DatabaseConnection
from .models import Member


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
                    CREATE TABLE IF NOT EXISTS memories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        text TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS game_points (
                        user_id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        hangman_points INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
            self._initialized = True

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[DatabaseConnection, None]:
        await self.initialize()
        async with self.database.connection() as connection:
            yield connection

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

    async def remember(self, text: str) -> bool:
        async with self._connection() as connection:
            cursor = await connection.execute(
                "INSERT INTO memories(text, created_at) VALUES(?, ?) "
                "ON CONFLICT DO NOTHING",
                (text, datetime.now(timezone.utc).isoformat()),
            )
        return cursor.rowcount == 1

    async def forget(self, text: str) -> bool:
        async with self._connection() as connection:
            cursor = await connection.execute(
                "DELETE FROM memories WHERE lower(text) = lower(?)",
                (text,),
            )
        return cursor.rowcount == 1

    async def memories(self) -> list[str]:
        async with self._connection() as connection:
            cursor = await connection.execute(
                "SELECT text FROM memories ORDER BY id"
            )
            rows = await cursor.fetchall()
        return [row["text"] for row in rows]
