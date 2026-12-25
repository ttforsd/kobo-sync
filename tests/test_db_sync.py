from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import Database
from app.kobo_api import decode_sync_token, encode_sync_token


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "app.db")
    d.init_schema()
    return d


def make_user(db, username="user1", token="tok1"):
    return db.create_user(username, "hash", is_admin=True, kobo_token=token)


SOURCE = "https://www.twbook.cc/01011188/"


def test_seq_publish_soft_delete_restore_and_snapshot(db):
    user = make_user(db)
    uid = int(user["id"])
    book_id = "b1"
    inserted = db.insert_book(book_id, SOURCE, "書名", user_id=uid)
    assert inserted["created_seq"] is None and inserted["built_at"] is None
    row = db.get_book(book_id)
    assert row["built_at"] is None
    # Not published -> sync snapshot has nothing.
    snap = db.sync_snapshot(0, uid)
    assert snap["books"] == []
    assert snap["snapshot_seq"] == 0

    db.publish_book(book_id, "/tmp/x.kepub", "rev1", 1)
    row = db.get_book(book_id)
    assert row["was_built"] == 1 and row["built_at"] and row["revision_id"] == "rev1"
    assert row["change_seq"] == 1
    membership = db.get_book_for_user(uid, book_id)
    assert membership["created_seq"] == membership["change_seq"] == 1

    snap = db.sync_snapshot(0, uid)
    assert snap["snapshot_seq"] == 1
    assert [b["id"] for b in snap["books"]] == [book_id]
    assert snap["books"][0]["created_seq"] == 1
    assert snap["books"][0]["entitlement_id"] == book_id
    # Cursor is now 1; nothing new.
    snap2 = db.sync_snapshot(1, uid)
    assert snap2["books"] == [] and snap2["states"] == []

    # New chapter publish: created_seq stays 1, visible membership change moves to 2.
    db.publish_book(book_id, "/tmp/x.kepub", "rev2", 2)
    row = db.get_book(book_id)
    assert row["change_seq"] == 2 and row["revision_id"] == "rev2"
    membership = db.get_book_for_user(uid, book_id)
    assert membership["created_seq"] == 1
    assert membership["change_seq"] == 2
    assert [b["id"] for b in db.sync_snapshot(1, uid)["books"]] == [book_id]

    # Reading state change allocates seq 3 and is per user.
    db.put_reading_state(uid, book_id, '{"StatusInfo":{"Status":"Reading"}}', "Reading", 12.5, "kobo.1.1")
    state = db.get_reading_state(uid, book_id)
    assert state["change_seq"] == 3
    snap = db.sync_snapshot(2, uid)
    assert [s["book_id"] for s in snap["states"]] == [book_id]
    assert snap["states"][0]["entitlement_id"] == book_id
    assert snap["books"] == []

    # Soft delete removes only the membership; canonical built content stays.
    db.soft_delete_book(book_id, uid)
    membership = db.get_book_for_user(uid, book_id, include_removed=True)
    assert membership["deleted_at"] and membership["removed_at"]
    assert membership["created_seq"] is None
    assert membership["change_seq"] == 4
    assert db.get_book(book_id)["built_at"] is not None
    snap = db.sync_snapshot(3, uid)
    assert [b["id"] for b in snap["books"]] == [book_id]
    assert snap["books"][0]["deleted_at"]
    # Removed memberships do not emit reading-state changes.
    db.put_reading_state(uid, book_id, "{}", "Reading", 20.0, None)
    assert db.sync_snapshot(4, uid)["states"] == []

    # Restore reuses built content: new sequence makes it a NewEntitlement again.
    restored = db.restore_book(book_id, uid)
    assert restored["removed_at"] is None and restored["deleted_at"] is None
    assert restored["created_seq"] == 6 and restored["change_seq"] == 6
    assert restored["built_at"] is not None
    snap5 = db.sync_snapshot(5, uid)
    assert [b["id"] for b in snap5["books"]] == [book_id]

    # Republish bumps the membership; created_seq stays at restore sequence.
    db.publish_book(book_id, "/tmp/x.kepub", "rev3", 2)
    membership = db.get_book_for_user(uid, book_id)
    assert membership["created_seq"] == 6
    assert membership["change_seq"] == 7
    assert membership["revision_id"] == "rev3"
    assert [b["id"] for b in db.sync_snapshot(6, uid)["books"]] == [book_id]

    # Another user sees nothing of this user's books/states.
    other = make_user(db, "user2", "tok2")
    assert db.sync_snapshot(0, int(other["id"]))["books"] == []
    assert db.sync_snapshot(0, int(other["id"]))["states"] == []


