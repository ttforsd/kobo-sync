from __future__ import annotations

import base64
import gzip
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import httpx

from app import kobo_api
from app.config import Settings
from app.kepub_builder import build_kepub_file, content_hash, render_chapter_xhtml
from app.main import create_app


@pytest.fixture
def app_settings(tmp_path):
    return Settings(
        data_dir=tmp_path,
        kobo_auth_token="tok",
        proxy_official_kobo=False,
        fetch_mode="http",
        admin_username="admin",
        admin_password="adminpass",
    )


@pytest.fixture
def app(app_settings):
    return create_app(app_settings, start_background=False)


@pytest.fixture
def client(app):
    c = TestClient(app)
    r = c.post(
        "/login",
        data={"username": "admin", "password": "adminpass"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return c


def make_built_book(
    app,
    book_id="book-1",
    source="https://www.twbook.cc/01011188/",
    title="重生之天下我有",
    user_id=None,
):
    db = app.state.db
    settings = app.state.settings
    if user_id is None:
        user_id = int(app.state.bootstrap_admin["id"])
    inserted = db.insert_book(book_id, source, title, "風橙雪", user_id=user_id)
    book_id = inserted["id"]
    xhtml = render_chapter_xhtml(book_id, 1, "第1章 測試", ["春花秋月何時了？", "往事知多少。"])
    db.stage_chapter(
        book_id,
        1,
        "https://www.twbook.cc/01011188/1.html",
        "第1章 測試",
        "<p>春花秋月何時了？</p>",
        xhtml,
        content_hash(xhtml),
        1,
    )
    chapters = db.get_chapters(book_id)
    out = settings.books_dir / f"{book_id}.kepub"
    build_kepub_file(db.get_book(book_id), chapters, None, out)
    db.publish_book(book_id, str(out), "rev-1", 1)
    return db.get_book(book_id)


def test_initialization_and_auth(client):
    r = client.get("/kobo/tok/v1/initialization")
    assert r.status_code == 200
    assert r.headers["x-kobo-apitoken"] == "e30="
    res = r.json()["Resources"]
    assert res["image_host"] == "http://testserver"
    assert res["library_sync"] == "http://testserver/kobo/tok/v1/library/sync"
    assert "{ImageId}" in res["image_url_template"]
    assert "{width}" in res["image_url_template"]
    assert client.get("/kobo/wrong/v1/initialization").status_code == 401
    assert client.get("/kobo/tok").status_code == 200
    assert client.get("/kobo/tok").json() == {}
    assert client.post("/kobo/tok/v1/auth/device", json={"UserKey": "u"}).status_code == 200
    assert client.post("/kobo/tok/v1/auth/refresh", json={}).status_code == 200
    assert client.get("/kobo/tok/v1/products/whatever").status_code == 404  # proxy disabled

    # Local store stubs keep the device startup sequence moving without
    # forwarding local dummy credentials to the official store.
    assert client.get("/kobo/tok/v1/user/profile").json() == {}
    assert client.get("/kobo/tok/v1/user/loyalty/benefits").json() == {"Benefits": {}}
    assert client.get("/kobo/tok/v1/products/books/subscriptions").json() == {}
    assert client.get("/kobo/tok/v1/deals").json() == {}
    gettests = client.post(
        "/kobo/tok/v1/analytics/gettests",
        json={},
        headers={"X-Kobo-userkey": "device-user"},
    )
    assert gettests.json() == {"Result": "Success", "TestKey": "device-user", "Tests": {}}


def test_sync_metadata_download_and_state_flow(app, client):
    book = make_built_book(app)
    book_id = book["id"]

    r = client.get("/kobo/tok/v1/library/sync")
    assert r.status_code == 200
    entries = r.json()
    assert len(entries) == 1
    ent = entries[0]["NewEntitlement"]
    assert ent["BookEntitlement"]["Id"] == book_id
    assert ent["BookEntitlement"]["RevisionId"] == "rev-1"
    assert ent["BookEntitlement"]["Status"] == "Active"
    assert ent["BookMetadata"]["Language"] == "zh-TW"
    url = ent["BookMetadata"]["DownloadUrls"][0]["Url"]
    assert f"/kobo/tok/download/{book_id}/rev-1.kepub" in url
    assert ent["ReadingState"]["StatusInfo"]["Status"] == "ReadyToRead"
    token = r.headers["x-kobo-synctoken"]
    payload = json.loads(base64.b64decode(token))
    assert payload["v"] == 1 and payload["local_seq"] == 1

    # Cursor advanced -> empty second sync.
    r2 = client.get("/kobo/tok/v1/library/sync", headers={"x-kobo-synctoken": token})
    assert r2.status_code == 200 and r2.json() == []

    # Official first-sync token accepted.
    r_off = client.get("/kobo/tok/v1/library/sync", headers={"x-kobo-synctoken": "YWJj.ZGVm"})
    assert r_off.status_code == 200
    off_payload = json.loads(base64.b64decode(r_off.headers["x-kobo-synctoken"]))
    assert off_payload["raw_kobo_store_token"] == "YWJj.ZGVm"

    # Metadata returns list with matching metadata.
    m = client.get(f"/kobo/tok/v1/library/{book_id}/metadata")
    assert m.status_code == 200
    assert isinstance(m.json(), list) and m.json()[0]["EntitlementId"] == book_id

    # Download.
    d = client.get(f"/kobo/tok/download/{book_id}/rev-1.kepub")
    assert d.status_code == 200
    assert d.headers["content-type"].startswith("application/epub+zip")
    assert ".kepub.epub" in d.headers["content-disposition"]
    assert client.get(f"/kobo/tok/download/{book_id}/wrong.kepub").status_code == 404

    # State GET default and PUT round-trip.
    sg = client.get(f"/kobo/tok/v1/library/{book_id}/state")
    assert sg.status_code == 200 and isinstance(sg.json(), list)
    assert sg.json()[0]["StatusInfo"]["Status"] == "ReadyToRead"

    raw_state = {
        "EntitlementId": book_id,
        "StatusInfo": {"Status": "Reading", "TimesStartedReading": 2, "LastModified": "2026-01-01T00:00:00Z"},
        "Statistics": {"SpentReadingMinutes": 10, "RemainingTimeMinutes": 30},
        "CurrentBookmark": {
            "ProgressPercent": 12.5,
            "ContentSourceProgressPercent": 12,
            "Location": {"Value": "x", "Type": "KoboSpan", "Source": "kobo.1.1"},
        },
        "LastModified": "1999-01-01T00:00:00Z",
    }
    put = client.put(
        f"/kobo/tok/v1/library/{book_id}/state",
        json={"ReadingStates": [raw_state]},
    )
    assert put.status_code == 200
    body = put.json()
    assert body["RequestResult"] == "Success"
    ur = body["UpdateResults"][0]
    assert ur["EntitlementId"] == book_id
    assert set(["CurrentBookmarkResult", "StatisticsResult", "StatusInfoResult", "LastModified", "PriorityTimestamp"]) <= set(ur)

    admin_id = int(app.state.bootstrap_admin["id"])
    state_row = app.state.db.get_reading_state(admin_id, book_id)
    assert json.loads(state_row["raw_state_json"]) == raw_state  # raw stored verbatim
    assert state_row["status"] == "Reading"
    assert state_row["progress_percent"] == 12.5
    assert state_row["last_read_time"] == ur["LastModified"]
    assert state_row["last_read_time"] != "1999-01-01T00:00:00Z"  # server receipt time

    sg2 = client.get(f"/kobo/tok/v1/library/{book_id}/state")
    assert sg2.status_code == 200
    st = sg2.json()[0]
    assert st["EntitlementId"] == book_id
    assert st["StatusInfo"]["Status"] == "Reading"
    assert st["CurrentBookmark"]["ProgressPercent"] == 12.5
    assert st["CurrentBookmark"]["Location"]["Source"] == "kobo.1.1"
    assert st["Statistics"]["SpentReadingMinutes"] == 10

    # State change is emitted as separate ChangedReadingState exactly once.
    r3 = client.get("/kobo/tok/v1/library/sync", headers={"x-kobo-synctoken": token})
    assert r3.status_code == 200
    items = r3.json()
    changed_states = [i for i in items if "ChangedReadingState" in i]
    assert len(changed_states) == 1
    assert changed_states[0]["ChangedReadingState"]["ReadingState"]["StatusInfo"]["Status"] == "Reading"
    token3 = r3.headers["x-kobo-synctoken"]

    # New publish -> ChangedEntitlement, created_seq stable, state not re-sent (not changed since token3).
    app.state.db.publish_book(book_id, str(app.state.settings.books_dir / f"{book_id}.kepub"), "rev-2", 1)
    r4 = client.get("/kobo/tok/v1/library/sync", headers={"x-kobo-synctoken": token3})
    items4 = r4.json()
    assert len(items4) == 1
    changed = items4[0]["ChangedEntitlement"]
    assert changed["BookEntitlement"]["RevisionId"] == "rev-2"
    assert "ReadingState" not in changed
    token4 = r4.headers["x-kobo-synctoken"]

    # Malformed state PUT -> 400.
    assert client.put(f"/kobo/tok/v1/library/{book_id}/state", json={"x": 1}).status_code == 400

    # Device delete -> 204 and sync emits IsRemoved.
    dele = client.delete(f"/kobo/tok/v1/library/{book_id}")
    assert dele.status_code == 204
    membership = app.state.db.get_membership(int(app.state.bootstrap_admin["id"]), book_id)
    assert membership["removed_at"]
    # Shared canonical content is kept while another member could still exist.
    assert app.state.db.get_book(book_id)["built_at"] is not None
    r5 = client.get("/kobo/tok/v1/library/sync", headers={"x-kobo-synctoken": token4})
    removed = r5.json()[0]["ChangedEntitlement"]
    assert removed["BookEntitlement"]["IsRemoved"] is True
    assert removed["BookEntitlement"]["Status"] == "Active"
    assert removed["BookMetadata"]["DownloadUrls"] == []
    assert client.get(f"/kobo/tok/download/{book_id}/rev-2.kepub").status_code == 404
    assert client.get(f"/kobo/tok/v1/library/{book_id}/metadata").status_code == 404

    # UI add same URL restores existing row/id.
    rr = client.post("/books", data={"url": "https://www.twbook.cc/01011188/"}, follow_redirects=False)
    assert rr.status_code == 303
    restored = app.state.db.get_book_for_user(int(app.state.bootstrap_admin["id"]), book_id)
    assert restored["removed_at"] is None and restored["deleted_at"] is None
    assert restored["created_seq"] is not None
    assert restored["built_at"] is not None  # shared built content reused


def test_cover_and_ui_and_add(app, client):
    book = make_built_book(app)
    cover_path = app.state.settings.covers_dir / f"{book['id']}.jpg"
    Image.new("RGB", (200, 300), (120, 90, 60)).save(cover_path, "JPEG")
    app.state.db.set_book_cover(book["id"], str(cover_path))

    r = client.get(f"/kobo/tok/{book['id']}/300/450/false/image.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    r2 = client.get(f"/kobo/tok/{book['id']}/300/450/gray/true/image.jpg")
    assert r2.status_code == 200 and r2.headers["content-type"] == "image/jpeg"
    assert client.get("/kobo/tok/unknown-id/300/450/false/image.jpg").status_code == 404

    home = client.get("/")
    assert home.status_code == 200
    assert "重生之天下我有" in home.text
    for path in ("/add", "/progress", "/library"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert 'href="/library"' in resp.text and 'href="/progress"' in resp.text
        assert 'href="/add"' in resp.text and 'href="/"' in resp.text
        assert 'action="/books"' in resp.text and 'name="url"' in resp.text
    assert "Progress" in client.get("/progress").text
    lib = client.get("/library")
    assert lib.text.count("book-card") >= 1
    assert "https://www.twbook.cc/01011188/" in lib.text
    assert 'rel="noopener noreferrer"' in lib.text
    assert client.post("/books", data={"url": "https://example.com/01011188/"}, follow_redirects=False).status_code == 303
    assert app.state.db.get_book_by_source("https://www.twbook.cc/0109999999/") is None
    # valid add via chapter URL resolves to the canonical book root
    rr = client.post("/books", data={"url": "https://www.twbook.cc/0109999999/37.html"}, follow_redirects=False)
    assert rr.status_code == 303
    added = app.state.db.get_book_by_source("https://www.twbook.cc/0109999999/")
    assert added is not None and added["status"] == "queued"
    # duplicate add is rejected, not duplicated
    rr2 = client.post("/books", data={"url": "https://www.twbook.cc/0109999999/"}, follow_redirects=False)
    assert rr2.status_code == 303
    assert len([b for b in app.state.db.list_books(active_only=False) if b["id"] == added["id"]]) == 1


# --------------------------------------------------- dual-auth official proxy


def make_proxy_app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        kobo_auth_token="tok",
        proxy_official_kobo=True,
        fetch_mode="http",
        admin_username="admin",
        admin_password="adminpass",
    )
    return create_app(settings, start_background=False)


def test_initialization_preserves_official_session_and_falls_back(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    calls = []

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        calls.append((method, path, dict(request.headers)))
        return httpx.Response(
            200,
            json={
                "Resources": {
                    "some_official_feature": True,
                    "image_host": "https://images.kobo.com",
                    "library_sync": "https://storeapi.kobo.com/v1/library/sync",
                },
                "StoreSession": {"renew": True},
            },
            headers={
                "x-kobo-apitoken": "official-api-token",
                "x-kobo-userkey": "official-user-key",
            },
        )

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)

    r = client.get(
        "/kobo/tok/v1/initialization",
        headers={
            "Authorization": "Bearer official-bearer",
            "x-kobo-deviceid": "device-1",
            "x-kobo-apitoken": "previous-official-token",
        },
    )
    assert r.status_code == 200
    assert r.headers["x-kobo-apitoken"] == "official-api-token"
    assert r.headers["x-kobo-userkey"] == "official-user-key"
    resources = r.json()["Resources"]
    assert resources["some_official_feature"] is True
    assert resources["image_host"] == "http://testserver"
    assert resources["library_sync"] == "http://testserver/kobo/tok/v1/library/sync"
    assert r.json()["StoreSession"] == {"renew": True}
    method, path, forwarded = calls[0]
    assert (method, path) == ("GET", "/v1/initialization")
    assert forwarded["authorization"] == "Bearer official-bearer"
    assert forwarded["x-kobo-deviceid"] == "device-1"
    assert forwarded["x-kobo-apitoken"] == "previous-official-token"

    # Rejected upstream (no valid official account): local token + resources.
    async def reject(request, method, path, *, body=None, extra_headers=None):
        return httpx.Response(403, json={"error": "forbidden"})

    monkeypatch.setattr(kobo_api, "_forward_to_store", reject)
    fallback = client.get("/kobo/tok/v1/initialization")
    assert fallback.status_code == 200
    assert fallback.headers["x-kobo-apitoken"] == "e30="
    assert fallback.json()["Resources"]["image_host"] == "http://testserver"

    # Upstream outage also falls back locally.
    async def offline(request, method, path, *, body=None, extra_headers=None):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(kobo_api, "_forward_to_store", offline)
    offline_headers = {"Authorization": "Bearer official-bearer"}
    down = client.get("/kobo/tok/v1/initialization", headers=offline_headers)
    assert down.status_code == 200
    assert down.headers["x-kobo-apitoken"] == "e30="


def test_auth_endpoints_proxy_official_tokens_with_dummy_fallback(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    seen = []

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        seen.append((method, path, body))
        if path == "/v1/auth/device" and len(seen) == 1:
            return httpx.Response(
                200,
                json={
                    "AccessToken": "official-access",
                    "RefreshToken": "official-refresh",
                    "TokenType": "Bearer",
                    "TrackingId": "official-tracking",
                    "UserKey": "device-user",
                },
                headers={"x-kobo-apitoken": "rotated-api-token"},
            )
        if path == "/v1/auth/refresh":
            return httpx.Response(401, json={"error": "invalid_refresh_token"})
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)

    device = client.post(
        "/kobo/tok/v1/auth/device",
        json={"UserKey": "device-user"},
        headers={"Authorization": "Bearer old-official"},
    )
    assert device.status_code == 200
    assert device.json()["AccessToken"] == "official-access"
    assert device.headers["x-kobo-apitoken"] == "rotated-api-token"
    assert seen[0][0] == "POST" and seen[0][1] == "/v1/auth/device"
    assert b"device-user" in seen[0][2]

    rejected = client.post("/kobo/tok/v1/auth/refresh", json={"UserKey": "refresh-user"})
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["AccessToken"] and body["AccessToken"] != "official-access"
    assert body["RefreshToken"] and body["UserKey"] == "refresh-user"

    offline = client.post("/kobo/tok/v1/auth/device", json={"UserKey": "offline-user"})
    assert offline.status_code == 200
    assert offline.json()["AccessToken"] and offline.json()["UserKey"] == "offline-user"


def test_startup_endpoints_proxy_when_valid_and_fall_back_locally(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    calls = []

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        calls.append((method, path, dict(request.headers)))
        if path == "/v1/user/profile":
            return httpx.Response(
                200,
                json={"UserId": "official-user"},
                headers={"x-kobo-userkey": "official-key"},
            )
        if path == "/v1/deals":
            return httpx.Response(403, json={"error": "forbidden"})
        if path == "/v1/user/loyalty/benefits":
            raise httpx.ConnectError("offline")
        if path == "/v1/analytics/gettests":
            return httpx.Response(403, json={"error": "forbidden"})
        raise AssertionError(f"unexpected proxy path {path}")

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)

    profile = client.get(
        "/kobo/tok/v1/user/profile",
        headers={"Authorization": "Bearer official", "x-kobo-apitoken": "official-token"},
    )
    assert profile.status_code == 200
    assert profile.json() == {"UserId": "official-user"}
    assert profile.headers["x-kobo-userkey"] == "official-key"
    assert calls[0][1] == "/v1/user/profile"
    assert calls[0][2]["authorization"] == "Bearer official"

    deals = client.get("/kobo/tok/v1/deals")
    assert deals.status_code == 200 and deals.json() == {}

    benefits = client.get("/kobo/tok/v1/user/loyalty/benefits")
    assert benefits.status_code == 200 and benefits.json() == {"Benefits": {}}

    gettests = client.post(
        "/kobo/tok/v1/analytics/gettests",
        json={},
        headers={"X-Kobo-userkey": "device-key"},
    )
    assert gettests.status_code == 200
    assert gettests.json() == {"Result": "Success", "TestKey": "device-key", "Tests": {}}


def test_catch_all_proxy_passthrough_and_local_fallback(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    calls = []

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        calls.append((method, path, body, dict(request.query_params)))
        if path == "/v1/products/books/xyz":
            return httpx.Response(
                200,
                content=gzip.compress(json.dumps({"official": True}).encode()),
                headers={
                    "content-type": "application/json",
                    "x-kobo-apitoken": "next-token",
                    "x-kobo-userkey": "next-key",
                    "x-kobo-session": "session-1",
                    "x-kobo-sync": "continue",
                    "etag": '"abc"',
                    "set-cookie": "store_sid=abc; Domain=.kobo.com; Path=/; Secure; HttpOnly",
                    "content-encoding": "gzip",
                },
            )
        if path == "/v1/forbidden":
            return httpx.Response(403, json={"error": "forbidden"})
        if path == "/v1/offline":
            raise httpx.ConnectError("offline")
        raise AssertionError(f"unexpected proxy path {path}")

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)

    ok = client.post(
        "/kobo/tok/v1/products/books/xyz?foo=bar",
        content=b'{"x":1}',
        headers={
            "Authorization": "Bearer official",
            "x-kobo-apitoken": "current-token",
            "x-kobo-sync-mode": "full",
        },
    )
    assert ok.status_code == 200 and ok.json() == {"official": True}
    assert ok.headers["x-kobo-apitoken"] == "next-token"
    assert ok.headers["x-kobo-userkey"] == "next-key"
    assert ok.headers["x-kobo-session"] == "session-1"
    assert ok.headers["x-kobo-sync"] == "continue"
    assert ok.headers["etag"] == '"abc"'
    assert ok.headers.get_list("set-cookie") == ["store_sid=abc; Path=/; HttpOnly"]
    assert "content-encoding" not in ok.headers
    assert calls[0] == ("POST", "/v1/products/books/xyz", b'{"x":1}', {"foo": "bar"})

    assert client.get("/kobo/tok/v1/forbidden").status_code == 404
    assert client.get("/kobo/tok/v1/offline").status_code == 502
    assert client.get("/kobo/tok/not-v1/path").status_code == 404
    assert len(calls) == 3


def test_library_sync_merges_upstream_and_preserves_auth_headers(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    book = make_built_book(app)
    seen = {}

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        seen["path"] = path
        seen["headers"] = dict(request.headers)
        seen["extra"] = extra_headers
        return httpx.Response(
            200,
            json=[{"NewEntitlement": {"BookEntitlement": {"Id": "official-book"}}}],
            headers={
                "x-kobo-synctoken": "official-next-token",
                "x-kobo-apitoken": "refreshed-official-token",
                "x-kobo-sync": "continue",
            },
        )

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)
    r = client.get(
        "/kobo/tok/v1/library/sync",
        headers={
            "Authorization": "Bearer official",
            "x-kobo-apitoken": "official-token",
            "x-kobo-sync-mode": "full",
        },
    )
    assert r.status_code == 200
    entries = r.json()
    assert len(entries) == 2
    assert entries[-1]["NewEntitlement"]["BookEntitlement"]["Id"] == "official-book"
    assert r.headers["x-kobo-apitoken"] == "refreshed-official-token"
    assert r.headers["x-kobo-sync"] == "continue"
    payload = json.loads(base64.b64decode(r.headers["x-kobo-synctoken"]))
    assert payload["raw_kobo_store_token"] == "official-next-token"
    assert seen["path"] == "/v1/library/sync"
    assert seen["headers"]["authorization"] == "Bearer official"
    assert seen["headers"]["x-kobo-apitoken"] == "official-token"


def test_proxy_fallback_metadata_rejection_becomes_local_404(tmp_path, monkeypatch):
    app = make_proxy_app(tmp_path)
    seen = []

    async def fake_forward(request, method, path, *, body=None, extra_headers=None):
        seen.append(path)
        return httpx.Response(403, json={"error": "forbidden"})

    monkeypatch.setattr(kobo_api, "_forward_to_store", fake_forward)
    client = TestClient(app)
    r = client.get("/kobo/tok/v1/library/unknown-entitlement/metadata")
    assert r.status_code == 404
    assert seen == ["/v1/library/unknown-entitlement/metadata"]
    r2 = client.put(
        "/kobo/tok/v1/library/unknown-entitlement/state",
        json={"ReadingStates": []},
    )
    assert r2.status_code == 404
    r3 = client.delete("/kobo/tok/v1/library/unknown-entitlement")
    assert r3.status_code == 404


def test_store_forward_headers_keep_official_auth_and_drop_local_sync_token():
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/kobo/tok/v1/library/sync",
            "headers": [
                (b"authorization", b"Bearer official"),
                (b"x-kobo-apitoken", b"official-api-token"),
                (b"x-kobo-userkey", b"official-user-key"),
                (b"x-kobo-deviceid", b"device-1"),
                (b"x-kobo-sync-mode", b"full"),
                (b"x-kobo-recent-reads", b"true"),
                (b"x-kobo-custom-device-header", b"keep-me"),
                (b"cookie", b"store_sid=official-session; kobo_session=local-login; ui_lang=en"),
                (b"x-kobo-synctoken", b"local-cursor-token"),
                (b"x-forwarded-for", b"192.168.0.56"),
                (b"accept-encoding", b"gzip, br"),
            ],
        }
    )
    forwarded = kobo_api._store_headers(request)
    assert forwarded["authorization"] == "Bearer official"
    assert forwarded["x-kobo-apitoken"] == "official-api-token"
    assert forwarded["x-kobo-userkey"] == "official-user-key"
    assert forwarded["x-kobo-deviceid"] == "device-1"
    assert forwarded["x-kobo-sync-mode"] == "full"
    assert forwarded["x-kobo-recent-reads"] == "true"
    assert forwarded["x-kobo-custom-device-header"] == "keep-me"
    assert forwarded["cookie"] == "store_sid=official-session"
    assert "x-kobo-synctoken" not in forwarded  # local cursor never leaks upstream
    assert "x-forwarded-for" not in forwarded
    assert "accept-encoding" not in forwarded  # httpx negotiates/decodes


def test_base_url_recovers_missing_port_from_server_scope():
    from types import SimpleNamespace

    from starlette.requests import Request

    settings = Settings(proxy_official_kobo=False)
    app = SimpleNamespace(state=SimpleNamespace(settings=settings))

    def req(headers, *, scheme="http", server=("0.0.0.0", 8083)):
        return Request(
            {
                "type": "http",
                "app": app,
                "scheme": scheme,
                "server": server,
                "headers": headers,
                "path": "/",
                "query_string": b"",
                "method": "GET",
            }
        )

    # Kobo omits the port from Host even when talking to :8083.
    assert kobo_api.base_url(req([(b"host", b"192.168.0.18")])) == "http://192.168.0.18:8083"
    assert (
        kobo_api.base_url(req([(b"host", b"192.168.0.18:9999")]))
        == "http://192.168.0.18:9999"
    )
    assert (
        kobo_api.base_url(req([(b"host", b"example.com")], server=("0.0.0.0", 80)))
        == "http://example.com"
    )
    assert (
        kobo_api.base_url(req([(b"host", b"example.com")], scheme="https", server=("0.0.0.0", 443)))
        == "https://example.com"
    )

    public = Settings(proxy_official_kobo=False, public_base_url="https://sync.example.com/")
    app.state.settings = public
    assert kobo_api.base_url(req([(b"host", b"192.168.0.18")])) == "https://sync.example.com"
