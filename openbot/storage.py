"""Persistent conversation storage (SQLite)."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages (chat_id, id);

            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                provider TEXT,
                model TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    # -- messages ------------------------------------------------------
    def add_message(self, chat_id: int, message: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (chat_id, payload, created_at) VALUES (?, ?, ?)",
                (int(chat_id), json.dumps(message, ensure_ascii=False), _now()),
            )
            self._conn.commit()

    def add_messages(self, chat_id: int, messages: list[dict[str, Any]]) -> None:
        if not messages:
            return
        stamp = _now()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO messages (chat_id, payload, created_at) VALUES (?, ?, ?)",
                [
                    (int(chat_id), json.dumps(m, ensure_ascii=False), stamp)
                    for m in messages
                ],
            )
            self._conn.commit()

    def get_messages(
        self, chat_id: int, limit: int = 40, max_chars: int = 120_000
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM messages WHERE chat_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (int(chat_id), int(limit)),
            ).fetchall()
        messages = [json.loads(row["payload"]) for row in reversed(rows)]
        return _trim_chars(messages, max_chars)

    def count_messages(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        return int(row["n"])

    def clear_messages(self, chat_id: int) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM messages WHERE chat_id = ?", (int(chat_id),)
            )
            self._conn.commit()
        return cur.rowcount

    def last_message(self, chat_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM messages WHERE chat_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (int(chat_id),),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def export(self, chat_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload, created_at FROM messages WHERE chat_id = ? "
                "ORDER BY id ASC",
                (int(chat_id),),
            ).fetchall()
        return [
            {"created_at": row["created_at"], **json.loads(row["payload"])}
            for row in rows
        ]

    # -- per-chat preferences -----------------------------------------
    def get_chat(self, chat_id: int) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT provider, model FROM chats WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        return {"provider": row["provider"], "model": row["model"]} if row else {
            "provider": None,
            "model": None,
        }

    def set_chat(
        self, chat_id: int, *, provider: str | None = None, model: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO chats (chat_id, provider, model, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET "
                "  provider = COALESCE(excluded.provider, chats.provider), "
                "  model = COALESCE(excluded.model, chats.model), "
                "  updated_at = excluded.updated_at",
                (int(chat_id), provider, model, _now()),
            )
            self._conn.commit()

    def reset_chat(self, chat_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM chats WHERE chat_id = ?", (int(chat_id),))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _trim_chars(messages: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """Drop the oldest messages until the transcript fits the character budget."""
    total = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    while total > max_chars and len(messages) > 4:
        total -= len(json.dumps(messages[0], ensure_ascii=False))
        messages.pop(0)
    return messages
