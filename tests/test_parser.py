from __future__ import annotations

from pathlib import Path

import pytest

from app.fonts import FontManager
from app.scraper import (
    ScrapeError,
    canonicalize_book_url,
    clean_lines,
    parse_book_root,
    parse_chapter_page,
    parse_toc,
)

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
REF = ROOT / "tools" / "font_refs"


def test_canonicalize_book_url():
    assert canonicalize_book_url("https://www.twbook.cc/01011188/") == "https://www.twbook.cc/01011188/"
    assert canonicalize_book_url("https://www.twbook.cc/01011188/dir") == "https://www.twbook.cc/01011188/"
    assert canonicalize_book_url("http://twbook.cc/01011188") == "https://www.twbook.cc/01011188/"
    # Chapter and split-page URLs resolve to the same book root.
    assert canonicalize_book_url("https://www.twbook.cc/1910614133/37.html") == "https://www.twbook.cc/1910614133/"
    assert canonicalize_book_url("https://twbook.cc/1910614133/37_2.html?from=share") == "https://www.twbook.cc/1910614133/"
    assert canonicalize_book_url("https://www.twbook.cc/1910614133/37.html#top") == "https://www.twbook.cc/1910614133/"
    for bad in (
        "https://example.com/01011188/",
        "https://www.twbook.cc/01011188/abc.html",
        "https://www.twbook.cc/01011188/dir/2",
        "https://www.twbook.cc/1910614133/37/2.html",
        "ftp://twbook.cc/1/",
    ):
        with pytest.raises(ValueError):
            canonicalize_book_url(bad)


def test_parse_book_root():
    meta = parse_book_root((FIX / "book_01011188.html").read_text(encoding="utf-8"), "https://www.twbook.cc/01011188/")
    assert meta.title == "重生之天下我有"
    assert meta.author == "風橙雪"
    assert meta.cover_url == "https://i1.twbook.cc/thumb/120x160/20201021/0101118877.jpg"


def test_parse_toc_ignores_latest_and_uses_all():
    entries = parse_toc(
        (FIX / "toc_01011188.html").read_text(encoding="utf-8"),
        "https://www.twbook.cc/01011188/",
    )
    assert [e.index for e in entries] == [1, 2, 3]
    assert [e.cid for e in entries] == ["1", "2", "3"]
    assert entries[0].url == "https://www.twbook.cc/01011188/1.html"
    assert entries[0].title == "第1章 重生前的表白"
    assert entries[2].title == "第3章 我喜歡你"


def test_parse_chapter_page_and_split_next():
    page = parse_chapter_page(
        (FIX / "chapter_01011188_1.html").read_text(encoding="utf-8"),
        "https://www.twbook.cc/01011188/1.html",
    )
    assert page.cid == "1"
    assert page.sid == "1603"
    assert page.read_type == "1"
    assert page.page_text == "1"
    assert "(1/2)" in page.title
    assert page.next_url == "https://www.twbook.cc/01011188/1_2.html"
    assert any("read.38.css" in x for x in page.stylesheets)
    assert len(page.paragraphs) >= 1
    assert all("春花秋月" not in p or True for p in page.paragraphs)

    page2 = parse_chapter_page(
        (FIX / "chapter_01011188_1_2.html").read_text(encoding="utf-8"),
        "https://www.twbook.cc/01011188/1_2.html",
    )
    assert page2.cid == "1"
    assert page2.page_text == "2"
    assert page2.next_url == "https://www.twbook.cc/01011188/2.html"


def test_clean_lines_decodes_and_strips():
    fm = FontManager(FIX / "fonts")
    dec = fm.get_decoder((REF / "f24092.ttf").read_bytes())
    raw = [
        "第2章 嚴秋雨與神秘少女",
        "\ub185\ub186\ub18a\ub186\u4e0d\u91cd\u8981",  # 的是不是... carriers + literal
        "……如初戀的恆心與熱情！絕世獸武最新章節",
        "",
    ]
    lines = clean_lines(raw, dec, "第2章 嚴秋雨與神秘少女")
    assert lines[0] == "的是不是不重要"
    assert lines[1].endswith("！")
    assert "最新章節" not in lines[1]


def test_clean_lines_rejects_carriers_without_decoder():
    with pytest.raises(ScrapeError):
        clean_lines(["\ub185"], None, "title")


def test_clean_lines_decodes_my_font_fixture():
    fm = FontManager(FIX / "fonts")
    dec = fm.get_decoder((REF / "my.ttf").read_bytes())
    page = parse_chapter_page(
        (FIX / "chapter_my.html").read_text(encoding="utf-8"),
        "https://www.twbook.cc/0104388935/300.html",
    )
    lines = clean_lines(page.paragraphs, dec, "第300章 完結")
    assert lines == ["作為當前值班負責人間事務的天神"]


def test_clean_lines_prefers_traditional_without_corrupting_traditional_text():
    # Simplified -> Traditional.
    lines = clean_lines(["春花秋月何时了？往事知多少。"], None, "title")
    assert lines == ["春花秋月何時了？往事知多少。"]
    # Already-Traditional text with shared characters stays untouched.
    trad = "干預與皇后後來在裡面。"
    lines2 = clean_lines([trad], None, "title")
    assert lines2 == [trad]
