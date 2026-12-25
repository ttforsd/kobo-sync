"""Scraper, parser, cover handling and serialized background scrape worker."""

from __future__ import annotations

import asyncio
import html as html_lib
import io
import json
import logging
import random
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

from bs4 import BeautifulSoup, Tag
from PIL import Image, ImageDraw, ImageFont

from .config import Settings
from .db import Database, utc_now
from .fetcher import (
    ChallengeError,
    Fetcher,
    FetchError,
    allowed_host,
    looks_like_challenge,
    make_fetcher,
)
from .fonts import (
    FontDecodeError,
    FontManager,
    find_bqg_font_url,
    strip_trailing_noise,
)
from .kepub_builder import (
    BUILDER_VERSION,
    build_kepub_file,
    content_hash,
    render_chapter_xhtml,
)
from .traditional import normalize_traditional

log = logging.getLogger(__name__)

BOOK_URL_RE = re.compile(r"^/(\d+)(?:/dir)?/?$")
CHAPTER_PATH_RE = re.compile(r"^/(\d+)/(\d+)(?:_(\d+))?\.html$")


class ScrapeError(Exception):
    pass


@dataclass
class BookMeta:
    title: str
    author: str
    cover_url: str | None


@dataclass
class TocEntry:
    index: int
    cid: str
    url: str
    title: str


@dataclass
class ChapterPage:
    title: str
    book_id: str | None
    cid: str | None
    sid: str | None
    read_type: str
    page_text: str
    paragraphs: list[str]
    stylesheets: list[str]
    next_url: str | None


# --------------------------------------------------------------------- URLs


def canonicalize_book_url(raw_url: str) -> str:
    """Validate a user-supplied twbook book URL and return canonical root URL."""
    raw_url = (raw_url or "").strip()
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")
    host = (parsed.hostname or "").lower()
    if host not in {"twbook.cc", "www.twbook.cc"}:
        raise ValueError("only twbook.cc book URLs are allowed")
    path = parsed.path or ""
    match = BOOK_URL_RE.match(path) or CHAPTER_PATH_RE.match(path)
    if not match:
        raise ValueError(
            "not a twbook.cc book URL "
            "(expected /<book_id>/, /<book_id>/dir, or /<book_id>/<chapter>.html)"
        )
    return f"https://www.twbook.cc/{match.group(1)}/"


def book_id_from_source(source_url: str) -> str:
    parsed = urlparse(source_url)
    match = re.search(r"/(\d+)/?$", parsed.path or "")
    if not match:
        raise ValueError(f"cannot determine book id from {source_url!r}")
    return match.group(1)


def _chapter_url(book_id: str, cid: str) -> str:
    return f"https://www.twbook.cc/{book_id}/{cid}.html"


def _split_page_number(url: str, book_id: str, cid: str) -> int | None:
    parsed = urlparse(url)
    if not allowed_host(parsed.hostname, main_only=True):
        return None
    match = re.match(rf"^/{re.escape(book_id)}/{re.escape(cid)}_(\d+)\.html$", parsed.path or "")
    return int(match.group(1)) if match else None


# ------------------------------------------------------------------ parsers


def _meta_content(soup: BeautifulSoup, prop: str) -> str | None:
    for meta in soup.find_all("meta"):
        if meta.get("property") == prop or meta.get("name") == prop:
            val = meta.get("content")
            if val:
                return str(val).strip()
    return None


def parse_book_root(html: str, base_url: str) -> BookMeta:
    soup = BeautifulSoup(html, "lxml")
    title = _meta_content(soup, "og:novel:book_name")
    if not title:
        h1 = soup.select_one("h1.title") or soup.select_one("h1")
        title = h1.get_text(" ", strip=True) if h1 else ""
    if not title:
        raise ScrapeError("book title not found")
    author = _meta_content(soup, "og:novel:author") or ""
    if not author:
        author_el = soup.select_one(".meta .author") or soup.select_one(".author")
        author = author_el.get_text(" ", strip=True) if author_el else ""
    author = re.sub(r"^作者\s*[:：]\s*", "", author.strip()) or "Unknown"
    cover_url = _meta_content(soup, "og:image")
    if not cover_url:
        img = soup.select_one("#detail .cover img") or soup.select_one(".cover img")
        if img and img.get("src"):
            cover_url = urljoin(base_url, str(img["src"]))
    if cover_url:
        cover_url = urljoin(base_url, cover_url)
    return BookMeta(
        title=normalize_traditional(title),
        author=normalize_traditional(author),
        cover_url=cover_url,
    )


