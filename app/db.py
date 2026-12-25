"""SQLite persistence layer.

Canonical books/content are shared across users; each user has a membership
row (entitlement, per-user removal state, sync sequence) and isolated reading
state.

All sync-visible mutations allocate a sequence number from ``meta.change_seq``
inside the same write transaction.  Sync reads see a consistent snapshot.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = "2"

META_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    kobo_token    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_type  TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    ip          TEXT,
    user_agent  TEXT,
    detail      TEXT
);

CREATE INDEX IF NOT EXISTS idx_sync_events_user ON sync_events(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_sync_events_time ON sync_events(occurred_at);
"""

BOOKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS books (
    id                   TEXT PRIMARY KEY,
    source_url           TEXT NOT NULL UNIQUE,
    title                TEXT NOT NULL,
    author               TEXT DEFAULT 'Unknown',
    language             TEXT DEFAULT 'zh-TW',
    cover_path           TEXT,
    status               TEXT DEFAULT 'queued',
    total_chapters_found INTEGER DEFAULT 0,
    chapter_count        INTEGER DEFAULT 0,
    built_chapter_count  INTEGER DEFAULT 0,
    error_message        TEXT,
    kepub_path           TEXT,
    revision_id          TEXT,
    built_at             TEXT,
    was_built            INTEGER NOT NULL DEFAULT 0,
    last_checked_at      TEXT,
    last_updated_at      TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    change_seq           INTEGER NOT NULL
)
"""

USER_BOOKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS user_books (
    user_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    entitlement_id     TEXT NOT NULL,
    added_at           TEXT NOT NULL,
    removed_at         TEXT,
    created_seq        INTEGER,
    visible_change_seq INTEGER NOT NULL,
    PRIMARY KEY (user_id, book_id),
    UNIQUE (user_id, entitlement_id)
)
"""

CHAPTERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS chapters (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_index   INTEGER NOT NULL,
    chapter_file    TEXT NOT NULL,
    title           TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    content_html    TEXT NOT NULL,
    chapter_xhtml   TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    builder_version INTEGER NOT NULL,
    fetched_at      TEXT NOT NULL,
    UNIQUE(book_id, chapter_index),
    UNIQUE(book_id, source_url),
    UNIQUE(book_id, chapter_file)
)
"""

READING_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS reading_state (
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id          TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    status           TEXT DEFAULT 'ReadyToRead',
    location_source  TEXT,
    progress_percent REAL DEFAULT 0.0,
    last_read_time   TEXT,
    raw_state_json   TEXT,
    change_seq       INTEGER,
    PRIMARY KEY (user_id, book_id)
)
"""

INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_books_change_seq ON books(change_seq);
CREATE INDEX IF NOT EXISTS idx_user_books_user ON user_books(user_id, removed_at);
CREATE INDEX IF NOT EXISTS idx_user_books_book ON user_books(book_id);
CREATE INDEX IF NOT EXISTS idx_user_books_entitlement ON user_books(user_id, entitlement_id);
CREATE INDEX IF NOT EXISTS idx_user_books_seq ON user_books(user_id, visible_change_seq);
CREATE INDEX IF NOT EXISTS idx_reading_state_seq ON reading_state(user_id, change_seq);
CREATE INDEX IF NOT EXISTS idx_reading_state_book ON reading_state(book_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""

CANONICAL_TABLE_STATEMENTS = [
    BOOKS_TABLE_SQL.strip(),
    USER_BOOKS_TABLE_SQL.strip(),
    CHAPTERS_TABLE_SQL.strip(),
    READING_STATE_TABLE_SQL.strip(),
]

INDEX_STATEMENTS = [s.strip() for s in INDEX_SCHEMA.split(";") if s.strip()]

LEGACY_PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS legacy_pending_memberships (
    book_id            TEXT NOT NULL,
    entitlement_id     TEXT NOT NULL,
    added_at           TEXT NOT NULL,
    removed_at         TEXT,
    created_seq        INTEGER,
    visible_change_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_pending_reading_state (
    book_id          TEXT PRIMARY KEY,
    status           TEXT,
    location_source  TEXT,
    progress_percent REAL,
    last_read_time   TEXT,
    raw_state_json   TEXT,
    change_seq       INTEGER
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    # ------------------------------------------------------------- schema/migrate

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
            ).fetchone()
            is not None
        )

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def init_schema(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(META_SCHEMA + AUTH_SCHEMA + LEGACY_PENDING_SCHEMA)
            version_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            books_exists = self._table_exists(conn, "books")
            if books_exists and not (version_row and version_row["value"] == SCHEMA_VERSION):
                self._migrate_to_canonical(conn)
            else:
                conn.executescript(
                    BOOKS_TABLE_SQL + ";" + USER_BOOKS_TABLE_SQL + ";"
                    + CHAPTERS_TABLE_SQL + ";" + READING_STATE_TABLE_SQL + ";"
                    + INDEX_SCHEMA
                )
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('instance_id', ?)",
                (str(uuid.uuid4()),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('change_seq', '0')"
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _migrate_to_canonical(self, conn: sqlite3.Connection) -> None:
        """Migrate either the single-user or per-user-books schema to canonical books."""
        old_cols = self._columns(conn, "books")
        has_user_id = "user_id" in old_cols
        old_books = [dict(r) for r in conn.execute("SELECT * FROM books").fetchall()]
        has_old_chapters = self._table_exists(conn, "chapters")
        has_old_states = self._table_exists(conn, "reading_state")
        old_states_cols = self._columns(conn, "reading_state") if has_old_states else set()

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("ALTER TABLE books RENAME TO _old_books")
            if has_old_chapters:
                conn.execute("ALTER TABLE chapters RENAME TO _old_chapters")
            if has_old_states:
                conn.execute("ALTER TABLE reading_state RENAME TO _old_reading_state")
            for stmt in CANONICAL_TABLE_STATEMENTS:
                conn.execute(stmt)

            groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
            for idx, row in enumerate(old_books):
                groups.setdefault(row["source_url"], []).append((idx, row))

            old_book_user: dict[str, int | None] = {}
            old_book_canonical: dict[str, str] = {}
            canonical_ids: list[str] = []
            pending_memberships: list[tuple[Any, ...]] = []

            for source_url, group in groups.items():
                def rank(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
                    idx, row = item
                    return (
                        1 if row.get("built_at") else 0,
                        1 if row.get("was_built") else 0,
                        int(row.get("built_chapter_count") or 0),
                        int(row.get("chapter_count") or 0),
                        -idx,
                    )

                canonical_row = max(group, key=rank)[1]
                canonical_id = canonical_row["id"]
                canonical_ids.append(canonical_id)
                change_seq = max(int(r.get("change_seq") or 0) for _, r in group)
                conn.execute(
                    """
                    INSERT INTO books(
                        id, source_url, title, author, language, cover_path, status,
                        total_chapters_found, chapter_count, built_chapter_count,
                        error_message, kepub_path, revision_id, built_at, was_built,
                        last_checked_at, last_updated_at, created_at, change_seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_id,
                        source_url,
                        canonical_row.get("title") or source_url,
                        canonical_row.get("author") or "Unknown",
                        canonical_row.get("language") or "zh-TW",
                        canonical_row.get("cover_path"),
                        canonical_row.get("status") or "queued",
                        int(canonical_row.get("total_chapters_found") or 0),
                        int(canonical_row.get("chapter_count") or 0),
                        int(canonical_row.get("built_chapter_count") or 0),
                        canonical_row.get("error_message"),
                        canonical_row.get("kepub_path"),
                        canonical_row.get("revision_id"),
                        canonical_row.get("built_at"),
                        int(canonical_row.get("was_built") or 0),
                        canonical_row.get("last_checked_at"),
                        canonical_row.get("last_updated_at") or utc_now(),
                        canonical_row.get("created_at") or utc_now(),
                        change_seq,
                    ),
                )
                for _, row in group:
                    old_id = row["id"]
                    user_id = row.get("user_id") if has_user_id else None
                    old_book_user[old_id] = int(user_id) if user_id is not None else None
                    old_book_canonical[old_id] = canonical_id
                    membership = (
                        canonical_id,
                        old_id,  # preserve each device's existing entitlement id
                        row.get("created_at") or utc_now(),
                        row.get("deleted_at"),
                        row.get("created_seq"),
                        int(row.get("change_seq") or 0),
                    )
                    if user_id is None:
                        pending_memberships.append(membership)
                    else:
                        conn.execute(
                            """
                            INSERT INTO user_books(
                                user_id, book_id, entitlement_id, added_at,
                                removed_at, created_seq, visible_change_seq
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                int(user_id),
                                membership[0],
                                membership[1],
                                membership[2],
                                membership[3],
                                membership[4],
                                membership[5],
                            ),
                        )

            if has_old_chapters:
                for canonical_id in canonical_ids:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO chapters(
                            id, book_id, chapter_index, chapter_file, title, source_url,
                            content_html, chapter_xhtml, content_hash, builder_version, fetched_at
                        )
                        SELECT id, book_id, chapter_index, chapter_file, title, source_url,
                               content_html, chapter_xhtml, content_hash, builder_version, fetched_at
                        FROM _old_chapters WHERE book_id = ?
                        """,
                        (canonical_id,),
                    )

            pending_states: list[tuple[Any, ...]] = []
            if has_old_states:
                old_states = [
                    dict(r) for r in conn.execute("SELECT * FROM _old_reading_state").fetchall()
                ]
                for state in old_states:
                    old_book_id = state["book_id"]
                    canonical_id = old_book_canonical.get(old_book_id)
                    if canonical_id is None:
                        continue
                    state_user = (
                        int(state["user_id"])
                        if "user_id" in old_states_cols and state.get("user_id") is not None
                        else old_book_user.get(old_book_id)
                    )
                    vals = (
                        canonical_id,
                        state.get("status") or "ReadyToRead",
                        state.get("location_source"),
                        float(state.get("progress_percent") or 0.0),
                        state.get("last_read_time"),
                        state.get("raw_state_json"),
                        state.get("change_seq"),
                    )
                    if state_user is None:
                        pending_states.append(vals)
                    else:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO reading_state(
                                user_id, book_id, status, location_source,
                                progress_percent, last_read_time, raw_state_json, change_seq
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (state_user, *vals),
                        )

            conn.execute("DELETE FROM legacy_pending_memberships")
            for m in pending_memberships:
                conn.execute(
                    """
                    INSERT INTO legacy_pending_memberships(
                        book_id, entitlement_id, added_at, removed_at,
                        created_seq, visible_change_seq
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    m,
                )
            conn.execute("DELETE FROM legacy_pending_reading_state")
            for s in pending_states:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO legacy_pending_reading_state(
                        book_id, status, location_source, progress_percent,
                        last_read_time, raw_state_json, change_seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    s,
                )

            conn.execute("DROP TABLE _old_books")
            if has_old_chapters:
                conn.execute("DROP TABLE _old_chapters")
            if has_old_states:
                conn.execute("DROP TABLE _old_reading_state")
            for stmt in INDEX_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _next_seq(conn: sqlite3.Connection) -> int:
        conn.execute(
            "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'change_seq'"
        )
        row = conn.execute("SELECT value FROM meta WHERE key = 'change_seq'").fetchone()
        return int(row["value"])

    @staticmethod
    def _current_seq(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = 'change_seq'").fetchone()
        return int(row["value"]) if row else 0

    def instance_id(self) -> str:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'instance_id'").fetchone()
            return str(row["value"])

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    # ------------------------------------------------------------------ users

    def count_users(self) -> int:
        with self.read() as conn:
            return int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        is_admin: bool = False,
        kobo_token: str | None = None,
    ) -> dict[str, Any]:
        token = kobo_token or secrets.token_hex(16)
        now = utc_now()
        try:
            with self.write() as conn:
                conn.execute(
                    """
                    INSERT INTO users(username, password_hash, is_admin, kobo_token, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (username, password_hash, 1 if is_admin else 0, token, now),
                )
                row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        except sqlite3.IntegrityError as exc:
            raise ValueError("username or Kobo token already exists") from exc
        return dict(row)

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            return dict(row) if row else None

    def get_first_admin(self) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE is_admin = 1 ORDER BY id LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_kobo_token(self, token: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE kobo_token = ?", (token,)).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.username, u.is_admin, u.kobo_token, u.created_at,
                       COUNT(ub.book_id) AS book_count
                FROM users u
                LEFT JOIN user_books ub ON ub.user_id = u.id AND ub.removed_at IS NULL
                GROUP BY u.id
                ORDER BY u.id
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def set_user_password(self, user_id: int, password_hash: str) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id)
            )

    def set_user_kobo_token(self, user_id: int, token: str) -> None:
        try:
            with self.write() as conn:
                conn.execute(
                    "UPDATE users SET kobo_token = ? WHERE id = ?", (token, user_id)
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Kobo token already exists") from exc

    def set_user_admin(self, user_id: int, is_admin: bool) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (1 if is_admin else 0, user_id),
            )

    def delete_user(self, user_id: int) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM sync_events WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def assign_orphan_books(self, user_id: int) -> int:
        """Attach legacy (pre-multiuser) memberships and reading state to the first admin."""
        with self.write() as conn:
            pending = conn.execute(
                "SELECT * FROM legacy_pending_memberships ORDER BY added_at, book_id"
            ).fetchall()
            for row in pending:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO user_books(
                        user_id, book_id, entitlement_id, added_at,
                        removed_at, created_seq, visible_change_seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        row["book_id"],
                        row["entitlement_id"],
                        row["added_at"],
                        row["removed_at"],
                        row["created_seq"],
                        row["visible_change_seq"],
                    ),
                )
            conn.execute("DELETE FROM legacy_pending_memberships")
            states = conn.execute(
                "SELECT * FROM legacy_pending_reading_state"
            ).fetchall()
            for s in states:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO reading_state(
                        user_id, book_id, status, location_source, progress_percent,
                        last_read_time, raw_state_json, change_seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        s["book_id"],
                        s["status"],
                        s["location_source"],
                        s["progress_percent"],
                        s["last_read_time"],
                        s["raw_state_json"],
                        s["change_seq"],
                    ),
                )
            conn.execute("DELETE FROM legacy_pending_reading_state")
            return len(pending)

    # --------------------------------------------------------------- sessions

    def create_session(self, token: str, user_id: int, expires_at: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utc_now(),))
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, utc_now(), expires_at),
            )

    def get_user_by_session(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
                WHERE s.token = ? AND s.expires_at > ?
                """,
                (token, utc_now()),
            ).fetchone()
            return dict(row) if row else None

    def delete_session(self, token: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    # ------------------------------------------------------------ sync events

    def record_sync_event(
        self,
        user_id: int,
        event_type: str,
        detail: dict[str, Any] | None = None,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Persist one Kobo sync event (kept to the latest 500 per user)."""
        now = utc_now()
        payload = json.dumps(detail or {}, ensure_ascii=False)
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO sync_events(user_id, event_type, occurred_at, ip, user_agent, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, event_type, now, ip, user_agent, payload),
            )
            conn.execute(
                """
                DELETE FROM sync_events
                WHERE user_id = ? AND id NOT IN (
                    SELECT id FROM sync_events WHERE user_id = ? ORDER BY id DESC LIMIT 500
                )
                """,
                (user_id, user_id),
            )

    @staticmethod
    def _event_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        try:
            out["detail"] = json.loads(out.get("detail") or "{}")
        except (TypeError, ValueError):
            out["detail"] = {}
        return out

    def latest_sync_for_user(self, user_id: int) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT * FROM sync_events
                WHERE user_id = ? AND event_type = 'library_sync'
                ORDER BY id DESC LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            return self._event_dict(row)

    def latest_event_for_user(self, user_id: int) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM sync_events WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            return self._event_dict(row)

    def list_sync_events(
        self, *, limit: int = 50, user_id: int | None = None
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if user_id is not None:
            where = "WHERE e.user_id = ?"
            params.append(user_id)
        params.append(limit)
        with self.read() as conn:
            rows = conn.execute(
                f"""
                SELECT e.*, u.username
                FROM sync_events e
                LEFT JOIN users u ON u.id = e.user_id
                {where}
                ORDER BY e.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._event_dict(r) or {} for r in rows]

    # ------------------------------------------------------------ diagnostics

    def diagnostics(self) -> dict[str, Any]:
        with self.read() as conn:
            def one(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0])

            meta = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            return {
                "instance_id": meta.get("instance_id", ""),
                "change_seq": int(meta.get("change_seq", 0) or 0),
                "users": one("SELECT COUNT(*) FROM users"),
                "sessions": one("SELECT COUNT(*) FROM sessions"),
                "books_active": one("SELECT COUNT(*) FROM books"),
                "books_ready": one("SELECT COUNT(*) FROM books WHERE status = 'ready'"),
                "books_preparing": one(
                    "SELECT COUNT(*) FROM books WHERE status IN ('queued', 'scraping', 'building')"
                ),
                "books_attention": one(
                    "SELECT COUNT(*) FROM books WHERE status IN ('waiting_challenge', 'error')"
                ),
                "books_deleted": one(
                    "SELECT COUNT(*) FROM user_books WHERE removed_at IS NOT NULL"
                ),
                "memberships_active": one(
                    "SELECT COUNT(*) FROM user_books WHERE removed_at IS NULL"
                ),
                "books_unbuilt": one("SELECT COUNT(*) FROM books WHERE built_at IS NULL"),
                "chapters": one("SELECT COUNT(*) FROM chapters"),
                "reading_states": one("SELECT COUNT(*) FROM reading_state"),
                "sync_events": one("SELECT COUNT(*) FROM sync_events"),
                "downloads": one(
                    "SELECT COUNT(*) FROM sync_events WHERE event_type IN ('download', 'admin_download')"
                ),
                "admin_downloads": one(
                    "SELECT COUNT(*) FROM sync_events WHERE event_type = 'admin_download'"
                ),
            }

    # ----------------------------------------------------------- books/members

    @staticmethod
    def _membership_view(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        if "membership_change_seq" in d:
            d["content_change_seq"] = d.get("change_seq")
            d["change_seq"] = d.pop("membership_change_seq")
        return d

    @staticmethod
    def _joined_book_sql(where: str = "") -> str:
        return f"""
            SELECT b.*,
                   ub.user_id AS user_id,
                   ub.entitlement_id AS entitlement_id,
                   ub.added_at AS added_at,
                   ub.removed_at AS removed_at,
                   ub.created_seq AS created_seq,
                   ub.visible_change_seq AS membership_change_seq,
                   ub.removed_at AS deleted_at,
                   u.username AS owner_username
            FROM user_books ub
            JOIN books b ON b.id = ub.book_id
            LEFT JOIN users u ON u.id = ub.user_id
            {where}
        """

    def _fetch_user_book(
        self, conn: sqlite3.Connection, user_id: int, book_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            self._joined_book_sql("WHERE ub.user_id = ? AND ub.book_id = ?"),
            (user_id, book_id),
        ).fetchone()
        return self._membership_view(row)

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            return dict(row) if row else None

    def get_book_by_source(
        self, source_url: str, user_id: int | None = None
    ) -> dict[str, Any] | None:
        with self.read() as conn:
            if user_id is None:
                row = conn.execute(
                    "SELECT * FROM books WHERE source_url = ?", (source_url,)
                ).fetchone()
                return dict(row) if row else None
            row = conn.execute(
                self._joined_book_sql("WHERE b.source_url = ? AND ub.user_id = ?"),
                (source_url, user_id),
            ).fetchone()
            return self._membership_view(row)

    def get_membership(self, user_id: int, book_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM user_books WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            ).fetchone()
            return dict(row) if row else None

    def get_membership_by_entitlement(
        self, user_id: int, entitlement_id: str
    ) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM user_books WHERE user_id = ? AND entitlement_id = ?",
                (user_id, entitlement_id),
            ).fetchone()
            return dict(row) if row else None

    def get_book_for_user(
        self, user_id: int, book_id: str, *, include_removed: bool = False
    ) -> dict[str, Any] | None:
        clause = "WHERE ub.user_id = ? AND ub.book_id = ?"
        if not include_removed:
            clause += " AND ub.removed_at IS NULL"
        with self.read() as conn:
            row = conn.execute(self._joined_book_sql(clause), (user_id, book_id)).fetchone()
            return self._membership_view(row)

    def get_active_book_for_admin(self, book_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                self._joined_book_sql(
                    "WHERE ub.book_id = ? AND ub.removed_at IS NULL ORDER BY ub.user_id LIMIT 1"
                ),
                (book_id,),
            ).fetchone()
            return self._membership_view(row)

    def entitlement_exists(self, entitlement_id: str) -> bool:
        """True if the id is a known canonical book or any user's entitlement."""
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM books WHERE id = ?
                UNION ALL
                SELECT 1 FROM user_books WHERE entitlement_id = ?
                LIMIT 1
                """,
                (entitlement_id, entitlement_id),
            ).fetchone()
            return row is not None

    def count_memberships(self, book_id: str, *, active_only: bool = False) -> int:
        with self.read() as conn:
            sql = "SELECT COUNT(*) AS n FROM user_books WHERE book_id = ?"
            if active_only:
                sql += " AND removed_at IS NULL"
            return int(conn.execute(sql, (book_id,)).fetchone()["n"])

    def insert_book(
        self,
        book_id: str,
        source_url: str,
        title: str,
        author: str = "Unknown",
        language: str = "zh-TW",
        *,
        user_id: int,
    ) -> dict[str, Any]:
        """Create the canonical book if needed, then add a membership for user_id."""
        if user_id is None:
            raise ValueError("user_id is required")
        now = utc_now()
        with self.write() as conn:
            existing = conn.execute(
                "SELECT * FROM books WHERE source_url = ?", (source_url,)
            ).fetchone()
            if existing is None:
                current_seq = self._current_seq(conn)
                conn.execute(
                    """
                    INSERT INTO books(
                        id, source_url, title, author, language, status,
                        last_updated_at, created_at, change_seq
                    ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                    """,
                    (book_id, source_url, title, author, language, now, now, current_seq),
                )
                canonical_id = book_id
                built_at = None
            else:
                canonical_id = existing["id"]
                built_at = existing["built_at"]
            if conn.execute(
                "SELECT 1 FROM user_books WHERE user_id = ? AND book_id = ?",
                (user_id, canonical_id),
            ).fetchone():
                raise ValueError("book already exists for this user")
            entitlement_id = canonical_id
            if built_at:
                seq = self._next_seq(conn)
                created_seq: int | None = seq
                visible_seq = seq
            else:
                created_seq = None
                visible_seq = self._current_seq(conn)
            conn.execute(
                """
                INSERT INTO user_books(
                    user_id, book_id, entitlement_id, added_at,
                    removed_at, created_seq, visible_change_seq
                ) VALUES (?, ?, ?, ?, NULL, ?, ?)
                """,
                (user_id, canonical_id, entitlement_id, now, created_seq, visible_seq),
            )
            result = self._fetch_user_book(conn, user_id, canonical_id)
        return result or {}

    def list_books(
        self,
        active_only: bool = True,
        user_id: int | None = None,
        *,
        include_removed_for_user: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("ub.user_id = ?")
            params.append(user_id)
            if active_only and not include_removed_for_user:
                clauses.append("ub.removed_at IS NULL")
        elif active_only:
            clauses.append("ub.removed_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY b.created_at DESC, ub.added_at DESC, b.id, ub.user_id"
        with self.read() as conn:
            rows = conn.execute(self._joined_book_sql(where) + order, params).fetchall()
            return [self._membership_view(r) or {} for r in rows]

    def list_canonical_books(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute("SELECT * FROM books ORDER BY created_at, id").fetchall()
            return [dict(r) for r in rows]

    def list_books_for_admin(self) -> list[dict[str, Any]]:
        """All canonical books with active owners and membership counts."""
        with self.read() as conn:
            books = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM books ORDER BY created_at DESC, id"
                ).fetchall()
            ]
            memberships = conn.execute(
                """
                SELECT ub.book_id, ub.removed_at, u.username
                FROM user_books ub
                JOIN users u ON u.id = ub.user_id
                ORDER BY u.username
                """
            ).fetchall()
        owners: dict[str, list[str]] = {}
        active_counts: dict[str, int] = {}
        total_counts: dict[str, int] = {}
        for row in memberships:
            book_id = row["book_id"]
            total_counts[book_id] = total_counts.get(book_id, 0) + 1
            if row["removed_at"] is None:
                active_counts[book_id] = active_counts.get(book_id, 0) + 1
                names = owners.setdefault(book_id, [])
                if row["username"] not in names:
                    names.append(row["username"])
        result: list[dict[str, Any]] = []
        for book in books:
            book_id = book["id"]
            names = owners.get(book_id, [])
            result.append(
                {
                    **book,
                    "owner_username": ", ".join(names),
                    "active_members": active_counts.get(book_id, 0),
                    "total_members": total_counts.get(book_id, 0),
                }
            )
        return result

    def download_counts_by_book(self) -> dict[str, int]:
        """Count Kobo and admin downloads per canonical book from sync events."""
        counts: dict[str, int] = {}
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT detail FROM sync_events
                WHERE event_type IN ('download', 'admin_download')
                """
            ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            book_id = detail.get("book_id")
            if book_id:
                counts[str(book_id)] = counts.get(str(book_id), 0) + 1
        return counts

    def list_active_books_for_refresh(self) -> list[dict[str, Any]]:
        """Books eligible for a scheduled refresh cycle.

        Exclude books already queued, updating, or waiting for a challenge so a
        later scheduled tick cannot append duplicate jobs for them.
        """
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT b.* FROM books b
                WHERE b.status IN ('ready', 'error')
                  AND EXISTS (
                      SELECT 1 FROM user_books ub
                      WHERE ub.book_id = b.id AND ub.removed_at IS NULL
                  )
                ORDER BY b.created_at, b.id
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def queued_books(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT b.* FROM books b
                WHERE b.status = 'queued'
                  AND EXISTS (
                      SELECT 1 FROM user_books ub
                      WHERE ub.book_id = b.id AND ub.removed_at IS NULL
                  )
                ORDER BY b.created_at, b.id
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_book_metadata(
        self, book_id: str, title: str, author: str, total_chapters_found: int | None = None
    ) -> None:
        with self.write() as conn:
            if total_chapters_found is None:
                conn.execute(
                    "UPDATE books SET title = ?, author = ? WHERE id = ?",
                    (title, author, book_id),
                )
            else:
                conn.execute(
                    "UPDATE books SET title = ?, author = ?, total_chapters_found = ? WHERE id = ?",
                    (title, author, total_chapters_found, book_id),
                )

    def set_book_cover(self, book_id: str, cover_path: str) -> None:
        with self.write() as conn:
            conn.execute("UPDATE books SET cover_path = ? WHERE id = ?", (cover_path, book_id))

    def set_book_status(
        self,
        book_id: str,
        status: str,
        error_message: str | None = None,
        last_checked_at: bool = False,
    ) -> None:
        sets = ["status = ?", "error_message = ?"]
        args: list[Any] = [status, error_message, book_id]
        if last_checked_at:
            sets.append("last_checked_at = ?")
            args.insert(2, utc_now())
        with self.write() as conn:
            conn.execute(f"UPDATE books SET {', '.join(sets)} WHERE id = ?", args)

    def mark_checked(self, book_id: str) -> None:
        with self.write() as conn:
            conn.execute("UPDATE books SET last_checked_at = ? WHERE id = ?", (utc_now(), book_id))

    def mark_waiting_challenge(self, book_id: str, message: str) -> None:
        with self.write() as conn:
            conn.execute(
                """
                UPDATE books
                SET status = 'waiting_challenge', error_message = ?, last_checked_at = ?
                WHERE id = ?
                """,
                (message, utc_now(), book_id),
            )

    def soft_delete_book(
        self, book_id: str, user_id: int | None = None
    ) -> dict[str, Any] | None:
        """Remove one user's membership; the canonical book/content is kept."""
        with self.write() as conn:
            if user_id is None:
                row = conn.execute(
                    "SELECT user_id FROM user_books WHERE book_id = ? AND removed_at IS NULL LIMIT 1",
                    (book_id,),
                ).fetchone()
                if row is None:
                    return None
                user_id = int(row["user_id"])
            membership = conn.execute(
                "SELECT * FROM user_books WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            ).fetchone()
            if membership is None:
                return None
            if membership["removed_at"] is None:
                seq = self._next_seq(conn)
                conn.execute(
                    """
                    UPDATE user_books
                    SET removed_at = ?, visible_change_seq = ?, created_seq = NULL
                    WHERE user_id = ? AND book_id = ?
                    """,
                    (utc_now(), seq, user_id, book_id),
                )
            result = self._fetch_user_book(conn, user_id, book_id)
        return result

    def restore_book(
        self, book_id: str, user_id: int | None = None
    ) -> dict[str, Any] | None:
        """Restore a removed membership; reuses built content when available."""
        with self.write() as conn:
            if user_id is None:
                row = conn.execute(
                    "SELECT user_id FROM user_books WHERE book_id = ? AND removed_at IS NOT NULL LIMIT 1",
                    (book_id,),
                ).fetchone()
                if row is None:
                    return None
                user_id = int(row["user_id"])
            membership = conn.execute(
                "SELECT * FROM user_books WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            ).fetchone()
            if membership is None:
                return None
            book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if book is None:
                return None
            if membership["removed_at"] is not None:
                if book["built_at"]:
                    seq = self._next_seq(conn)
                    conn.execute(
                        """
                        UPDATE user_books
                        SET removed_at = NULL, created_seq = ?, visible_change_seq = ?
                        WHERE user_id = ? AND book_id = ?
                        """,
                        (seq, seq, user_id, book_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE user_books
                        SET removed_at = NULL, created_seq = NULL, visible_change_seq = ?
                        WHERE user_id = ? AND book_id = ?
                        """,
                        (self._current_seq(conn), user_id, book_id),
                    )
            result = self._fetch_user_book(conn, user_id, book_id)
        return result

    def reset_stale_statuses(self) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE books SET status = 'queued' WHERE status IN ('scraping', 'building')"
            )

    def clear_built_at(self, book_id: str) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE books SET built_at = NULL, status = 'queued', error_message = NULL WHERE id = ?",
                (book_id,),
            )

    def delete_canonical_book(self, book_id: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM books WHERE id = ?", (book_id,))

    # --------------------------------------------------------------- chapters

    @staticmethod
    def chapter_file_for(index: int) -> str:
        return f"ch_{index:04d}.xhtml"

    def get_chapters(self, book_id: str) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM chapters WHERE book_id = ? ORDER BY chapter_index", (book_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def stage_chapter(
        self,
        book_id: str,
        chapter_index: int,
        source_url: str,
        title: str,
        content_html: str,
        chapter_xhtml: str,
        content_hash: str,
        builder_version: int,
        fetched_at: str | None = None,
    ) -> None:
        chapter_file = self.chapter_file_for(chapter_index)
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO chapters(
                    book_id, chapter_index, chapter_file, title, source_url,
                    content_html, chapter_xhtml, content_hash, builder_version, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    book_id,
                    chapter_index,
                    chapter_file,
                    title,
                    source_url,
                    content_html,
                    chapter_xhtml,
                    content_hash,
                    builder_version,
                    fetched_at or utc_now(),
                ),
            )
            conn.execute(
                "UPDATE books SET chapter_count = ? WHERE id = ? AND chapter_count < ?",
                (chapter_index, book_id, chapter_index),
            )

    # ------------------------------------------------------------ publish/state

    def publish_book(
        self,
        book_id: str,
        kepub_path: str,
        revision_id: str,
        built_chapter_count: int,
    ) -> dict[str, Any]:
        """Publish shared content and fan out a change sequence to active memberships."""
        now = utc_now()
        with self.write() as conn:
            seq = self._next_seq(conn)
            conn.execute(
                """
                UPDATE books
                SET revision_id = ?, built_at = ?, built_chapter_count = ?,
                    last_updated_at = ?, change_seq = ?,
                    was_built = 1, status = 'ready', error_message = NULL,
                    kepub_path = ?, last_checked_at = ?
                WHERE id = ?
                """,
                (
                    revision_id,
                    now,
                    built_chapter_count,
                    now,
                    seq,
                    kepub_path,
                    now,
                    book_id,
                ),
            )
            conn.execute(
                """
                UPDATE user_books
                SET visible_change_seq = ?, created_seq = COALESCE(created_seq, ?)
                WHERE book_id = ? AND removed_at IS NULL
                """,
                (seq, seq, book_id),
            )
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        return dict(row) if row else {}

    def get_reading_state(self, user_id: int, book_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM reading_state WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            ).fetchone()
            return dict(row) if row else None

    def put_reading_state(
        self,
        user_id: int,
        book_id: str,
        raw_state_json: str,
        status: str,
        progress_percent: float,
        location_source: str | None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.write() as conn:
            seq = self._next_seq(conn)
            conn.execute(
                """
                INSERT INTO reading_state(
                    user_id, book_id, status, location_source, progress_percent,
                    last_read_time, raw_state_json, change_seq
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, book_id) DO UPDATE SET
                    status = excluded.status,
                    location_source = excluded.location_source,
                    progress_percent = excluded.progress_percent,
                    last_read_time = excluded.last_read_time,
                    raw_state_json = excluded.raw_state_json,
                    change_seq = excluded.change_seq
                """,
                (user_id, book_id, status, location_source, progress_percent, now, raw_state_json, seq),
            )
            row = conn.execute(
                "SELECT * FROM reading_state WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            ).fetchone()
        return dict(row)

    # --------------------------------------------------------------- sync read

    def sync_snapshot(self, cursor_seq: int, user_id: int) -> dict[str, Any]:
        """Read cursor snapshot, user memberships and user reading states."""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute("SELECT value FROM meta WHERE key = 'change_seq'").fetchone()
            snapshot_seq = int(row["value"])
            book_rows = conn.execute(
                self._joined_book_sql(
                    """
                    WHERE ub.user_id = ? AND ub.visible_change_seq > ?
                      AND ub.visible_change_seq <= ?
                    """
                )
                + " ORDER BY ub.visible_change_seq, b.id",
                (user_id, cursor_seq, snapshot_seq),
            ).fetchall()
            books = [self._membership_view(r) or {} for r in book_rows]
            states = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT rs.*, ub.entitlement_id AS entitlement_id
                    FROM reading_state rs
                    JOIN books b ON b.id = rs.book_id
                    JOIN user_books ub ON ub.book_id = rs.book_id AND ub.user_id = rs.user_id
                    WHERE rs.user_id = ? AND rs.change_seq > ? AND rs.change_seq <= ?
                      AND ub.removed_at IS NULL AND b.built_at IS NOT NULL
                    ORDER BY rs.change_seq, rs.book_id
                    """,
                    (user_id, cursor_seq, snapshot_seq),
                ).fetchall()
            ]
            conn.execute("COMMIT")
            return {"snapshot_seq": snapshot_seq, "books": books, "states": states}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
