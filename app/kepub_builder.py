"""Rolling KEPUB builder.

Existing chapters are stored as frozen strict-XHTML documents and written into
the ZIP verbatim; the builder never re-cleans or re-wraps old chapters.
"""

from __future__ import annotations

import hashlib
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Iterable

from lxml import etree

XHTML_NS = "http://www.w3.org/1999/xhtml"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
EPUB_NS = "http://www.idpf.org/2007/ops"
XML_NS = "http://www.w3.org/XML/1998/namespace"

BUILDER_VERSION = 1

_SENTENCE_RE = re.compile(r".+?(?:[。！？!?…]+|$)", re.S)


class KepubError(Exception):
    pass


def split_sentences(text: str) -> list[str]:
    parts = [m.group(0).strip() for m in _SENTENCE_RE.finditer(text)]
    return [p for p in parts if p]


def _xhtml(tag: str) -> str:
    return f"{{{XHTML_NS}}}{tag}"


def render_chapter_xhtml(
    book_id: str,
    chapter_index: int,
    title: str,
    paragraphs: Iterable[str],
    *,
    builder_version: int = BUILDER_VERSION,
) -> str:
    """Render a complete strict-XHTML chapter and return it as UTF-8 text."""
    root = etree.Element(
        _xhtml("html"),
        nsmap={None: XHTML_NS, "epub": EPUB_NS},
        attrib={"lang": "zh-TW", f"{{{XML_NS}}}lang": "zh-TW"},
    )
    head = etree.SubElement(root, _xhtml("head"))
    etree.SubElement(head, _xhtml("meta"), attrib={"charset": "utf-8"})
    etree.SubElement(head, _xhtml("title")).text = title
    etree.SubElement(
        head,
        _xhtml("link"),
        attrib={"rel": "stylesheet", "type": "text/css", "href": "style.css"},
    )
    body = etree.SubElement(root, _xhtml("body"))
    h1 = etree.SubElement(body, _xhtml("h1"), attrib={"class": "chapter-title"})
    span = etree.SubElement(h1, _xhtml("span"), attrib={"class": "koboSpan", "id": "kobo.0.1"})
    span.text = title

    para_idx = 0
    for raw in paragraphs:
        text = str(raw)
        for chunk in text.split("\n"):
            chunk = chunk.strip()
            if not chunk:
                continue
            para_idx += 1
            p = etree.SubElement(body, _xhtml("p"))
            for sent_idx, sentence in enumerate(split_sentences(chunk), start=1):
                sp = etree.SubElement(
                    p,
                    _xhtml("span"),
                    attrib={"class": "koboSpan", "id": f"kobo.{para_idx}.{sent_idx}"},
                )
                sp.text = sentence

    data = etree.tostring(root, xml_declaration=True, encoding="utf-8", method="xml")
    # Strict-XML validation.
    etree.fromstring(data)
    return data.decode("utf-8")


def content_hash(xhtml_text: str) -> str:
    return hashlib.sha256(xhtml_text.encode("utf-8")).hexdigest()


def _xml_bytes(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="utf-8", method="xml")


def _build_container_xml() -> bytes:
    ns = "urn:oasis:names:tc:opendocument:xmlns:container"
    root = etree.Element(f"{{{ns}}}container", nsmap={None: ns}, version="1.0")
    rootfiles = etree.SubElement(root, f"{{{ns}}}rootfiles")
    etree.SubElement(
        rootfiles,
        f"{{{ns}}}rootfile",
        attrib={"full-path": "OEBPS/content.opf", "media-type": "application/oebps-package+xml"},
    )
    return _xml_bytes(root)