def parse_toc(html: str, book_url: str) -> list[TocEntry]:
    soup = BeautifulSoup(html, "lxml")
    book_id = book_id_from_source(book_url)
    ul = soup.select_one("ul.all")
    if ul is None:
        candidates = soup.select("div.chaplist ul") or soup.find_all("ul")
        best = None
        best_count = 0
        for cand in candidates:
            count = sum(
                1
                for a in cand.find_all("a", href=True)
                if (m := CHAPTER_PATH_RE.match(urlparse(urljoin(book_url, a["href"])).path or ""))
                and m.group(1) == book_id
            )
            if count > best_count:
                best, best_count = cand, count
        ul = best
    if ul is None:
        raise ScrapeError("chapter list not found in TOC page")

    seen: set[str] = set()
    entries: list[TocEntry] = []
    for a in ul.find_all("a", href=True):
        href = urljoin(book_url, str(a["href"]))
        parsed = urlparse(href)
        match = CHAPTER_PATH_RE.match(parsed.path or "")
        if not match or match.group(1) != book_id:
            continue
        cid = match.group(2)
        page = match.group(3)
        if page is not None:
            # Split-page link; only the base chapter gets an index.
            continue
        if cid in seen:
            continue
        seen.add(cid)
        title = normalize_traditional(a.get_text(" ", strip=True))
        if not title:
            title = f"第{len(entries) + 1}章"
        entries.append(
            TocEntry(index=len(entries) + 1, cid=cid, url=_chapter_url(book_id, cid), title=title)
        )
    if not entries:
        raise ScrapeError("TOC contains no chapter links")
    return entries


def _extract_js_field(obj: str, name: str) -> str | None:
    quoted = re.search(rf"{name}\s*:\s*'((?:\\.|[^'])*)'", obj)
    if quoted:
        return quoted.group(1).replace("\\'", "'")
    dquoted = re.search(rf'{name}\s*:\s*"((?:\\.|[^"])*)"', obj)
    if dquoted:
        return dquoted.group(1).replace('\\"', '"')
    bare = re.search(rf"{name}\s*:\s*([^,\s}}]+)", obj)
    if bare:
        return bare.group(1).strip().strip("'\"")
    return None


def _paragraph_text(p: Tag) -> str:
    for bad in p.find_all(["script", "style", "ad"]):
        bad.decompose()
    for br in p.find_all("br"):
        br.replace_with("\n")
    return p.get_text()


def parse_chapter_page(html: str, url: str) -> ChapterPage:
    soup = BeautifulSoup(html, "lxml")
    content = soup.select_one(".chapter-content .content")
    if content is None:
        raise ScrapeError("chapter content container not found")
    direct_p = [c for c in content.children if getattr(c, "name", None) == "p"]
    if not direct_p:
        raise ScrapeError("chapter content has no paragraphs")
    paragraphs = [_paragraph_text(p) for p in direct_p]

    scripts = "\n".join(s.get_text() for s in soup.find_all("script"))
    m = re.search(r"Read\.init\(\s*(\{.*?\})\s*\)", scripts, re.S)
    init = m.group(1) if m else ""
    page_match = re.search(r"pageText\s*=\s*['\"]([^'\"]*)['\"]", scripts)

    stylesheets: list[str] = []
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        if isinstance(rel, str):
            rel = [rel]
        if any(str(r).lower() == "stylesheet" for r in rel):
            href = urljoin(url, str(link["href"]))
            parsed = urlparse(href)
            if parsed.scheme in ("http", "https") and allowed_host(parsed.hostname):
                stylesheets.append(href)

    next_url = None
    foot = soup.select_one(".foot-nav") or soup.select_one(".read-prog-info")
    if foot is not None:
        for a in foot.find_all("a", href=True):
            text = a.get_text(" ", strip=True)
            if "下一章" in text:
                next_url = urljoin(url, str(a["href"]))
                break

    return ChapterPage(
        title=_extract_js_field(init, "title") or "",
        book_id=_extract_js_field(init, "book_id"),
        cid=_extract_js_field(init, "cid"),
        sid=_extract_js_field(init, "sid"),
        read_type=(_extract_js_field(init, "readType") or "1").strip(),
        page_text=page_match.group(1) if page_match else "",
        paragraphs=paragraphs,
        stylesheets=stylesheets,
        next_url=next_url,
    )


