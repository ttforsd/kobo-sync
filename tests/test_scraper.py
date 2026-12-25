from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from app.config import Settings
from app.db import Database
from app.fetcher import ChallengeError, Fetcher, FetchError
from app.kepub_builder import content_hash
from app.scraper import ScrapeManager

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
REF = ROOT / "tools" / "font_refs"


class FakeFetcher(Fetcher):
    def __init__(self, pages: dict[str, str], assets: dict[str, bytes], text: dict[str, str] | None = None):
        self.pages = pages
        self.assets = assets
        self.text = text or {}
        self.calls: list[str] = []
        self.challenge_urls: set[str] = set()

    async def fetch_html(self, url: str) -> str:
        self.calls.append(url)
        if url in self.challenge_urls:
            raise ChallengeError(f"challenge at {url}")
        if url in self.pages:
            return self.pages[url]
        raise FetchError(f"404 fake {url}")

    async def fetch_asset(self, url: str) -> bytes:
        if url in self.assets:
            return self.assets[url]
        raise FetchError(f"404 fake asset {url}")

    async def fetch_text(self, url: str) -> str:
        if url in self.text:
            return self.text[url]
        raise FetchError(f"404 fake text {url}")


def make_assets(with_cover: bool = True) -> dict[str, bytes]:
    assets = {
        "https://i1.twbook.cc/min/read.38.css": b"@font-face{font-family:'bqg';src:url(/fonts/f24092.ttf) format('truetype')}",
        "https://i1.twbook.cc/fonts/f24092.ttf": (REF / "f24092.ttf").read_bytes(),
    }
    if with_cover:
        buf = io.BytesIO()
        Image.new("RGB", (120, 160), (40, 80, 60)).save(buf, "JPEG")
        assets["https://i1.twbook.cc/thumb/120x160/20201021/0101118877.jpg"] = buf.getvalue()
    return assets


def make_pages() -> dict[str, str]:
    base = "https://www.twbook.cc/01011188"
    return {
        f"{base}/": (FIX / "book_01011188.html").read_text(encoding="utf-8"),
        f"{base}/dir": (FIX / "toc_01011188.html").read_text(encoding="utf-8"),
        f"{base}/1.html": (FIX / "chapter_01011188_1.html").read_text(encoding="utf-8"),
        f"{base}/1_2.html": (FIX / "chapter_01011188_1_2.html").read_text(encoding="utf-8"),
        f"{base}/2.html": (FIX / "chapter_01011188_2.html").read_text(encoding="utf-8"),
        f"{base}/3.html": (FIX / "chapter_01011188_2.html").read_text(encoding="utf-8"),
    }


def make_toc(chapters: list[tuple[str, str]]) -> str:
    links = "".join(f'<li><a href="/01011188/{cid}.html">{title}</a></li>' for cid, title in chapters)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
