import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Generator, Iterable, TypedDict

from .database import Database, DatabaseConnection
from .models import Member


class _PlayerStats(TypedDict):
    user_id: str
    username: str
    wins: int
    losses: int
    mvps: int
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
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS members (
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    text TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    is_bot INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_sent_at_idx ON messages(sent_at);
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS matches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK(outcome IN ('win', 'lose')),
                    mvp_user_id TEXT,
                    mvp_username TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS squad_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    starts_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS squad_members (
                    squad_id INTEGER NOT NULL REFERENCES squad_events(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    role TEXT NOT NULL,
                    PRIMARY KEY (squad_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS roast_preferences (
                    user_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gif_history (
                    gif_id TEXT PRIMARY KEY,
                    used_at TEXT NOT NULL
                );
                """
            )

    @contextmanager
    def _connection(self) -> Generator[DatabaseConnection, None, None]:
        with self.database.connection() as connection:
            yield connection

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._connection() as connection:
            row = connection.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO state(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_json_state(self, key: str, default: object) -> object:
        value = self.get_state(key)
        return default if value is None else json.loads(value)

    def set_json_state(self, key: str, value: object) -> None:
        self.set_state(key, json.dumps(value, ensure_ascii=False))

    def update_members(self, members: Iterable[Member], bot_user_id: str) -> dict[str, list[str]]:
        now = datetime.now(timezone.utc).isoformat()
        roster = [member for member in members if member.user_id != bot_user_id]
        previous = {member.user_id: member for member in self.active_members()}
        current = {member.user_id: member for member in roster}
        changes = {
            "joined": sorted(current.keys() - previous.keys()),
            "left": sorted(previous.keys() - current.keys()),
            "renamed": sorted(
                user_id
                for user_id in current.keys() & previous.keys()
                if current[user_id].username != previous[user_id].username
            ),
        }
        with self._connection() as connection:
            connection.execute("UPDATE members SET active = 0")
            for member in roster:
                connection.execute(
                    """
                    INSERT INTO members(user_id, username, full_name, active, first_seen, last_seen)
                    VALUES(?, ?, ?, 1, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        full_name = excluded.full_name,
                        active = 1,
                        last_seen = excluded.last_seen
                    """,
                    (member.user_id, member.username, member.full_name, now, now),
                )
        return changes

    def active_members(self) -> list[Member]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT user_id, username, full_name FROM members WHERE active = 1 ORDER BY user_id"
            ).fetchall()
        return [Member(row["user_id"], row["username"], row["full_name"]) for row in rows]

    def next_tag_member(self) -> Member | None:
        members = self.active_members()
        if not members:
            return None
        previous = self.get_state("last_tagged_user_id", "") or ""
        next_member = next((member for member in members if member.user_id > previous), members[0])
        self.set_state("last_tagged_user_id", next_member.user_id)
        return next_member

    def save_message(
        self,
        message_id: str,
        user_id: str,
        username: str,
        text: str,
        sent_at: str,
        is_bot: bool,
    ) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO messages(message_id, user_id, username, text, sent_at, is_bot)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (message_id, user_id, username, text, sent_at, int(is_bot)),
            )
        return cursor.rowcount == 1

    def save_messages(
        self,
        messages: Iterable[tuple[str, str, str, str, str, bool]],
    ) -> set[str]:
        new_ids = set()
        with self._connection() as connection:
            for message_id, user_id, username, text, sent_at, is_bot in messages:
                cursor = connection.execute(
                    """
                    INSERT INTO messages(message_id, user_id, username, text, sent_at, is_bot)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (message_id, user_id, username, text, sent_at, int(is_bot)),
                )
                if cursor.rowcount == 1:
                    new_ids.add(message_id)
        return new_ids

    def recent_chat(
        self,
        limit: int = 12,
        before: str | None = None,
    ) -> list[tuple[str, str]]:
        with self._connection() as connection:
            order_by = (
                "sent_at DESC, message_id DESC"
                if self.database.is_postgres
                else "sent_at DESC, rowid DESC"
            )
            if before is None:
                rows = connection.execute(
                    "SELECT username, text FROM messages "
                    f"ORDER BY {order_by} LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT username, text FROM messages WHERE sent_at < ? "
                    f"ORDER BY {order_by} LIMIT ?",
                    (before, limit),
                ).fetchall()
        return [(row["username"], row["text"]) for row in reversed(rows)]

    def recent_gif_ids(self, since: str) -> set[str]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT gif_id FROM gif_history WHERE used_at >= ?", (since,)
            ).fetchall()
        return {row["gif_id"] for row in rows}

    def record_gif(self, gif_id: str, used_at: str) -> None:
        cutoff = (datetime.fromisoformat(used_at) - timedelta(days=7)).isoformat()
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO gif_history(gif_id, used_at) VALUES(?, ?) "
                "ON CONFLICT(gif_id) DO UPDATE SET used_at = excluded.used_at",
                (gif_id, used_at),
            )
            connection.execute("DELETE FROM gif_history WHERE used_at < ?", (cutoff,))

    def create_squad(self, starts_at: str, created_by: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            query = "INSERT INTO squad_events(starts_at, created_by, created_at) VALUES(?, ?, ?)"
            if self.database.is_postgres:
                row = connection.execute(
                    query + " RETURNING id",
                    (starts_at, created_by, now),
                ).fetchone()
                if row is None:
                    raise RuntimeError("Postgres did not return the new squad event ID.")
                return int(row["id"])
            cursor = connection.execute(query, (starts_at, created_by, now))
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return the new squad event ID.")
            return cursor.lastrowid

    def latest_squad(self) -> dict[str, object] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, starts_at, created_by FROM squad_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def join_squad(self, squad_id: int, user_id: str, username: str, role: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO squad_members(squad_id, user_id, username, role) "
                "VALUES(?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (squad_id, user_id, username, role),
            )
        return cursor.rowcount == 1

    def squad_members(self, squad_id: int) -> list[tuple[str, str, str]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT username, role, user_id FROM squad_members "
                "WHERE squad_id = ? ORDER BY user_id",
                (squad_id,),
            ).fetchall()
        return [(row["username"], row["role"], row["user_id"]) for row in rows]

    def record_match(
        self,
        user_id: str,
        username: str,
        outcome: str,
        mvp_user_id: str | None = None,
        mvp_username: str | None = None,
    ) -> None:
        if outcome not in {"win", "lose"}:
            raise ValueError("Match outcome must be win or lose.")
        with self._connection() as connection:
            connection.execute(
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

    def match_stats(self) -> list[dict[str, object]]:
        now = datetime.now(timezone.utc)
        week_start = now - timedelta(days=7)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT user_id, username, outcome, mvp_user_id, mvp_username, created_at "
                "FROM matches ORDER BY created_at DESC, id DESC"
            ).fetchall()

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
                mvp = player_for(row["mvp_user_id"], row["mvp_username"] or row["mvp_user_id"])
                mvp["username"] = row["mvp_username"] or mvp["username"]
                mvp["mvps"] += 1
                if created_at >= week_start:
                    mvp["weekly_mvps"] += 1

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
                player["username"].lower(),
            ),
        )
        return [dict(player) for player in ordered]

    def set_roast_enabled(self, user_id: str, enabled: bool) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO roast_preferences(user_id, enabled) VALUES(?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET enabled = excluded.enabled",
                (user_id, int(enabled)),
            )

    def roast_enabled(self, user_id: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT enabled FROM roast_preferences WHERE user_id = ?", (user_id,)
            ).fetchone()
        return bool(row and row["enabled"])

    def remember(self, text: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO memories(text, created_at) VALUES(?, ?) "
                "ON CONFLICT DO NOTHING",
                (text, datetime.now(timezone.utc).isoformat()),
            )
        return cursor.rowcount == 1

    def forget(self, text: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM memories WHERE lower(text) = lower(?)", (text,)
            )
        return cursor.rowcount == 1

    def memories(self) -> list[str]:
        with self._connection() as connection:
            rows = connection.execute("SELECT text FROM memories ORDER BY id").fetchall()
        return [row["text"] for row in rows]