def _build_opf(book: dict[str, Any], chapters: list[dict[str, Any]], has_cover: bool) -> bytes:
    package = etree.Element(
        f"{{{OPF_NS}}}package",
        nsmap={None: OPF_NS, "dc": DC_NS},
        attrib={"version": "2.0", "unique-identifier": "bookid"},
    )
    metadata = etree.SubElement(package, f"{{{OPF_NS}}}metadata")
    etree.SubElement(metadata, f"{{{DC_NS}}}identifier", attrib={"id": "bookid"}).text = str(
        book["id"]
    )
    etree.SubElement(metadata, f"{{{DC_NS}}}title").text = str(book.get("title") or "")
    etree.SubElement(metadata, f"{{{DC_NS}}}language").text = str(
        book.get("language") or "zh-TW"
    )
    etree.SubElement(metadata, f"{{{DC_NS}}}creator").text = str(book.get("author") or "Unknown")
    etree.SubElement(metadata, f"{{{DC_NS}}}source").text = str(book.get("source_url") or "")
    if has_cover:
        etree.SubElement(metadata, f"{{{OPF_NS}}}meta", attrib={"name": "cover", "content": "cover-image"})

    manifest = etree.SubElement(package, f"{{{OPF_NS}}}manifest")
    etree.SubElement(
        manifest,
        f"{{{OPF_NS}}}item",
        attrib={"id": "ncx", "href": "toc.ncx", "media-type": "application/x-dtbncx+xml"},
    )
    etree.SubElement(
        manifest,
        f"{{{OPF_NS}}}item",
        attrib={"id": "css", "href": "style.css", "media-type": "text/css"},
    )
    etree.SubElement(
        manifest,
        f"{{{OPF_NS}}}item",
        attrib={"id": "nav", "href": "nav.xhtml", "media-type": "application/xhtml+xml"},
    )
    if has_cover:
        etree.SubElement(
            manifest,
            f"{{{OPF_NS}}}item",
            attrib={"id": "cover-image", "href": "cover.jpg", "media-type": "image/jpeg"},
        )
        etree.SubElement(
            manifest,
            f"{{{OPF_NS}}}item",
            attrib={"id": "cover-page", "href": "cover.xhtml", "media-type": "application/xhtml+xml"},
        )

    spine = etree.SubElement(package, f"{{{OPF_NS}}}spine", attrib={"toc": "ncx"})
    if has_cover:
        etree.SubElement(spine, f"{{{OPF_NS}}}itemref", attrib={"idref": "cover-page"})
    for ch in chapters:
        ch_id = "ch_" + str(ch["chapter_index"]).zfill(4)
        etree.SubElement(
            manifest,
            f"{{{OPF_NS}}}item",
            attrib={
                "id": ch_id,
                "href": str(ch["chapter_file"]),
                "media-type": "application/xhtml+xml",
            },
        )
        etree.SubElement(spine, f"{{{OPF_NS}}}itemref", attrib={"idref": ch_id})
    if has_cover:
        guide = etree.SubElement(package, f"{{{OPF_NS}}}guide")
        etree.SubElement(
            guide,
            f"{{{OPF_NS}}}reference",
            attrib={"type": "cover", "title": "Cover", "href": "cover.xhtml"},
        )
    return _xml_bytes(package)


def _build_ncx(book: dict[str, Any], chapters: list[dict[str, Any]]) -> bytes:
    ncx = etree.Element(
        f"{{{NCX_NS}}}ncx", nsmap={None: NCX_NS}, attrib={"version": "2005-1"}
    )
    head = etree.SubElement(ncx, f"{{{NCX_NS}}}head")
    etree.SubElement(
        head, f"{{{NCX_NS}}}meta", attrib={"name": "dtb:uid", "content": str(book["id"])}
    )
    etree.SubElement(head, f"{{{NCX_NS}}}meta", attrib={"name": "dtb:depth", "content": "1"})
    etree.SubElement(head, f"{{{NCX_NS}}}meta", attrib={"name": "dtb:totalPageCount", "content": "0"})
    etree.SubElement(head, f"{{{NCX_NS}}}meta", attrib={"name": "dtb:maxPageNumber", "content": "0"})
    doc_title = etree.SubElement(ncx, f"{{{NCX_NS}}}docTitle")
    etree.SubElement(doc_title, f"{{{NCX_NS}}}text").text = str(book.get("title") or "")
    nav_map = etree.SubElement(ncx, f"{{{NCX_NS}}}navMap")
    for order, ch in enumerate(chapters, start=1):
        nav_point = etree.SubElement(
            nav_map,
            f"{{{NCX_NS}}}navPoint",
            attrib={"id": f"navPoint-{order}", "playOrder": str(order)},
        )
        label = etree.SubElement(nav_point, f"{{{NCX_NS}}}navLabel")
        etree.SubElement(label, f"{{{NCX_NS}}}text").text = str(ch["title"])
        etree.SubElement(
            nav_point,
            f"{{{NCX_NS}}}content",
            attrib={"src": str(ch["chapter_file"])},
        )
    return _xml_bytes(ncx)