<div class="chaplist"><div class="header"><h3>最新章節</h3></div>
<ul class="flex one two-700 three-900"><li><a href="/01011188/3.html">第3章 我喜歡你</a></li></ul>
<div class="header"><h3>全部章节</h3></div>
<ul class="flex one two-700 three-900 all">{links}</ul></div></body></html>"""


def setup(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        fetch_mode="http",
        proxy_official_kobo=False,
        admin_password="adminpass",
    )
    settings.ensure_dirs()
    db = Database(settings.db_path)
    db.init_schema()
    user = db.create_user("admin", "hash", is_admin=True, kobo_token=settings.kobo_auth_token)
    book_id = "book-scrape-1"
    db.insert_book(book_id, "https://www.twbook.cc/01011188/", "placeholder", user_id=int(user["id"]))
    return settings, db, book_id


def test_full_scrape_split_chapters_decode_and_idempotent(tmp_path):
    settings, db, book_id = setup(tmp_path)
    fetcher = FakeFetcher(make_pages(), make_assets())
    manager = ScrapeManager(settings, db, fetcher)

    asyncio.run(manager.scrape_book(book_id))
    book = db.get_book(book_id)
    assert book["status"] == "ready", book.get("error_message")
    assert book["title"] == "重生之天下我有"
    assert book["author"] == "風橙雪"
    assert book["chapter_count"] == 3
    assert book["built_chapter_count"] == 3
    assert book["total_chapters_found"] == 3
    assert book["revision_id"] and book["built_at"]
    assert Path(book["kepub_path"]).is_file()
    assert Path(book["cover_path"]).is_file()

    chapters = db.get_chapters(book_id)
    assert [c["chapter_file"] for c in chapters] == ["ch_0001.xhtml", "ch_0002.xhtml", "ch_0003.xhtml"]
    ch1, ch2 = chapters[0], chapters[1]
    # Split chapter 1 contains text from both 1.html and 1_2.html.
    assert "春花秋月何時了" in ch1["content_html"]
    assert "說到底還是自己的學習成績不夠好" in ch1["content_html"]
    # Font carriers gone, Traditional text preserved, injection noise stripped.
    for c in chapters:
        assert "\ub185" not in c["content_html"]
        assert "最新章節" not in c["content_html"]
        assert "絕世獸武" not in c["content_html"]
    # chapter 2 fixture has the title as first p? it has no duplicate; title is from TOC
    assert "嚴秋雨" in ch2["title"] or "嚴秋雨" in ch2["content_html"]
    # KEPUB exists and is strict
    with zipfile.ZipFile(book["kepub_path"]) as zf:
        assert zf.infolist()[0].filename == "mimetype"
        assert "OEBPS/ch_0001.xhtml" in zf.namelist()

    revision = book["revision_id"]
    change_seq = book["change_seq"]
    hashes = {c["chapter_index"]: c["content_hash"] for c in chapters}

    # Re-run: no new chapters -> revision unchanged, no duplicate rows.
    asyncio.run(manager.scrape_book(book_id))
    book2 = db.get_book(book_id)
    assert book2["status"] == "ready"
    assert book2["revision_id"] == revision
    assert book2["change_seq"] == change_seq
    assert len(db.get_chapters(book_id)) == 3

    # TOC appends chapter 4 -> rebuilt; prior chapters byte-identical.
    pages = make_pages()
    pages["https://www.twbook.cc/01011188/dir"] = make_toc(
        [("1", "第1章 重生前的表白"), ("2", "第2章 嚴秋雨與神秘少女"), ("3", "第3章 我喜歡你"), ("4", "第4章 新章節")]
    )
    pages["https://www.twbook.cc/01011188/4.html"] = (FIX / "chapter_01011188_2.html").read_text(encoding="utf-8")
    fetcher2 = FakeFetcher(pages, make_assets())
    manager2 = ScrapeManager(settings, db, fetcher2)
    asyncio.run(manager2.scrape_book(book_id))
    book3 = db.get_book(book_id)
    assert book3["status"] == "ready"
    assert book3["revision_id"] != revision
    assert book3["chapter_count"] == 4 and book3["built_chapter_count"] == 4
    chapters3 = db.get_chapters(book_id)
    assert len(chapters3) == 4
    for c in chapters3[:3]:
        assert c["content_hash"] == hashes[c["chapter_index"]]
        assert c["chapter_xhtml"] == chapters[c["chapter_index"] - 1]["chapter_xhtml"]


def test_mid_list_divergence_stops_without_renumbering(tmp_path):
    settings, db, book_id = setup(tmp_path)
    manager = ScrapeManager(settings, db, FakeFetcher(make_pages(), make_assets()))
    asyncio.run(manager.scrape_book(book_id))
    old = db.get_book(book_id)
    old_chapters = db.get_chapters(book_id)

    pages = make_pages()
    # Swap order: inserted chapter before saved ones -> divergence.
    pages["https://www.twbook.cc/01011188/dir"] = make_toc(
        [("99", "第0章 插入"), ("1", "第1章 重生前的表白"), ("2", "第2章 嚴秋雨與神秘少女")]
    )
    manager2 = ScrapeManager(settings, db, FakeFetcher(pages, make_assets()))
    asyncio.run(manager2.scrape_book(book_id))
    after = db.get_book(book_id)
    assert after["status"] == "error"
    assert "diverge" in (after["error_message"] or "").lower()
    assert after["revision_id"] == old["revision_id"]
    assert after["built_at"] == old["built_at"]
    assert db.get_chapters(book_id) == old_chapters


def test_challenge_sets_waiting_challenge(tmp_path):
    settings, db, book_id = setup(tmp_path)
    fetcher = FakeFetcher(make_pages(), make_assets())
    fetcher.challenge_urls.add("https://www.twbook.cc/01011188/")
    manager = ScrapeManager(settings, db, fetcher)
    asyncio.run(manager.scrape_book(book_id))
    book = db.get_book(book_id)
    assert book["status"] == "waiting_challenge"
    assert book["error_message"]
    assert db.get_chapters(book_id) == []
    assert book["built_at"] is None


def test_cover_fallback_generation(tmp_path):
    settings, db, book_id = setup(tmp_path)
    manager = ScrapeManager(settings, db, FakeFetcher(make_pages(), make_assets(with_cover=False)))
    asyncio.run(manager.scrape_book(book_id))
    book = db.get_book(book_id)
    assert book["status"] == "ready"
    assert book["cover_path"] and Path(book["cover_path"]).is_file()
    with Image.open(book["cover_path"]) as img:
        assert img.format == "JPEG"


def test_read_type_2_uses_transcode(tmp_path):
    settings, db, book_id = setup(tmp_path)
    page = (FIX / "chapter_01011188_1.html").read_text(encoding="utf-8")
    page = page.replace("readType: '1'", "readType: '2'")
    pages = make_pages()
    pages["https://www.twbook.cc/01011188/1.html"] = page
    pages["https://www.twbook.cc/01011188/1_2.html"] = (FIX / "chapter_01011188_1_2.html").read_text(encoding="utf-8")
    # transcode response for page 1; page 2 also readType 1 from fixture
    text_map = {
        "https://www.twbook.cc/chapter/transcode.html?bid=01011188&cid=1&sid=1603": json.dumps(
            {"status": 200, "content": "<p>轉碼內容測試。</p><p>第二段。</p>"}, ensure_ascii=False
        )
    }
    manager = ScrapeManager(settings, db, FakeFetcher(pages, make_assets(), text=text_map))
    asyncio.run(manager.scrape_book(book_id))
    book = db.get_book(book_id)
    assert book["status"] == "ready", book.get("error_message")
    ch1 = db.get_chapters(book_id)[0]
    assert "轉碼內容測試" in ch1["content_html"]


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for background worker")
        await asyncio.sleep(0.01)


async def test_queue_dedupes_and_cancelled_pending_entry_stays_inert(tmp_path):
    settings, db, book_a = setup(tmp_path)
    admin = db.get_user_by_username("admin")
    book_b = "book-z"
    db.insert_book(
        book_b, "https://www.twbook.cc/01022222/", "第二本", user_id=int(admin["id"])
    )
    manager = ScrapeManager(settings, db, FakeFetcher({}, {}))
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def fake_scrape(book_id: str) -> None:
        calls.append(book_id)
        if book_id == book_a:
            started.set()
            await release.wait()

    manager.scrape_book = fake_scrape
    await manager.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert manager.is_running(book_a)
        assert manager.is_pending(book_b)
        # Pending or running books are never added to the queue again.
        assert manager.enqueue(book_b) is False
        assert manager.enqueue(book_a) is False

        assert manager.cancel_pending(book_b) is True
        assert not manager.is_pending(book_b)
        assert manager.cancel_pending(book_b) is False
        # A fresh enqueue after cancellation gets a new token; the stale queue
        # entry is skipped without executing the book twice.
        assert manager.enqueue(book_b) is True
        release.set()
        await _wait_until(
            lambda: len(calls) == 2
            and not manager.is_scheduled(book_a)
            and not manager.is_scheduled(book_b)
        )
        assert calls == [book_a, book_b]
        assert manager.worker_status()["pending"] == 0
        assert manager.worker_status()["active"] == 0
    finally:
        release.set()
        await manager.stop()


async def test_pending_scrape_cancelled_when_last_membership_is_gone(tmp_path):
    settings, db, book_a = setup(tmp_path)
    admin = db.get_user_by_username("admin")
    book_b = "book-z"
    db.insert_book(
        book_b, "https://www.twbook.cc/01022222/", "第二本", user_id=int(admin["id"])
    )
    manager = ScrapeManager(settings, db, FakeFetcher({}, {}))
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def fake_scrape(book_id: str) -> None:
        calls.append(book_id)
        if book_id == book_a:
            started.set()
            await release.wait()

    manager.scrape_book = fake_scrape
    await manager.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert manager.is_pending(book_b)
        db.soft_delete_book(book_b, int(admin["id"]))
        assert manager.cancel_pending_if_unused(book_b) is True
        assert not manager.is_pending(book_b)
        release.set()
        await _wait_until(lambda: not manager.is_scheduled(book_a))
        await asyncio.sleep(0.05)
        assert calls == [book_a]
    finally:
        release.set()
        await manager.stop()
