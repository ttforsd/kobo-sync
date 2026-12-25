from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.kepub_builder import build_kepub_file, content_hash, render_chapter_xhtml
from app.main import create_app


def _app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        kobo_auth_token="admin-token",
        proxy_official_kobo=False,
        fetch_mode="http",
        admin_username="admin",
        admin_password="adminpass",
    )
    return create_app(settings, start_background=False)


def _login(app, username="admin", password="adminpass"):
    c = TestClient(app)
    r = c.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303
    return c


def _make_built_book(app, user_id):
    db = app.state.db
    settings = app.state.settings
    book_id = "book-bob"
    source = "https://www.twbook.cc/01011188/"
    db.insert_book(book_id, source, "測試書", "作者", user_id=user_id)
    xhtml = render_chapter_xhtml(book_id, 1, "第1章", ["第一段。"])
    db.stage_chapter(book_id, 1, source + "1.html", "第1章", "<p>第一段。</p>", xhtml, content_hash(xhtml), 1)
    out = settings.books_dir / f"{book_id}.kepub"
    build_kepub_file(db.get_book(book_id), db.get_chapters(book_id), None, out)
    db.publish_book(book_id, str(out), "rev-1", 1)
    return db.get_book(book_id)


def test_sync_activity_and_diagnostics_visible_to_admin(tmp_path):
    app = _app(tmp_path)
    adm = _login(app)
    r = adm.post(
        "/admin/users",
        data={"username": "bob", "password": "bobpass"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    bob = app.state.db.get_user_by_username("bob")
    book = _make_built_book(app, int(bob["id"]))
    token = bob["kobo_token"]

    # Device performs initialization, sync, download and a reading-state update.
    assert adm.get(f"/kobo/{token}/v1/initialization").status_code == 200
    sync = adm.get(f"/kobo/{token}/v1/library/sync")
    assert sync.status_code == 200
    assert adm.get(f"/kobo/{token}/download/{book['id']}/rev-1.kepub").status_code == 200
    raw_state = {
        "EntitlementId": book["id"],
        "StatusInfo": {"Status": "Reading"},
        "CurrentBookmark": {"ProgressPercent": 42.5, "Location": {"Source": "chapter"}},
    }
    put = adm.put(
        f"/kobo/{token}/v1/library/{book['id']}/state",
        json={"ReadingStates": [raw_state]},
    )
    assert put.status_code == 200

    events = app.state.db.list_sync_events(user_id=int(bob["id"]))
    kinds = [e["event_type"] for e in events]
    assert kinds[:4] == ["state_put", "download", "library_sync", "initialization"]

    state_ev = next(e for e in events if e["event_type"] == "state_put")
    assert state_ev["detail"]["title"] == "測試書"
    assert state_ev["detail"]["status"] == "Reading"
    assert state_ev["detail"]["progress"] == 42.5
    sync_ev = next(e for e in events if e["event_type"] == "library_sync")
    assert sync_ev["detail"]["cursor"] == 0
    assert sync_ev["detail"]["new"] == 1
    assert sync_ev["detail"]["to_seq"] >= 1

    latest = app.state.db.latest_sync_for_user(int(bob["id"]))
    assert latest is not None and latest["event_type"] == "library_sync"

    page = adm.get("/admin").text
    assert "Sync status" in page
    assert "Recent sync activity" in page
    assert "Diagnostics" in page
    assert "bob" in page
    assert "測試書" in page
    assert "Library sync" in page
    assert "1 new" in page
    assert "Reading state update" in page
    assert "42.5%" in page
    assert "Initialization (local resources)" in page
    assert app.state.db.instance_id() in page
    assert str(app.state.settings.db_path) in page
    assert str(app.state.settings.books_dir) in page

    # Chinese (HK) language applies to the new admin sections too.
    adm.cookies.set("ui_lang", "zh-HK")
    zh = adm.get("/admin").text
    assert "同步狀態" in zh
    assert "最近同步活動" in zh
    assert "診斷" in zh
    assert "書庫同步" in zh
    assert "閱讀狀態更新" in zh
    assert "執行個體 ID" in zh


def test_device_delete_is_logged_and_user_isolation_still_holds(tmp_path):
    app = _app(tmp_path)
    adm = _login(app)
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    adm.post("/admin/users", data={"username": "carol", "password": "carolpass"}, follow_redirects=False)
    bob = app.state.db.get_user_by_username("bob")
    carol = app.state.db.get_user_by_username("carol")
    book = _make_built_book(app, int(bob["id"]))

    # Carol's token cannot see bob's book.
    assert adm.get(f"/kobo/{carol['kobo_token']}/v1/library/sync").status_code == 200
    assert adm.get(
        f"/kobo/{carol['kobo_token']}/download/{book['id']}/rev-1.kepub"
    ).status_code == 404

    d = adm.delete(f"/kobo/{bob['kobo_token']}/v1/library/{book['id']}")
    assert d.status_code == 204
    bob_events = app.state.db.list_sync_events(user_id=int(bob["id"]))
    assert bob_events[0]["event_type"] == "delete"
    assert bob_events[0]["detail"]["title"] == "測試書"

    page = adm.get("/admin").text
    assert "Device delete" in page
    assert "carol" in page

    # Deleting a user removes their sync event history too.
    adm.post(f"/admin/users/{bob['id']}/delete", follow_redirects=False)
    assert app.state.db.list_sync_events(user_id=int(bob["id"])) == []


def test_diagnostics_worker_reports_stopped_without_background(tmp_path):
    app = _app(tmp_path)
    adm = _login(app)
    page = adm.get("/admin").text
    assert "Scrape worker" in page
    assert "Stopped" in page
    assert "0 pending · 0 active" in page


def test_admin_can_set_global_update_interval(tmp_path):
    app = _app(tmp_path)
    adm = _login(app)
    scheduler = app.state.scheduler_service
    assert scheduler.interval_minutes() == 360

    page = adm.get("/admin").text
    assert "Update interval" in page
    assert 'name="minutes"' in page
    assert 'value="360"' in page

    r = adm.post("/admin/settings/interval", data={"minutes": "15"}, follow_redirects=False)
    assert r.status_code == 303
    assert "msg=msg.interval_updated" in r.headers["location"]
    assert app.state.db.get_meta("check_interval_minutes") == "15"
    assert scheduler.interval_minutes() == 15

    after = adm.get(r.headers["location"]).text
    assert "Update interval set to 15 minute(s)." in after
    assert 'value="15"' in after
    assert "15 min" in after  # diagnostics shows effective interval

    # Chinese localization for the new setting and message.
    adm.cookies.set("ui_lang", "zh-HK")
    zh = adm.get("/admin").text
    assert "更新間隔" in zh
    assert "分鐘檢查一次" in zh
    adm.cookies.set("ui_lang", "en")

    # Invalid values are rejected and do not change the stored interval.
    for bad in ("0", "-3", "10081", "abc", "1.5"):
        rr = adm.post("/admin/settings/interval", data={"minutes": bad}, follow_redirects=True)
        assert rr.status_code == 200
        assert "Interval must be a whole number of minutes between 1 and 10080." in rr.text
        assert app.state.db.get_meta("check_interval_minutes") == "15"

    # Non-admin cannot change settings.
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = _login(app, "bob", "bobpass")
    assert bob.post("/admin/settings/interval", data={"minutes": "5"}).status_code == 404
    assert app.state.db.get_meta("check_interval_minutes") == "15"

    # Persisted globally in DB meta and picked up by a fresh app instance.
    app2 = _app(tmp_path)
    assert app2.state.scheduler_service.interval_minutes() == 15


def test_admin_can_set_custom_api_key_with_warning(tmp_path):
    app = _app(tmp_path)
    adm = _login(app)
    adm.post("/admin/users", data={"username": "bob", "password": "bobpass"}, follow_redirects=False)
    bob = app.state.db.get_user_by_username("bob")
    old_token = bob["kobo_token"]

    page = adm.get("/admin").text
    assert "Set custom API key" in page
    assert f'action="/admin/users/{bob["id"]}/token/custom"' in page
    assert "Warning: anyone with this key" in page
    assert "data-confirm=" in page and "current token stops working immediately" in page

    # Invalid keys are rejected and leave the existing token untouched.
    for bad in ("short", "has space here", "slash/not-allowed", "a" * 129, "bad$char123"):
        r = adm.post(
            f"/admin/users/{bob['id']}/token/custom",
            data={"token": bad},
            follow_redirects=True,
        )
        assert r.status_code == 200
        assert "API key must be 8-128 characters" in r.text
        assert app.state.db.get_user(int(bob["id"]))["kobo_token"] == old_token

    new_key = "My_Custom-Key_1234567890"
    r = adm.post(
        f"/admin/users/{bob['id']}/token/custom",
        data={"token": f"  {new_key}  "},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "msg=msg.token_set" in r.headers["location"]
    assert app.state.db.get_user(int(bob["id"]))["kobo_token"] == new_key
    assert "API key updated for bob" in adm.get(r.headers["location"]).text

    # Old endpoint stops working immediately; the custom key works.
    assert adm.get(f"/kobo/{old_token}/v1/initialization").status_code == 401
    assert adm.get(f"/kobo/{new_key}/v1/initialization").status_code == 200

    # Duplicate key is rejected with a clear error.
    adm.post("/admin/users", data={"username": "carol", "password": "carolpass"}, follow_redirects=False)
    carol = app.state.db.get_user_by_username("carol")
    dup = adm.post(
        f"/admin/users/{carol['id']}/token/custom",
        data={"token": new_key},
        follow_redirects=True,
    )
    assert "This API key is already in use." in dup.text
    assert app.state.db.get_user(int(carol["id"]))["kobo_token"] == carol["kobo_token"]

    # Non-admin cannot use the endpoint.
    bob_client = _login(app, "bob", "bobpass")
    assert bob_client.post(
        f"/admin/users/{carol['id']}/token/custom", data={"token": "other-key-12345"}
    ).status_code == 404

    # Chinese localization of the new form and warning.
    adm.cookies.set("ui_lang", "zh-HK")
    zh = adm.get("/admin").text
    assert "設定自訂 API 金鑰" in zh
    assert "警告：任何持有此金鑰的人" in zh
