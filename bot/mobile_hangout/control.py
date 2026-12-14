import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator


class ControlQueue:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS control_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'sending', 'sent', 'failed')),
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    error TEXT
                )
                """
            )

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, text: str) -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO control_outbox(text, created_at) VALUES (?, ?)",
                (text, datetime.now(timezone.utc).isoformat()),
            )
            return int(cursor.lastrowid)

    def claim_next(self) -> tuple[int, str] | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT id, text FROM control_outbox "
                "WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            updated = connection.execute(
                "UPDATE control_outbox SET status = 'sending' "
                "WHERE id = ? AND status = 'pending'",
                (row["id"],),
            )
            if updated.rowcount != 1:
                return None
            return int(row["id"]), str(row["text"])

    def recover_interrupted(self) -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE control_outbox SET status = 'failed', "
                "error = 'Bot stopped before confirming delivery; status is unknown. Retry may duplicate.' "
                "WHERE status = 'sending'"
            )
            return cursor.rowcount

    def retry(self, message_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE control_outbox SET status = 'pending', error = NULL "
                "WHERE id = ? AND status = 'failed'",
                (message_id,),
            )
            return cursor.rowcount == 1

    def mark_sent(self, message_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE control_outbox SET status = 'sent', sent_at = ?, error = NULL "
                "WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), message_id),
            )

    def mark_failed(self, message_id: int, error: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE control_outbox SET status = 'failed', error = ? WHERE id = ?",
                (error[:300], message_id),
            )

    def recent(self, limit: int = 10) -> list[dict[str, object]]:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT id, text, status, created_at, sent_at, error "
                "FROM control_outbox ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 50)),),
            ).fetchall()
        return [dict(row) for row in rows]