def test_refresh_candidates_skip_pending_updating_and_challenged_books(db):
    uid = int(make_user(db)["id"])
    statuses = {
        "ready-b": "ready",
        "error-b": "error",
        "queued-b": "queued",
        "scraping-b": "scraping",
        "building-b": "building",
        "challenge-b": "waiting_challenge",
    }
    for i, (book_id, status) in enumerate(statuses.items()):
        db.insert_book(
            book_id,
            f"https://www.twbook.cc/{100000 + i}/",
            book_id,
            user_id=uid,
        )
        db.set_book_status(book_id, status, None)
    candidates = [b["id"] for b in db.list_active_books_for_refresh()]
    assert set(candidates) == {"ready-b", "error-b"}


def test_two_users_share_canonical_book_and_isolated_state(db):
    u1 = int(make_user(db, "user1", "tok1")["id"])
    u2 = int(make_user(db, "user2", "tok2")["id"])

    first = db.insert_book("b1", SOURCE, "共享書", user_id=u1)
    second = db.insert_book("b2", SOURCE, "共享書", user_id=u2)
    # One canonical book; the second add joins the existing book.
    assert first["id"] == second["id"] == "b1"
    assert len(db.list_canonical_books()) == 1
    assert db.count_memberships("b1") == 2

    # Publish fans out to both memberships with one sequence.
    db.publish_book("b1", "/tmp/shared.kepub", "rev1", 1)
    for uid in (u1, u2):
        mem = db.get_book_for_user(uid, "b1")
        assert mem["created_seq"] == 1 and mem["change_seq"] == 1
        snap = db.sync_snapshot(0, uid)
        assert [b["id"] for b in snap["books"]] == ["b1"]
        assert snap["books"][0]["entitlement_id"] == "b1"

    # Reading states are isolated per user even on the shared book.
    db.put_reading_state(u1, "b1", '{"StatusInfo":{"Status":"Reading"}}', "Reading", 12.5, "kobo.1.1")
    db.put_reading_state(u2, "b1", '{"StatusInfo":{"Status":"Finished"}}', "Finished", 99.0, "kobo.1.9")
    assert db.get_reading_state(u1, "b1")["progress_percent"] == 12.5
    assert db.get_reading_state(u2, "b1")["progress_percent"] == 99.0
    assert [s["status"] for s in db.sync_snapshot(1, u1)["states"]] == ["Reading"]
    assert [s["status"] for s in db.sync_snapshot(1, u2)["states"]] == ["Finished"]

    # Republish updates both users' visible entitlements.
    db.publish_book("b1", "/tmp/shared.kepub", "rev2", 2)
    for uid in (u1, u2):
        snap = db.sync_snapshot(3, uid)
        assert [b["id"] for b in snap["books"]] == ["b1"]
        assert snap["books"][0]["revision_id"] == "rev2"
        assert snap["books"][0]["created_seq"] == 1

    # Removing u1's membership leaves u2's copy alive.
    removed = db.soft_delete_book("b1", u1)
    assert removed["deleted_at"] and removed["change_seq"] == 5
    assert db.get_book_for_user(u2, "b1")["deleted_at"] is None
    assert db.get_book_for_user(u1, "b1") is None
    assert db.get_book("b1")["built_at"] is not None
    assert [b["id"] for b in db.sync_snapshot(4, u1)["books"]] == ["b1"]
    assert db.sync_snapshot(4, u1)["books"][0]["deleted_at"]
    # u2's cursor at 4 already saw rev2; u1's removal does not touch u2.
    assert db.sync_snapshot(4, u2)["books"] == []
    assert [b["id"] for b in db.sync_snapshot(3, u2)["books"]] == ["b1"]

    # u1 re-adds: shared built content makes it immediately a NewEntitlement.
    restored = db.restore_book("b1", u1)
    assert restored["created_seq"] == 6 and restored["built_at"] is not None
    snap = db.sync_snapshot(5, u1)
    assert [b["id"] for b in snap["books"]] == ["b1"]
    assert snap["books"][0]["deleted_at"] is None


