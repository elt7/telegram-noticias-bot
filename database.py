"""Persistência SQLite (aiosqlite): feeds, artigos enviados e configurações por chat."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import aiosqlite

DB_PATH = os.getenv("DATABASE_PATH", os.path.join(os.path.dirname(__file__), "bot.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(chat_id, url)
);
CREATE TABLE IF NOT EXISTS sent_articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    UNIQUE(chat_id, url)
);
CREATE TABLE IF NOT EXISTS settings (
    chat_id INTEGER PRIMARY KEY,
    schedule_time TEXT,
    filters TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def add_feed(chat_id: int, url: str, title: str) -> int | None:
    """Retorna o id do feed, ou None se já existia para este chat."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO feeds (chat_id, url, title, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, url, title, _now()),
        )
        await db.commit()
        return cur.lastrowid if cur.rowcount else None


async def list_feeds(chat_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, url, title FROM feeds WHERE chat_id = ? ORDER BY id", (chat_id,)
        )
        return [dict(r) for r in await cur.fetchall()]


async def remove_feed(chat_id: int, feed_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM feeds WHERE chat_id = ? AND id = ?", (chat_id, feed_id)
        )
        await db.commit()
        return cur.rowcount > 0


async def already_sent(chat_id: int, urls: list[str]) -> set[str]:
    if not urls:
        return set()
    marks = ",".join("?" * len(urls))
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"SELECT url FROM sent_articles WHERE chat_id = ? AND url IN ({marks})",
            (chat_id, *urls),
        )
        return {r[0] for r in await cur.fetchall()}


async def mark_sent(chat_id: int, urls: list[str]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executemany(
            "INSERT OR IGNORE INTO sent_articles (chat_id, url, sent_at) VALUES (?, ?, ?)",
            [(chat_id, u, _now()) for u in urls],
        )
        await db.commit()


async def get_settings(chat_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM settings WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
    if row is None:
        return {"chat_id": chat_id, "schedule_time": None, "filters": []}
    data = dict(row)
    try:
        data["filters"] = json.loads(data.get("filters") or "[]")
    except json.JSONDecodeError:
        data["filters"] = []
    return data


async def save_settings(chat_id: int, schedule_time: str | None, filters: list[str]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO settings (chat_id, schedule_time, filters, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   schedule_time = excluded.schedule_time,
                   filters = excluded.filters,
                   updated_at = excluded.updated_at""",
            (chat_id, schedule_time, json.dumps(filters, ensure_ascii=False), _now()),
        )
        await db.commit()


async def all_schedules() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT chat_id, schedule_time FROM settings WHERE schedule_time IS NOT NULL"
        )
        return [dict(r) for r in await cur.fetchall()]
