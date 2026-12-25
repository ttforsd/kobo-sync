from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.kepub_builder import build_kepub_file, content_hash, render_chapter_xhtml
from app.main import create_app


@pytest.fixture
def app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        kobo_auth_token="admin-token",
        proxy_official_kobo=False,
        fetch_mode="http",
        admin_username="admin",
        admin_password="adminpass",
    )
    return create_app(settings, start_background=False)


def login(app, username="admin", password="adminpass"):
    c = TestClient(app)
    r = c.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def make_built_book(app, user_id: int, book_id: str, source: str, title: str):
    db = app.state.db
    settings = app.state.settings
    inserted = db.insert_book(book_id, source, title, "Author", user_id=user_id)
    canonical_id = inserted["id"]
    xhtml = render_chapter_xhtml(canonical_id, 1, "第1章", ["第一段。"])
    db.stage_chapter(canonical_id, 1, source + "1.html", "第1章", "<p>第一段。</p>", xhtml, content_hash(xhtml), 1)
    chapters = db.get_chapters(canonical_id)
    out = settings.books_dir / f"{canonical_id}.kepub"
    build_kepub_file(db.get_book(canonical_id), chapters, None, out)
    db.publish_book(canonical_id, str(out), "rev-1", 1)
    return db.get_book_for_user(user_id, canonical_id)


def add_user(app, admin_client, username, password="pass1234", is_admin=False):
    data = {"username": username, "password": password}
    if is_admin:
        data["is_admin"] = "1"
    r = admin_client.post("/admin/users", data=data, follow_redirects=False)
    assert r.status_code == 303
    user = app.state.db.get_user_by_username(username)
    assert user is not None
    return user