def _build_nav(book: dict[str, Any], chapters: list[dict[str, Any]]) -> bytes:
    root = etree.Element(
        _xhtml("html"),
        nsmap={None: XHTML_NS, "epub": EPUB_NS},
        attrib={"lang": "zh-TW", f"{{{XML_NS}}}lang": "zh-TW"},
    )
    head = etree.SubElement(root, _xhtml("head"))
    etree.SubElement(head, _xhtml("title")).text = str(book.get("title") or "目錄")
    body = etree.SubElement(root, _xhtml("body"))
    nav = etree.SubElement(body, _xhtml("nav"), attrib={f"{{{EPUB_NS}}}type": "toc"})
    ol = etree.SubElement(nav, _xhtml("ol"))
    for ch in chapters:
        li = etree.SubElement(ol, _xhtml("li"))
        a = etree.SubElement(li, _xhtml("a"), attrib={"href": str(ch["chapter_file"])})
        a.text = str(ch["title"])
    return _xml_bytes(root)


def _build_cover_xhtml(book: dict[str, Any]) -> bytes:
    root = etree.Element(
        _xhtml("html"),
        nsmap={None: XHTML_NS},
        attrib={"lang": "zh-TW", f"{{{XML_NS}}}lang": "zh-TW"},
    )
    head = etree.SubElement(root, _xhtml("head"))
    etree.SubElement(head, _xhtml("title")).text = str(book.get("title") or "Cover")
    body = etree.SubElement(root, _xhtml("body"))
    div = etree.SubElement(body, _xhtml("div"), attrib={"class": "cover"})
    etree.SubElement(
        div,
        _xhtml("img"),
        attrib={"src": "cover.jpg", "alt": str(book.get("title") or "Cover")},
    )
    return _xml_bytes(root)


STYLE_CSS = """\
html, body { margin: 0; padding: 0; }
body { line-height: 1.7; }
.chapter-title { font-size: 1.4em; margin: 1em 0 0.8em; }
p { margin: 0.4em 0; text-align: justify; }
.cover { text-align: center; margin: 0; padding: 0; }
.cover img { max-width: 100%; }
"""


def _zip_write(zf: zipfile.ZipFile, name: str, data: bytes, *, compress: int = zipfile.ZIP_DEFLATED) -> None:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = compress
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def _validate_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if not infos or infos[0].filename != "mimetype":
                raise KepubError("mimetype must be the first ZIP entry")
            if infos[0].compress_type != zipfile.ZIP_STORED:
                raise KepubError("mimetype must be stored uncompressed")
            if zf.read("mimetype") != b"application/epub+zip":
                raise KepubError("invalid mimetype content")
            names = set(zf.namelist())
            for required in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/toc.ncx", "OEBPS/nav.xhtml"):
                if required not in names:
                    raise KepubError(f"missing ZIP entry: {required}")
            for name in names:
                if name.endswith(".xhtml") or name.endswith(".opf") or name.endswith(".ncx") or name.endswith(".xml"):
                    try:
                        etree.fromstring(zf.read(name))
                    except etree.XMLSyntaxError as exc:
                        raise KepubError(f"invalid XML in {name}: {exc}") from exc
    except zipfile.BadZipFile as exc:
        raise KepubError(f"invalid ZIP: {exc}") from exc


def build_kepub_file(
    book: dict[str, Any],
    chapters: list[dict[str, Any]],
    cover_path: Path | str | None,
    output_path: Path | str,
) -> Path:
    """Build a KEPUB atomically: tmp -> validate -> os.replace()."""
    if not chapters:
        raise KepubError("cannot build a book with no chapters")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".tmp")
    has_cover = bool(cover_path and Path(cover_path).is_file())
    try:
        with zipfile.ZipFile(tmp, "w") as zf:
            _zip_write(zf, "mimetype", b"application/epub+zip", compress=zipfile.ZIP_STORED)
            _zip_write(zf, "META-INF/container.xml", _build_container_xml())
            _zip_write(zf, "OEBPS/content.opf", _build_opf(book, chapters, has_cover))
            _zip_write(zf, "OEBPS/toc.ncx", _build_ncx(book, chapters))
            _zip_write(zf, "OEBPS/nav.xhtml", _build_nav(book, chapters))
            _zip_write(zf, "OEBPS/style.css", STYLE_CSS.encode("utf-8"))
            if has_cover:
                assert cover_path is not None
                _zip_write(zf, "OEBPS/cover.jpg", Path(cover_path).read_bytes(), compress=zipfile.ZIP_STORED)
                _zip_write(zf, "OEBPS/cover.xhtml", _build_cover_xhtml(book))
            for ch in chapters:
                data = str(ch["chapter_xhtml"]).encode("utf-8")
                etree.fromstring(data)
                _zip_write(zf, f"OEBPS/{ch['chapter_file']}", data)
        _validate_zip(tmp)
        os.replace(tmp, output)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return output