def test_migrate_old_single_user_schema(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('instance_id', 'old-instance'), ('change_seq', '5');
        CREATE TABLE books (
            id TEXT PRIMARY KEY,
            source_url TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            author TEXT DEFAULT 'Unknown',
            language TEXT DEFAULT 'zh-TW',
            cover_path TEXT,
            status TEXT DEFAULT 'queued',
            total_chapters_found INTEGER DEFAULT 0,
            chapter_count INTEGER DEFAULT 0,
            built_chapter_count INTEGER DEFAULT 0,
            error_message TEXT,
            kepub_path TEXT,
            revision_id TEXT,
            built_at TEXT,
            was_built INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT,
            last_updated_at TEXT NOT NULL,
            deleted_at TEXT,
            created_at TEXT NOT NULL,
            created_seq INTEGER,
            change_seq INTEGER NOT NULL
        );
        INSERT INTO books(id, source_url, title, last_updated_at, created_at, change_seq)
        VALUES ('old-book', 'https://www.twbook.cc/01011188/', '舊書', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 5);
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    db.init_schema()
    from app.auth import ensure_admin_user
    from app.config import Settings

    settings = Settings(
        data_dir=tmp_path,
        kobo_auth_token="legacy-token",
        admin_username="admin",
        admin_password="adminpass",
    )
    admin = ensure_admin_user(db, settings)
    admin_id = int(admin["id"])
    assert admin["username"] == "admin"
    assert admin["kobo_token"] == "legacy-token"
    migrated = db.get_book("old-book")
    assert migrated["title"] == "舊書"
    membership = db.get_membership(admin_id, "old-book")
    assert membership is not None
    assert membership["entitlement_id"] == "old-book"
    assert membership["visible_change_seq"] == 5
    assert [b["id"] for b in db.sync_snapshot(0, admin_id)["books"]] == ["old-book"]
    # Second init is a no-op (schema version already 2).
    db.init_schema()
    assert len(db.list_canonical_books()) == 1


def test_migrate_old_multiuser_schema_dedupes_books_and_keeps_entitlements(tmp_path):
    path = tmp_path / "old-multiuser.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('instance_id', 'inst'), ('change_seq', '7');
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            kobo_token TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );
        INSERT INTO users(id, username, password_hash, is_admin, kobo_token, created_at)
        VALUES (1, 'alice', 'x', 1, 'tok-a', '2026-01-01T00:00:00Z'),
               (2, 'bob', 'x', 0, 'tok-b', '2026-01-02T00:00:00Z');
        CREATE TABLE books (
            id TEXT PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            title TEXT NOT NULL,
            author TEXT DEFAULT 'Unknown',
            language TEXT DEFAULT 'zh-TW',
            cover_path TEXT,
            status TEXT DEFAULT 'queued',
            total_chapters_found INTEGER DEFAULT 0,
            chapter_count INTEGER DEFAULT 0,
            built_chapter_count INTEGER DEFAULT 0,
            error_message TEXT,
            kepub_path TEXT,
            revision_id TEXT,
            built_at TEXT,
            was_built INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT,
            last_updated_at TEXT NOT NULL,
            deleted_at TEXT,
            created_at TEXT NOT NULL,
            created_seq INTEGER,
            change_seq INTEGER NOT NULL,
            UNIQUE(user_id, source_url)
        );
        INSERT INTO books(
            id, user_id, source_url, title, status, chapter_count,
            built_chapter_count, kepub_path, revision_id, built_at, was_built,
            last_updated_at, created_at, created_seq, change_seq
        ) VALUES (
            'book-a', 1, 'https://www.twbook.cc/01011188/', '共享書', 'ready', 1,
            1, '/books/book-a.kepub', 'rev-a', '2026-01-03T00:00:00Z', 1,
            '2026-01-03T00:00:00Z', '2026-01-01T00:00:00Z', 3, 4
        );
        INSERT INTO books(
            id, user_id, source_url, title, status, last_updated_at, created_at,
            created_seq, change_seq
        ) VALUES (
            'book-b', 2, 'https://www.twbook.cc/01011188/', '共享書', 'queued',
            '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z', NULL, 6
        );
        CREATE TABLE chapters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            chapter_index INTEGER NOT NULL,
            chapter_file TEXT NOT NULL,
            title TEXT NOT NULL,
            source_url TEXT NOT NULL,
            content_html TEXT NOT NULL,
            chapter_xhtml TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            builder_version INTEGER NOT NULL,
            fetched_at TEXT NOT NULL,
            UNIQUE(book_id, chapter_index),
            UNIQUE(book_id, source_url),
            UNIQUE(book_id, chapter_file)
        );
        INSERT INTO chapters(
            book_id, chapter_index, chapter_file, title, source_url,
            content_html, chapter_xhtml, content_hash, builder_version, fetched_at
        ) VALUES (
            'book-a', 1, 'ch_0001.xhtml', '第1章', 'https://www.twbook.cc/01011188/1.html',
            '<p>一</p>', '<html/>', 'h1', 1, '2026-01-01T00:00:00Z'
        );
        CREATE TABLE reading_state (
            book_id TEXT PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
            status TEXT DEFAULT 'ReadyToRead',
            location_source TEXT,
            progress_percent REAL DEFAULT 0.0,
            last_read_time TEXT,
            raw_state_json TEXT,
            change_seq INTEGER
        );
        INSERT INTO reading_state(book_id, status, progress_percent, last_read_time, raw_state_json, change_seq)
        VALUES ('book-a', 'Reading', 33.0, '2026-01-04T00:00:00Z', '{}', 5),
               ('book-b', 'Finished', 100.0, '2026-01-05T00:00:00Z', '{}', 6);
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    db.init_schema()
    canonical = db.list_canonical_books()
    assert len(canonical) == 1
    assert canonical[0]["id"] == "book-a"  # built row preferred as canonical
    assert canonical[0]["revision_id"] == "rev-a"
    assert canonical[0]["change_seq"] == 6
    assert len(db.get_chapters("book-a")) == 1

    alice = db.get_membership(1, "book-a")
    bob = db.get_membership(2, "book-a")
    assert alice["entitlement_id"] == "book-a" and alice["created_seq"] == 3
    assert bob["entitlement_id"] == "book-b" and bob["created_seq"] is None
    assert bob["visible_change_seq"] == 6

    # Reading states follow the membership user but point at the canonical book.
    assert db.get_reading_state(1, "book-a")["progress_percent"] == 33.0
    assert db.get_reading_state(2, "book-a")["progress_percent"] == 100.0

    alice_snap = db.sync_snapshot(0, 1)
    bob_snap = db.sync_snapshot(0, 2)
    assert [b["id"] for b in alice_snap["books"]] == ["book-a"]
    assert alice_snap["books"][0]["entitlement_id"] == "book-a"
    assert bob_snap["books"][0]["entitlement_id"] == "book-b"
    assert [s["status"] for s in bob_snap["states"]] == ["Finished"]

    # Idempotent schema init.
    db.init_schema()
    assert len(db.list_canonical_books()) == 1


def test_sync_token_roundtrip_and_edges(db):
    settings = type("S", (), {})()
    token = encode_sync_token(settings, db, 42, "store-token")
    decoded = decode_sync_token(token, db.instance_id())
    assert decoded == {"local_seq": 42, "raw_kobo_store_token": "store-token"}

    # official first-sync token blob.blob
    assert decode_sync_token("YWJj.ZGVm", db.instance_id()) == {
        "local_seq": 0,
        "raw_kobo_store_token": "YWJj.ZGVm",
    }
    # instance mismatch resets local cursor but keeps store token
    other = encode_sync_token(settings, db, 42, "store-token")
    payload = __import__("base64").b64decode(other)
    import json

    data = json.loads(payload)
    data["instance_id"] = "other"
    bad = __import__("base64").b64encode(json.dumps(data).encode()).decode()
    assert decode_sync_token(bad, db.instance_id()) == {
        "local_seq": 0,
        "raw_kobo_store_token": "store-token",
    }
    assert decode_sync_token("not-json", db.instance_id()) == {
        "local_seq": 0,
        "raw_kobo_store_token": "",
    }