def test_login_required_and_admin_hidden(app):
    anon = TestClient(app)
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert anon.get("/login").status_code == 200
    bad = anon.post("/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False)
    assert bad.status_code == 400
    adm = login(app)
    home = adm.get("/")
    assert home.status_code == 200
    assert 'href="/admin"' not in home.text  # hidden from main UI
    admin_page = adm.get("/admin")
    assert admin_page.status_code == 200
    assert "Admin Panel" in admin_page.text
    # Logout clears session.
    out = adm.post("/logout", follow_redirects=False)
    assert out.status_code == 303
    assert adm.get("/", follow_redirects=False).status_code == 303


def test_admin_can_create_users_and_permissions_apply(app):
    adm = login(app)
    bob = add_user(app, adm, "bob", "bobpass")
    assert not bob["is_admin"]
    page = adm.get("/admin")
    assert "bob" in page.text and f"/kobo/{bob['kobo_token']}" in page.text

    bob_client = login(app, "bob", "bobpass")
    assert bob_client.get("/", follow_redirects=False).status_code == 200
    # Admin page is hidden: 404 for non-admin, not a redirect/forbidden page.
    assert bob_client.get("/admin").status_code == 404
    assert 'href="/admin"' not in bob_client.get("/").text

    # Admin cannot delete self; can delete bob.
    r = adm.post(f"/admin/users/{app.state.bootstrap_admin['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert app.state.db.get_user(int(app.state.bootstrap_admin["id"])) is not None

    # Regenerate bob's Kobo token invalidates the old endpoint token.
    old_token = bob["kobo_token"]
    r = adm.post(f"/admin/users/{bob['id']}/token", follow_redirects=False)
    assert r.status_code == 303
    new_bob = app.state.db.get_user(int(bob["id"]))
    assert new_bob["kobo_token"] != old_token
    assert bob_client.get(f"/kobo/{old_token}/v1/initialization").status_code == 401
    assert bob_client.get(f"/kobo/{new_bob['kobo_token']}/v1/initialization").status_code == 200

    # Reset password.
    r = adm.post(f"/admin/users/{bob['id']}/password", data={"new_password": "newpass"}, follow_redirects=False)
    assert r.status_code == 303
    anon = TestClient(app)
    assert anon.post("/login", data={"username": "bob", "password": "bobpass"}, follow_redirects=False).status_code == 400
    assert anon.post("/login", data={"username": "bob", "password": "newpass"}, follow_redirects=False).status_code == 303


def test_per_user_library_sync_and_reading_state_isolation(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    bob = add_user(app, adm, "bob", "bobpass")
    bob_id = int(bob["id"])
    admin_book = make_built_book(
        app, admin_id, "admin-book", "https://www.twbook.cc/01011188/", "Admin Book"
    )
    # A different book added by bob stays isolated from admin's book.
    bob_book = make_built_book(
        app, bob_id, "bob-book", "https://www.twbook.cc/02222222/", "Bob Book"
    )
    admin_token = app.state.settings.kobo_auth_token
    bob_token = bob["kobo_token"]

    def sync_ids(token, sync_token=None):
        headers = {"x-kobo-synctoken": sync_token} if sync_token else {}
        r = TestClient(app).get(f"/kobo/{token}/v1/library/sync", headers=headers)
        assert r.status_code == 200, r.text
        ids = []
        for item in r.json():
            entry = item.get("NewEntitlement") or item.get("ChangedEntitlement")
            if entry:
                ids.append(entry["BookEntitlement"]["Id"])
        return ids, r.headers["x-kobo-synctoken"]

    admin_ids, admin_tok = sync_ids(admin_token)
    assert admin_ids == [admin_book["id"]]
    bob_ids, bob_tok = sync_ids(bob_token)
    assert bob_ids == [bob_book["id"]]

    # Cross-user Kobo routes are 404 with the other user's valid token.
    assert TestClient(app).get(f"/kobo/{bob_token}/v1/library/{admin_book['id']}/metadata").status_code == 404
    assert TestClient(app).get(f"/kobo/{bob_token}/download/{admin_book['id']}/rev-1.kepub").status_code == 404
    assert TestClient(app).get(f"/kobo/{bob_token}/v1/library/{admin_book['id']}/state").status_code == 404

    # Reading state is isolated to the owning book/user.
    state_payload = {
        "ReadingStates": [
            {
                "StatusInfo": {"Status": "Reading", "TimesStartedReading": 1},
                "CurrentBookmark": {"ProgressPercent": 25, "Location": {"Source": "kobo.1.1"}},
                "Statistics": {},
            }
        ]
    }
    r = TestClient(app).put(f"/kobo/{bob_token}/v1/library/{bob_book['id']}/state", json=state_payload)
    assert r.status_code == 200
    bob_state = TestClient(app).get(f"/kobo/{bob_token}/v1/library/{bob_book['id']}/state").json()[0]
    assert bob_state["CurrentBookmark"]["ProgressPercent"] == 25
    admin_state = TestClient(app).get(f"/kobo/{admin_token}/v1/library/{admin_book['id']}/state").json()[0]
    assert admin_state["StatusInfo"]["Status"] == "ReadyToRead"

    # UI library isolation.
    bob_client = login(app, "bob", "bobpass")
    bob_lib = bob_client.get("/library").text
    assert "Bob Book" in bob_lib and "Admin Book" not in bob_lib
    admin_lib = adm.get("/library").text
    assert "Admin Book" in admin_lib and "Bob Book" not in admin_lib
    assert bob_client.get(f"/books/{admin_book['id']}/download").status_code == 404

    # Covers are user-scoped too.
    cover = app.state.settings.covers_dir / f"{admin_book['id']}.jpg"
    Image.new("RGB", (60, 80), (100, 50, 20)).save(cover, "JPEG")
    app.state.db.set_book_cover(admin_book["id"], str(cover))
    assert TestClient(app).get(f"/kobo/{admin_token}/{admin_book['id']}/300/450/false/image.jpg").status_code == 200
    assert TestClient(app).get(f"/kobo/{bob_token}/{admin_book['id']}/300/450/false/image.jpg").status_code == 404

    # Deleting bob removes his books/files but not admin's.
    r = adm.post(f"/admin/users/{bob_id}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert app.state.db.get_user(bob_id) is None
    assert app.state.db.get_book(bob_book["id"]) is None
    assert app.state.db.get_book(admin_book["id"]) is not None
    assert not (app.state.settings.books_dir / f"{bob_book['id']}.kepub").exists()
    assert TestClient(app).get(f"/kobo/{bob_token}/v1/library/sync").status_code == 401


def test_ui_add_book_is_scoped_to_logged_in_user(app):
    adm = login(app)
    bob = add_user(app, adm, "bob", "bobpass")
    bob_client = login(app, "bob", "bobpass")
    r = bob_client.post(
        "/books",
        data={"url": "https://www.twbook.cc/0109999999/", "next": "/library"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    bob_book = app.state.db.get_book_by_source("https://www.twbook.cc/0109999999/", user_id=int(bob["id"]))
    assert bob_book is not None
    assert bob_book["user_id"] == int(bob["id"])
    assert app.state.db.get_book_by_source(
        "https://www.twbook.cc/0109999999/", user_id=int(app.state.bootstrap_admin["id"])
    ) is None
    # Admin sees bob's book in admin overview.
    assert "0109999999" in adm.get("/admin").text or "https://www.twbook.cc/0109999999/" in adm.get("/admin").text


def test_two_users_share_one_canonical_book_end_to_end(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    bob = add_user(app, adm, "bob", "bobpass")
    bob_id = int(bob["id"])
    bob_client = login(app, "bob", "bobpass")
    db = app.state.db
    settings = app.state.settings
    source = "https://www.twbook.cc/03333333/"

    r = adm.post("/books", data={"url": source}, follow_redirects=False)
    assert r.status_code == 303
    admin_view = db.get_book_by_source(source, user_id=admin_id)
    canonical_id = admin_view["id"]

    # The shared content is staged/built once.
    xhtml = render_chapter_xhtml(canonical_id, 1, "第1章", ["第一段。"])
    db.stage_chapter(canonical_id, 1, source + "1.html", "第1章", "<p>第一段。</p>", xhtml, content_hash(xhtml), 1)
    out = settings.books_dir / f"{canonical_id}.kepub"
    build_kepub_file(db.get_book(canonical_id), db.get_chapters(canonical_id), None, out)
    db.publish_book(canonical_id, str(out), "rev-1", 1)

    # Bob adds the same source URL via the UI: joins the canonical book.
    r = bob_client.post("/books", data={"url": source}, follow_redirects=False)
    assert r.status_code == 303
    bob_view = db.get_book_by_source(source, user_id=bob_id)
    assert bob_view["id"] == canonical_id
    assert bob_view["entitlement_id"] == canonical_id
    assert len(db.list_canonical_books()) == 1
    assert db.count_memberships(canonical_id) == 2

    # Both devices receive the same book; each user's sync is independent.
    admin_sync = TestClient(app).get(f"/kobo/{settings.kobo_auth_token}/v1/library/sync").json()
    bob_sync = TestClient(app).get(f"/kobo/{bob['kobo_token']}/v1/library/sync").json()
    assert [e["NewEntitlement"]["BookEntitlement"]["Id"] for e in admin_sync] == [canonical_id]
    assert [e["NewEntitlement"]["BookEntitlement"]["Id"] for e in bob_sync] == [canonical_id]

    # Bob reads; admin's reading state stays untouched on the same book.
    put = TestClient(app).put(
        f"/kobo/{bob['kobo_token']}/v1/library/{canonical_id}/state",
        json={"ReadingStates": [{"StatusInfo": {"Status": "Reading"}, "CurrentBookmark": {"ProgressPercent": 40}}]},
    )
    assert put.status_code == 200
    bob_state = TestClient(app).get(f"/kobo/{bob['kobo_token']}/v1/library/{canonical_id}/state").json()[0]
    admin_state = TestClient(app).get(f"/kobo/{settings.kobo_auth_token}/v1/library/{canonical_id}/state").json()[0]
    assert bob_state["CurrentBookmark"]["ProgressPercent"] == 40
    assert admin_state["StatusInfo"]["Status"] == "ReadyToRead"

    # Bob deletes from device: only his membership is removed; shared content stays.
    assert TestClient(app).delete(f"/kobo/{bob['kobo_token']}/v1/library/{canonical_id}").status_code == 204
    assert db.get_book(canonical_id)["built_at"] is not None
    assert db.get_book_for_user(admin_id, canonical_id) is not None
    assert db.get_book_for_user(bob_id, canonical_id) is None
    assert out.is_file()
    assert TestClient(app).get(
        f"/kobo/{bob['kobo_token']}/download/{canonical_id}/rev-1.kepub"
    ).status_code == 404
    assert TestClient(app).get(
        f"/kobo/{settings.kobo_auth_token}/download/{canonical_id}/rev-1.kepub"
    ).status_code == 200

    # Bob re-adds: the shared built content is reused, no rescrape required.
    r = bob_client.post("/books", data={"url": source}, follow_redirects=False)
    assert r.status_code == 303
    restored = db.get_book_for_user(bob_id, canonical_id)
    assert restored["built_at"] is not None and restored["created_seq"] is not None
    assert out.is_file()
    bob_sync2 = TestClient(app).get(f"/kobo/{bob['kobo_token']}/v1/library/sync").json()
    assert any(item.get("NewEntitlement", {}).get("BookEntitlement", {}).get("Id") == canonical_id for item in bob_sync2)

    # Deleting bob as admin does not touch the book shared with admin.
    adm.post(f"/admin/users/{bob_id}/delete", follow_redirects=False)
    assert db.get_book(canonical_id) is not None
    assert out.is_file()
    assert db.count_memberships(canonical_id) == 1


def test_refresh_guard_and_cancel_pending_when_no_users_left(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    db = app.state.db
    manager = app.state.scrape_manager
    manager._queue = asyncio.Queue()

    book = make_built_book(
        app, admin_id, "built-book", "https://www.twbook.cc/04444444/", "Built Book"
    )
    canonical_id = book["id"]
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = db.get_user_by_username("bob")

    # While updating, Refresh Now neither duplicates work nor overwrites status.
    db.set_book_status(canonical_id, "scraping", None)
    manager._running.add(canonical_id)
    r = adm.post(f"/books/{canonical_id}/refresh", follow_redirects=False)
    assert r.status_code == 303
    assert "msg=msg.book_refresh_already" in r.headers["location"]
    assert not manager.is_pending(canonical_id)
    assert db.get_book(canonical_id)["status"] == "scraping"
    manager._running.discard(canonical_id)

    # Refresh an idle built book -> pending queued refresh.
    db.set_book_status(canonical_id, "ready", None)
    r = adm.post(f"/books/{canonical_id}/refresh", follow_redirects=False)
    assert r.status_code == 303 and "msg=msg.book_refresh_queued" in r.headers["location"]
    assert manager.is_pending(canonical_id)
    assert db.get_book(canonical_id)["status"] == "queued"
    # A second click while pending does not add another job.
    r = adm.post(f"/books/{canonical_id}/refresh", follow_redirects=False)
    assert "msg=msg.book_refresh_already" in r.headers["location"]
    assert manager.worker_status()["pending"] == 1

    # Bob joins the same shared book; admin deleting their membership alone
    # leaves the pending refresh in place.
    bob_client = login(app, "bob", "bobpass")
    r = bob_client.post(
        "/books",
        data={"url": "https://www.twbook.cc/04444444/"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = adm.post(f"/books/{canonical_id}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert manager.is_pending(canonical_id)
    assert db.count_memberships(canonical_id, active_only=True) == 1

    # Bob's device deletion removes the last active membership: pending scrape
    # is cancelled and the previously built book returns to ready.
    d = TestClient(app).delete(
        f"/kobo/{bob['kobo_token']}/v1/library/{canonical_id}"
    )
    assert d.status_code == 204
    assert not manager.is_pending(canonical_id)
    assert manager.worker_status()["pending"] == 0
    assert db.get_book(canonical_id)["status"] == "ready"


def test_admin_user_delete_cancels_pending_scrape_and_purges_orphan(app):
    adm = login(app)
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = app.state.db.get_user_by_username("bob")
    db = app.state.db
    manager = app.state.scrape_manager
    manager._queue = asyncio.Queue()

    inserted = db.insert_book(
        "bob-pending",
        "https://www.twbook.cc/05555555/",
        "Pending Book",
        user_id=int(bob["id"]),
    )
    book_id = inserted["id"]
    assert manager.enqueue(book_id) is True
    r = adm.post(f"/admin/users/{bob['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert not manager.is_pending(book_id)
    assert db.get_book(book_id) is None


def test_library_view_has_filters_and_friendly_cards(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    db = app.state.db
    make_built_book(app, admin_id, "ready-book", "https://www.twbook.cc/06111111/", "Ready Novel")
    db.insert_book(
        "queued-book", "https://www.twbook.cc/06222222/", "Queued Novel", user_id=admin_id
    )
    db.insert_book(
        "attention-book", "https://www.twbook.cc/06333333/", "Attention Novel", user_id=admin_id
    )
    db.set_book_status("attention-book", "waiting_challenge", "verification needed")

    page = adm.get("/library")
    assert page.status_code == 200
    assert "library-filters" in page.text
    assert "Ready Novel" in page.text and "Queued Novel" in page.text
    assert 'href="/library?filter=ready"' in page.text
    assert 'href="/library?filter=preparing"' in page.text
    assert "library-progress" in page.text

    ready = adm.get("/library?filter=ready").text
    assert "Ready Novel" in ready and "Queued Novel" not in ready
    preparing = adm.get("/library?filter=preparing").text
    assert "Queued Novel" in preparing and "Ready Novel" not in preparing
    attention = adm.get("/library?filter=attention").text
    assert "Attention Novel" in attention and "Ready Novel" not in attention
    # Unknown filters fall back to the full library.
    fallback = adm.get("/library?filter=bogus").text
    assert "Ready Novel" in fallback and "Queued Novel" in fallback


def test_admin_can_download_any_book_and_statistics_include_downloads(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = app.state.db.get_user_by_username("bob")
    bob_id = int(bob["id"])
    db = app.state.db

    # Built book owned by bob, then removed by bob -> canonical book has no active users.
    orphan = make_built_book(
        app, bob_id, "orphan-book", "https://www.twbook.cc/07111111/", "Orphan Book"
    )
    db.soft_delete_book(orphan["id"], bob_id)
    # Another built book still owned by bob.
    active = make_built_book(
        app, bob_id, "active-book", "https://www.twbook.cc/07222222/", "Active Book"
    )

    page = adm.get("/admin").text
    assert "Orphan Book" in page and "Active Book" in page
    assert "No active users" in page
    assert f'href="/admin/books/{orphan["id"]}/download"' in page
    assert f'href="/admin/books/{active["id"]}/download"' in page
    assert "Shared books" in page and "Active memberships" in page
    assert "Ready books" in page and "Being prepared" in page
    assert "Downloads" in page and "Chapters" in page

    for book in (orphan, active):
        r = adm.get(f"/admin/books/{book['id']}/download")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/epub+zip")
        assert f"{book['id']}.kepub.epub" in r.headers["content-disposition"]

    events = db.list_sync_events(user_id=admin_id)
    assert events[0]["event_type"] == "admin_download"
    assert events[0]["detail"]["book_id"] == active["id"]
    after = adm.get("/admin").text
    assert "Admin download" in after
    assert "Downloads (Kobo + admin)" in after
    assert "2 (2 Admin download)" in after

    # Non-admin users cannot use the admin download route.
    bob_client = login(app, "bob", "bobpass")
    assert bob_client.get(f"/admin/books/{active['id']}/download").status_code == 404


def test_admin_can_delete_books_with_confirmation(app):
    adm = login(app)
    admin_id = int(app.state.bootstrap_admin["id"])
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = app.state.db.get_user_by_username("bob")
    bob_id = int(bob["id"])
    db = app.state.db
    settings = app.state.settings
    manager = app.state.scrape_manager
    manager._queue = asyncio.Queue()

    book = make_built_book(
        app, bob_id, "delete-book", "https://www.twbook.cc/08111111/", "Delete Me"
    )
    book_id = book["id"]
    kepub_path = Path(book["kepub_path"])
    cover_path = settings.covers_dir / f"{book_id}.jpg"
    Image.new("RGB", (60, 80), (100, 50, 20)).save(cover_path, "JPEG")
    db.set_book_cover(book_id, str(cover_path))
    db.put_reading_state(bob_id, book_id, "{}", "Reading", 10.0, None)

    page = adm.get("/admin").text
    assert f'action="/admin/books/{book_id}/delete"' in page
    assert 'data-confirm="Delete “Delete Me” for all users?' in page

    # Non-admin cannot delete admin-panel books.
    bob_client = login(app, "bob", "bobpass")
    assert bob_client.post(f"/admin/books/{book_id}/delete").status_code == 404
    assert db.get_book(book_id) is not None

    # Deleting a pending queued book also cancels its queued scrape.
    pending = db.insert_book(
        "pending-delete",
        "https://www.twbook.cc/08222222/",
        "Pending Delete",
        user_id=bob_id,
    )
    assert manager.enqueue(pending["id"]) is True
    r = adm.post(f"/admin/books/{pending['id']}/delete", follow_redirects=False)
    assert r.status_code == 303 and "msg=msg.admin_book_deleted" in r.headers["location"]
    assert not manager.is_pending(pending["id"])
    assert db.get_book(pending["id"]) is None

    # Deleting a built book removes it for all users, its files and reading state.
    r = adm.post(f"/admin/books/{book_id}/delete", follow_redirects=False)
    assert r.status_code == 303 and "msg=msg.admin_book_deleted" in r.headers["location"]
    assert db.get_book(book_id) is None
    assert db.count_memberships(book_id) == 0
    assert db.get_reading_state(bob_id, book_id) is None
    assert not kepub_path.exists()
    assert not cover_path.exists()
    assert "Delete Me" not in bob_client.get("/library").text

    after = adm.get(r.headers["location"]).text
    assert "Deleted “Delete Me”." in after
    events = db.list_sync_events(user_id=admin_id)
    assert events[0]["event_type"] == "admin_delete_book"
    assert events[0]["detail"]["book_id"] == book_id
    assert events[0]["detail"]["members"] == 1
    assert "Admin delete" in after
