from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.kepub_builder import build_kepub_file, content_hash, render_chapter_xhtml
from app.main import create_app


def _make_app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        kobo_auth_token="admin-token",
        proxy_official_kobo=False,
        fetch_mode="http",
        admin_username="admin",
        admin_password="adminpass",
    )
    return create_app(settings, start_background=False)


def _login(app):
    c = TestClient(app)
    r = c.post("/login", data={"username": "admin", "password": "adminpass"}, follow_redirects=False)
    assert r.status_code == 303
    return c


def test_language_toggle_switches_ui_to_traditional_chinese_hk(tmp_path):
    app = _make_app(tmp_path)
    client = _login(app)

    home = client.get("/")
    assert home.status_code == 200
    assert 'lang="en"' in home.text
    assert "Home" in home.text and "Add Book" in home.text
    assert 'href="/lang/zh-HK?next=/"' in home.text

    switched = client.get("/lang/zh-HK?next=/", follow_redirects=False)
    assert switched.status_code == 303
    assert switched.headers["location"] == "/"
    assert "ui_lang=zh-HK" in switched.headers["set-cookie"]

    home_zh = client.get("/")
    assert 'lang="zh-HK"' in home_zh.text
    assert "主頁" in home_zh.text
    assert "新增書籍" in home_zh.text
    assert "書庫" in home_zh.text
    assert "進度" in home_zh.text
    assert 'href="/lang/en?next=/"' in home_zh.text
    # English-only labels are gone from the translated chrome.
    assert "Add Book" not in home_zh.text

    # Other authenticated pages pick up the same stored language.
    progress = client.get("/progress")
    assert "正在準備的書籍" in progress.text
    assert "單一背景擷取程式" not in progress.text
    library = client.get("/library")
    assert "書庫暫時沒有書籍" in library.text
    add = client.get("/add")
    assert "使用方式" in add.text
    assert "Chromium" not in add.text
    assert "反爬字體" not in add.text
    assert 'action="/books"' in add.text

    admin = client.get("/admin")
    assert "管理面板" in admin.text
    assert "建立使用者" in admin.text

    # Switching back to English restores the original copy.
    back = client.get("/lang/en?next=/", follow_redirects=False)
    assert back.status_code == 303
    assert 'lang="en"' in client.get("/").text


def test_login_page_and_flash_messages_are_localized(tmp_path):
    app = _make_app(tmp_path)
    anon = TestClient(app)
    anon.get("/lang/zh-HK?next=/login")
    login_page = anon.get("/login")
    assert 'lang="zh-HK"' in login_page.text
    assert "登入以管理你的書庫" in login_page.text
    assert "使用者名稱" in login_page.text
    assert "密碼" in login_page.text

    bad = anon.post("/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False)
    assert bad.status_code == 400
    assert "使用者名稱或密碼不正確" in bad.text

    client = _login(app)
    client.cookies.set("ui_lang", "zh-HK")

    # Build a book, then delete it; the flash message should be Chinese.
    db = app.state.db
    settings = app.state.settings
    book_id = "book-i18n"
    source = "https://www.twbook.cc/01011188/"
    db.insert_book(book_id, source, "測試書", "作者", user_id=1)
    xhtml = render_chapter_xhtml(book_id, 1, "第1章", ["第一段。"])
    db.stage_chapter(book_id, 1, source + "1.html", "第1章", "<p>第一段。</p>", xhtml, content_hash(xhtml), 1)
    out = settings.books_dir / f"{book_id}.kepub"
    build_kepub_file(db.get_book(book_id), db.get_chapters(book_id), None, out)
    db.publish_book(book_id, str(out), "rev-1", 1)

    library = client.get("/library")
    assert "下載書籍" in library.text
    assert "確定要從書庫移除這本書嗎" in library.text  # data-confirm text

    deleted = client.post(
        f"/books/{book_id}/delete", data={"next": "/library"}, follow_redirects=True
    )
    assert deleted.status_code == 200
    assert "已移除書籍" in deleted.text

    # Admin form flash messages use parameterised translation.
    created = client.post(
        "/admin/users",
        data={"username": "carol", "password": "carolpass"},
        follow_redirects=True,
    )
    assert "已建立使用者 carol" in created.text


def test_unknown_language_falls_back_to_english(tmp_path):
    app = _make_app(tmp_path)
    client = _login(app)
    client.cookies.set("ui_lang", "fr")
    home = client.get("/")
    assert 'lang="en"' in home.text
    assert "Home" in home.text
