from __future__ import annotations

import zipfile
from pathlib import Path

from lxml import etree

from app.kepub_builder import (
    BUILDER_VERSION,
    build_kepub_file,
    content_hash,
    render_chapter_xhtml,
)

BOOK = {
    "id": "00000000-0000-0000-0000-000000000001",
    "title": "重生之天下我有",
    "author": "風橙雪",
    "language": "zh-TW",
    "source_url": "https://www.twbook.cc/01011188/",
}


def make_chapters(n: int = 2):
    chapters = []
    for i in range(1, n + 1):
        title = f"第{i}章 測試"
        xhtml = render_chapter_xhtml(
            BOOK["id"], i, title, [f"這是第{i}章的第一段。第二句！", "第二段？"], builder_version=BUILDER_VERSION
        )
        chapters.append(
            {
                "chapter_index": i,
                "chapter_file": f"ch_{i:04d}.xhtml",
                "title": title,
                "chapter_xhtml": xhtml,
                "content_hash": content_hash(xhtml),
            }
        )
    return chapters


def test_render_chapter_xhtml_strict_and_anchors():
    xhtml = render_chapter_xhtml(BOOK["id"], 1, "第1章 測試", ["第一段。第二句！", "第二段"])
    root = etree.fromstring(xhtml.encode("utf-8"))
    assert root.get("lang") == "zh-TW"
    assert root.get("{http://www.w3.org/XML/1998/namespace}lang") == "zh-TW"
    ns = {"x": "http://www.w3.org/1999/xhtml"}
    spans = root.findall(".//x:span[@class='koboSpan']", ns)
    ids = [s.get("id") for s in spans]
    assert "kobo.0.1" in ids
    assert "kobo.1.1" in ids and "kobo.1.2" in ids
    assert "kobo.2.1" in ids
    # deterministic
    assert xhtml == render_chapter_xhtml(BOOK["id"], 1, "第1章 測試", ["第一段。第二句！", "第二段"])


def test_build_kepub_and_rolling_invariants(tmp_path):
    out = tmp_path / "book.kepub"
    ch2 = make_chapters(2)
    build_kepub_file(BOOK, ch2, None, out)
    with zipfile.ZipFile(out) as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"
        names = zf.namelist()
        assert "OEBPS/ch_0001.xhtml" in names and "OEBPS/ch_0002.xhtml" in names
        assert "OEBPS/content.opf" in names and "OEBPS/toc.ncx" in names and "OEBPS/nav.xhtml" in names
        opf = zf.read("OEBPS/content.opf")
        assert b"<dc:language>zh-TW</dc:language>" in opf
        root = etree.fromstring(opf)
        ns = {"o": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
        assert root.find("o:metadata/dc:identifier", ns).text == BOOK["id"]
        before = {n: zf.read(n) for n in names if n.endswith(".xhtml") and "ch_000" in n}
        assert "OEBPS/ch_0001.xhtml" in before

    # Append a chapter; prior chapter bytes must remain identical.
    ch3 = make_chapters(3)
    out2 = tmp_path / "book2.kepub"
    build_kepub_file(BOOK, ch3, None, out2)
    with zipfile.ZipFile(out2) as zf:
        for n, data in before.items():
            assert zf.read(n) == data
        assert "OEBPS/ch_0003.xhtml" in zf.namelist()
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert "navPoint-3" in ncx
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert nav.count("<li") == 3


def test_build_kepub_with_cover(tmp_path):
    from PIL import Image

    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (60, 80), (200, 180, 160)).save(cover, "JPEG")
    out = tmp_path / "book.kepub"
    build_kepub_file(BOOK, make_chapters(1), cover, out)
    with zipfile.ZipFile(out) as zf:
        assert "OEBPS/cover.jpg" in zf.namelist()
        assert "OEBPS/cover.xhtml" in zf.namelist()
        assert b"cover-image" in zf.read("OEBPS/content.opf")