def extract_fragment_paragraphs(content_html: str) -> list[str]:
    soup = BeautifulSoup(content_html or "", "lxml")
    ps = soup.find_all("p")
    if ps:
        return [_paragraph_text(p) for p in ps]
    text = soup.get_text("\n", strip=True)
    return [line for line in text.split("\n") if line.strip()]


# ----------------------------------------------------------------- text/clean


def _same_title(text: str, title: str) -> bool:
    def norm(s: str) -> str:
        return re.sub(r"[\s　]+", "", s)

    return norm(text) == norm(title)


def _has_carrier_chars(text: str) -> bool:
    return any(0xAC00 <= ord(ch) <= 0xD7A3 for ch in text)


def clean_lines(raw_paragraphs: list[str], decoder, title: str) -> list[str]:
    lines: list[str] = []
    for raw in raw_paragraphs:
        text = raw
        if decoder is not None:
            text = decoder.decode_text(text)
        elif _has_carrier_chars(text):
            raise ScrapeError("font obfuscation present but no bqg font mapping was resolved")
        text = normalize_traditional(text)
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            cleaned, stripped = strip_trailing_noise(line)
            if stripped:
                log.info("stripped injected 最新章節 noise")
            line = cleaned.strip()
            if line:
                lines.append(line)
    # Some books repeat the chapter title as the first paragraph.
    if lines and _same_title(lines[0], title):
        lines = lines[1:]
    return lines


# -------------------------------------------------------------------- fonts


TC_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]


def _find_tc_font() -> tuple[str, int] | None:
    for candidate in TC_FONT_CANDIDATES:
        path = Path(candidate)
        if not path.exists():
            continue
        index = 0
        if path.suffix.lower() == ".ttc":
            try:
                from fontTools.ttLib import TTCollection

                collection = TTCollection(str(path))
                for i, font in enumerate(collection.fonts):
                    names = [
                        rec.toUnicode()
                        for rec in font["name"].names
                        if rec.nameID in (1, 4, 6)
                    ]
                    if any(
                        ("TC" in n) or ("TW" in n) or ("Traditional" in n) or ("繁體" in n)
                        for n in names
                    ):
                        index = i
                        break
            except Exception:
                index = 0
        return str(path), index
    return None


def generate_fallback_cover(title: str, author: str, out_path: Path) -> None:
    width, height = 600, 800
    image = Image.new("RGB", (width, height), (245, 240, 228))
    draw = ImageDraw.Draw(image)
    font_spec = _find_tc_font()
    try:
        if font_spec:
            title_font = ImageFont.truetype(font_spec[0], 44, index=font_spec[1])
            author_font = ImageFont.truetype(font_spec[0], 26, index=font_spec[1])
        else:
            title_font = ImageFont.load_default()
            author_font = ImageFont.load_default()
    except Exception:
        title_font = ImageFont.load_default()
        author_font = ImageFont.load_default()

    def wrap(text: str, font, max_width: int) -> list[str]:
        lines: list[str] = []
        current = ""
        for ch in text:
            trial = current + ch
            try:
                w = draw.textlength(trial, font=font)
            except Exception:
                w = len(trial) * 20
            if current and w > max_width:
                lines.append(current)
                current = ch
            else:
                current = trial
        if current:
            lines.append(current)
        return lines or [""]

    title_lines = wrap(title or "Untitled", title_font, width - 80)
    y = 200
    for line in title_lines[:10]:
        try:
            w = draw.textlength(line, font=title_font)
        except Exception:
            w = len(line) * 24
        draw.text(((width - w) / 2, y), line, font=title_font, fill=(40, 40, 40))
        y += 60
    author_text = f"作者：{author or 'Unknown'}"
    try:
        w = draw.textlength(author_text, font=author_font)
    except Exception:
        w = len(author_text) * 16
    draw.text(((width - w) / 2, height - 120), author_text, font=author_font, fill=(90, 90, 90))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(out_path, format="JPEG", quality=88)


# ------------------------------------------------------------------- worker


