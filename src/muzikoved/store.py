"""База сервиса: альбомы в обработке, события, правила и ручные правки.

Данные о самих файлах библиотеки здесь не хранятся, они в базе beets.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    signature TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    code TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    work TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '[]',
    choice TEXT NOT NULL DEFAULT '{}',
    lidarr TEXT NOT NULL DEFAULT '{}',
    album_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER,
    created TEXT NOT NULL,
    type TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS downloads (
    download_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    data TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',
    missing_since REAL NOT NULL DEFAULT 0,
    signature TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS genre_rules (source TEXT PRIMARY KEY, target TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS base (
    owner TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (owner, field)
);
CREATE TABLE IF NOT EXISTS overrides (
    owner TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (owner, field)
);
"""

_JSON = {"candidates", "choice", "lidarr", "data"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not os.access(path.parent, os.W_OK):
            raise PermissionError(f"нет прав на запись в папку данных {path.parent}")
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            yield self._db

    def _rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, args)]
        for row in rows:
            for key in _JSON & row.keys():
                row[key] = json.loads(row[key])
        return rows

    @staticmethod
    def _dump(values: dict[str, Any]) -> dict[str, Any]:
        return {
            k: json.dumps(v, ensure_ascii=False) if k in _JSON else v for k, v in values.items()
        }

    # Альбомы в обработке

    def add_job(self, source: str, signature: str = "", lidarr: dict | None = None) -> int:
        with self._tx() as db:
            return db.execute(
                "INSERT INTO jobs (source, signature, lidarr, created, updated) VALUES (?,?,?,?,?)",
                (source, signature, json.dumps(lidarr or {}, ensure_ascii=False), now(), now()),
            ).lastrowid

    def job(self, job_id: int) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM jobs WHERE id=?", (job_id,))
        return rows[0] if rows else None

    def jobs(self, *statuses: str) -> list[dict[str, Any]]:
        if not statuses:
            return self._rows("SELECT * FROM jobs ORDER BY id")
        marks = ",".join("?" * len(statuses))
        return self._rows(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY id", statuses)

    def update_job(self, job_id: int, **values: Any) -> None:
        values = self._dump(values | {"updated": now()})
        sets = ",".join(f"{k}=?" for k in values)
        with self._tx() as db:
            db.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*values.values(), job_id))

    def claim_job(self, job_id: int) -> bool:
        """Взять альбом в работу. ``False`` — его уже обрабатывает другой процесс."""
        with self._tx() as db:
            cursor = db.execute(
                "UPDATE jobs SET status='processing', updated=? WHERE id=? AND status='queued'",
                (now(), job_id),
            )
            return cursor.rowcount == 1

    def known_source(self, source: str, signature: str) -> bool:
        return bool(
            self._rows("SELECT id FROM jobs WHERE source=? AND signature=?", (source, signature))
        )

    # События

    def event(self, type_: str, message: str, job_id: int | None = None) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO events (job_id, created, type, message) VALUES (?,?,?,?)",
                (job_id, now(), type_, message),
            )

    def events(self, limit: int = 50, job_id: int | None = None) -> list[dict[str, Any]]:
        where, args = ("WHERE job_id=?", (job_id,)) if job_id else ("", ())
        return self._rows(f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (*args, limit))

    # Загрузки Lidarr

    def add_download(self, download_id: str, title: str, data: dict) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR IGNORE INTO downloads (download_id, title, data, created)"
                " VALUES (?,?,?,?)",
                (download_id, title, json.dumps(data, ensure_ascii=False), now()),
            )

    def waiting_downloads(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM downloads WHERE status='waiting' ORDER BY created")

    def update_download(self, download_id: str, **values: Any) -> None:
        values = self._dump(values)
        sets = ",".join(f"{k}=?" for k in values)
        with self._tx() as db:
            db.execute(
                f"UPDATE downloads SET {sets} WHERE download_id=?", (*values.values(), download_id)
            )

    # Слои метаданных

    def fields(self, table: str, owner: str) -> dict[str, Any]:
        rows = self._rows(f"SELECT field, value FROM {table} WHERE owner=?", (owner,))
        return {r["field"]: json.loads(r["value"]) for r in rows}

    def set_field(self, table: str, owner: str, field: str, value: Any) -> None:
        with self._tx() as db:
            db.execute(
                f"INSERT OR REPLACE INTO {table} (owner, field, value) VALUES (?,?,?)",
                (owner, field, json.dumps(value, ensure_ascii=False)),
            )

    def delete_field(self, table: str, owner: str, field: str) -> None:
        with self._tx() as db:
            db.execute(f"DELETE FROM {table} WHERE owner=? AND field=?", (owner, field))

    def genre_rules(self) -> dict[str, str]:
        return {r["source"]: r["target"] for r in self._rows("SELECT * FROM genre_rules")}

    def set_genre_rule(self, source: str, target: str) -> None:
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO genre_rules VALUES (?,?)", (source, target))