class ScrapeManager:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        fetcher: Fetcher | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.fetcher = fetcher or make_fetcher(settings)
        self.font_manager = FontManager(settings.fonts_dir)
        # Queue entries carry (book_id, token) so a cancelled pending job stays
        # inert even if the same book is enqueued again before its old queue
        # entry is drained.
        self._queue: asyncio.Queue[tuple[str, int]] | None = None
        self._runner: asyncio.Task | None = None
        self._pending: set[str] = set()
        self._pending_tokens: dict[str, int] = {}
        self._next_token = 0
        self._running: set[str] = set()

    # lifecycle -----------------------------------------------------------
    async def start(self) -> None:
        self.db.reset_stale_statuses()
        for book in self.db.list_canonical_books():
            if book.get("built_at"):
                path = Path(book.get("kepub_path") or (self.settings.books_dir / f"{book['id']}.kepub"))
                if not path.is_file():
                    self.db.clear_built_at(book["id"])
        self._queue = asyncio.Queue()
        self._runner = asyncio.create_task(self._run_loop())
        for book in self.db.queued_books():
            self.enqueue(book["id"])

    async def stop(self) -> None:
        if self._runner is not None:
            self._runner.cancel()
            try:
                await self._runner
            except asyncio.CancelledError:
                pass
            self._runner = None
        await self.fetcher.close()

    def is_pending(self, book_id: str) -> bool:
        return book_id in self._pending

    def is_running(self, book_id: str) -> bool:
        return book_id in self._running

    def is_scheduled(self, book_id: str) -> bool:
        """True while the book is in the queue or currently updating."""
        return book_id in self._pending or book_id in self._running

    def enqueue(self, book_id: str) -> bool:
        """Queue a book once; never duplicate pending/running work."""
        if self._queue is None or self.is_scheduled(book_id):
            log.debug("enqueue skipped for %s (already scheduled or queue stopped)", book_id)
            return False
        if self.db.count_memberships(book_id, active_only=True) == 0:
            log.debug("enqueue skipped for %s (no active memberships)", book_id)
            return False
        self._next_token += 1
        token = self._next_token
        self._pending.add(book_id)
        self._pending_tokens[book_id] = token
        self._queue.put_nowait((book_id, token))
        log.debug("enqueued scrape %s (token=%d, pending=%d)", book_id, token, len(self._pending))
        return True

    def cancel_pending(self, book_id: str) -> bool:
        """Drop a queued (not yet running) job for book_id."""
        if book_id not in self._pending:
            return False
        self._pending.discard(book_id)
        self._pending_tokens.pop(book_id, None)
        log.debug("cancelled pending scrape for %s (pending=%d)", book_id, len(self._pending))
        self._restore_status_after_cancel(book_id)
        return True

    def cancel_pending_if_unused(self, book_id: str) -> bool:
        """Cancel queued work when the canonical book has no active memberships."""
        if self.db.count_memberships(book_id, active_only=True) > 0:
            return False
        return self.cancel_pending(book_id)

    def _restore_status_after_cancel(self, book_id: str) -> None:
        book = self.db.get_book(book_id)
        if book is not None and book.get("built_at"):
            # The previously published revision is still valid; do not leave
            # the book stuck in "queued" after its pending refresh was dropped.
            self.db.set_book_status(book_id, "ready", None)

    def enqueue_active_books(self) -> list[str]:
        """Enqueue refresh candidates, returning IDs newly accepted."""
        enqueued: list[str] = []
        for book in self.db.list_active_books_for_refresh():
            if self.enqueue(book["id"]):
                enqueued.append(book["id"])
        return enqueued

    def worker_status(self) -> dict[str, Any]:
        return {
            "running": bool(self._runner is not None and not self._runner.done()),
            "pending": len(self._pending),
            "active": len(self._running),
            "started": self._queue is not None,
        }

    async def _run_loop(self) -> None:
        assert self._queue is not None
        while True:
            book_id, token = await self._queue.get()
            try:
                # A cancelled (or superseded) queue entry is inert.
                if self._pending_tokens.get(book_id) != token:
                    continue
                self._pending_tokens.pop(book_id, None)
                self._pending.discard(book_id)
                if book_id in self._running:
                    continue
                if self.db.count_memberships(book_id, active_only=True) == 0:
                    log.debug("skipping queued %s: no active memberships", book_id)
                    self._restore_status_after_cancel(book_id)
                    continue
                self._running.add(book_id)
                log.debug("worker starting %s", book_id)
                try:
                    await self.scrape_book(book_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("unhandled scrape failure for %s", book_id)
                finally:
                    log.debug("worker finished %s", book_id)
                    self._running.discard(book_id)
            finally:
                self._queue.task_done()

    async def scrape_book(self, book_id: str) -> None:
        book = self.db.get_book(book_id)
        if book is None or book.get("deleted_at"):
            return
        if self.db.count_memberships(book_id, active_only=True) == 0:
            self._restore_status_after_cancel(book_id)
            return
        try:
            await self._scrape(book)
        except ChallengeError as exc:
            log.warning("challenge for %s: %s", book_id, exc)
            self.db.mark_waiting_challenge(book_id, str(exc))
        except Exception as exc:
            log.exception("scrape failed for %s", book_id)
            self.db.set_book_status(book_id, "error", str(exc)[:2000], last_checked_at=True)

    # fetch helpers -------------------------------------------------------
    async def _fetch_html_retry(self, url: str) -> str:
        last: Exception | None = None
        for attempt in range(3):
            try:
                return await self.fetcher.fetch_html(url)
            except ChallengeError:
                raise
            except FetchError as exc:
                last = exc
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
        raise last or FetchError(f"could not fetch {url}")

    async def _fetch_asset_retry(self, url: str) -> bytes:
        last: Exception | None = None
        for attempt in range(3):
            try:
                return await self.fetcher.fetch_asset(url)
            except ChallengeError:
                raise
            except FetchError as exc:
                last = exc
                if attempt < 2:
                    await asyncio.sleep(0.8 * (attempt + 1))
        raise last or FetchError(f"could not fetch asset {url}")

    async def _resolve_decoder(self, page: ChapterPage, page_url: str):
        for css_url in page.stylesheets:
            if not allowed_host(urlparse(css_url).hostname):
                continue
            try:
                css_bytes = await self._fetch_asset_retry(css_url)
            except ChallengeError:
                raise
            except FetchError as exc:
                log.debug("could not fetch stylesheet %s: %s", css_url, exc)
                continue
            css_text = css_bytes.decode("utf-8", "replace")
            font_url = find_bqg_font_url(css_text, css_url)
            if not font_url:
                continue
            if not allowed_host(urlparse(font_url).hostname):
                raise ScrapeError(f"disallowed font host: {font_url}")
            font_bytes = await self._fetch_asset_retry(font_url)
            return self.font_manager.get_decoder(font_bytes)
        raise ScrapeError("could not resolve the bqg font mapping from page stylesheets")

    async def _fetch_transcode(self, book_id: str, cid: str, sid: str | None) -> list[str]:
        query = urlencode({"bid": book_id, "cid": cid, "sid": sid or ""})
        url = f"https://www.twbook.cc/chapter/transcode.html?{query}"
        text = await self._fetch_text_retry(url)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScrapeError(f"invalid transcode JSON: {exc}") from exc
        if int(data.get("status", 0)) != 200:
            raise ScrapeError(f"transcode failed: status={data.get('status')}")
        return extract_fragment_paragraphs(str(data.get("content") or ""))

    async def _fetch_text_retry(self, url: str) -> str:
        last: Exception | None = None
        for attempt in range(3):
            try:
                return await self.fetcher.fetch_text(url)
            except ChallengeError:
                raise
            except FetchError as exc:
                last = exc
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
        raise last or FetchError(f"could not fetch text {url}")

    async def _ensure_cover(self, book_id: str, meta: BookMeta) -> str | None:
        book = self.db.get_book(book_id)
        if book is None:
            return None
        existing = book.get("cover_path")
        if existing and Path(existing).is_file():
            return str(existing)
        out_path = self.settings.covers_dir / f"{book_id}.jpg"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if meta.cover_url:
            try:
                data = await self._fetch_asset_retry(meta.cover_url)
                img = Image.open(io.BytesIO(data))
                img = img.convert("RGB")
                img.save(out_path, format="JPEG", quality=88)
                self.db.set_book_cover(book_id, str(out_path))
                return str(out_path)
            except Exception as exc:
                log.warning("cover fetch failed for %s (%s); using fallback", book_id, exc)
        try:
            generate_fallback_cover(meta.title, meta.author, out_path)
            self.db.set_book_cover(book_id, str(out_path))
            return str(out_path)
        except Exception as exc:
            log.error("fallback cover generation failed for %s: %s", book_id, exc)
            return None

    # chapter fetch -------------------------------------------------------
    async def _fetch_chapter(self, book: dict[str, Any], entry: TocEntry) -> dict[str, Any]:
        db_book_id = book["id"]
        twbook_id = book_id_from_source(book["source_url"])
        title = normalize_traditional(entry.title)
        paragraphs: list[str] = []
        pages = 0
        url: str | None = entry.url
        visited: set[str] = set()
        while url and url not in visited and pages < 50:
            visited.add(url)
            pages += 1
            html = await self._fetch_html_retry(url)
            page = parse_chapter_page(html, url)
            decoder = await self._resolve_decoder(page, url)
            if page.read_type == "2":
                raw = await self._fetch_transcode(twbook_id, entry.cid, page.sid)
            else:
                raw = page.paragraphs
            paragraphs.extend(clean_lines(raw, decoder, title))
            nxt = page.next_url
            if nxt and _split_page_number(nxt, twbook_id, entry.cid) is not None:
                url = nxt
                continue
            break
        if not paragraphs:
            raise ScrapeError(f"chapter {entry.cid} produced no paragraphs")
        content_html = "".join(f"<p>{html_lib.escape(p)}</p>" for p in paragraphs)
        xhtml = render_chapter_xhtml(
            db_book_id,
            entry.index,
            title,
            paragraphs,
            builder_version=BUILDER_VERSION,
        )
        return {
            "title": title,
            "content_html": content_html,
            "chapter_xhtml": xhtml,
            "content_hash": content_hash(xhtml),
        }

    # main scrape ---------------------------------------------------------
    async def _scrape(self, book: dict[str, Any]) -> None:
        book_id = book["id"]
        source_url = canonicalize_book_url(book["source_url"])
        log.debug("scrape start book=%s source=%s", book_id, source_url)
        self.db.set_book_status(book_id, "scraping", None, last_checked_at=True)

        root_html = await self._fetch_html_retry(source_url)
        if looks_like_challenge(root_html):
            raise ChallengeError("Cloudflare challenge on book page")
        meta = parse_book_root(root_html, source_url)
        log.debug("book %s metadata title=%r author=%r cover=%r", book_id, meta.title, meta.author, meta.cover_url)
        self.db.update_book_metadata(book_id, meta.title, meta.author)
        await self._ensure_cover(book_id, meta)

        toc_html = await self._fetch_html_retry(source_url + "dir")
        toc = parse_toc(toc_html, source_url)
        log.debug("book %s TOC entries=%d", book_id, len(toc))
        self.db.update_book_metadata(book_id, meta.title, meta.author, len(toc))

        stored = self.db.get_chapters(book_id)
        if len(toc) < len(stored):
            raise ScrapeError(
                f"TOC has fewer chapters ({len(toc)}) than stored ({len(stored)}); refusing to renumber"
            )
        for i, stored_chapter in enumerate(stored):
            if stored_chapter["source_url"] != toc[i].url:
                raise ScrapeError(
                    f"TOC divergence at chapter {i + 1}: stored {stored_chapter['source_url']} "
                    f"vs TOC {toc[i].url}; refusing to renumber"
                )

        prefix = len(stored)
        log.debug("book %s stored chapters=%d new chapters=%d", book_id, prefix, len(toc) - prefix)
        latest_book = self.db.get_book(book_id) or book
        for entry in toc[prefix:]:
            log.debug("book %s fetching chapter %d/%d %s", book_id, entry.index, len(toc), entry.url)
            result = await self._fetch_chapter(latest_book, entry)
            self.db.stage_chapter(
                book_id,
                entry.index,
                entry.url,
                result["title"],
                result["content_html"],
                result["chapter_xhtml"],
                result["content_hash"],
                BUILDER_VERSION,
                fetched_at=utc_now(),
            )

        book = self.db.get_book(book_id)
        if book is None:
            log.debug("book %s disappeared during scrape", book_id)
            return
        chapters = self.db.get_chapters(book_id)
        if not chapters:
            raise ScrapeError("no chapters available to build")
        built_count = int(book.get("built_chapter_count") or 0)
        chapter_total = len(chapters)
        needs_build = (
            book.get("built_at") is None
            or chapter_total > built_count
            or int(book.get("chapter_count") or 0) > built_count
        )
        if needs_build:
            log.debug("book %s building KEPUB (%d chapters)", book_id, chapter_total)
            self.db.set_book_status(book_id, "building", None)
            out_path = self.settings.books_dir / f"{book_id}.kepub"
            build_kepub_file(
                book,
                chapters,
                book.get("cover_path"),
                out_path,
            )
            self.db.publish_book(
                book_id,
                str(out_path),
                str(uuid.uuid4()),
                chapter_total,
            )
            log.debug("book %s published %s", book_id, out_path)
        else:
            log.debug("book %s unchanged; marking ready", book_id)
            self.db.set_book_status(book_id, "ready", None, last_checked_at=True)
