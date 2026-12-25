"""HTML/asset fetchers: headed Playwright Chromium (primary) and HTTP fallback."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from abc import ABC, abstractmethod
from urllib.parse import urljoin, urlparse

import httpx

from .config import Settings

log = logging.getLogger(__name__)

MAIN_HOSTS = {"twbook.cc", "www.twbook.cc"}
CHALLENGE_MARKERS = (
    "Just a moment...",
    "Attention Required",
    "cf-mitigated",
    "challenge-platform",
    "Enable JavaScript and cookies to continue",
)


class FetchError(Exception):
    pass


class ChallengeError(FetchError):
    """Cloudflare challenge persisted or blocked the request."""


def allowed_host(host: str | None, *, main_only: bool = False) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    if main_only:
        return host in MAIN_HOSTS
    return host in MAIN_HOSTS or host.endswith(".twbook.cc")


def validate_url(url: str, *, main_only: bool = False) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"unsupported URL scheme: {url!r}")
    if not allowed_host(parsed.hostname, main_only=main_only):
        raise FetchError(f"host not allowed: {parsed.hostname!r}")
    return url


def looks_like_challenge(html: str, title: str = "") -> bool:
    sample = f"{title}\n{html[:8000]}"
    return any(marker in sample for marker in CHALLENGE_MARKERS)


class Fetcher(ABC):
    @abstractmethod
    async def fetch_html(self, url: str) -> str:
        ...

    @abstractmethod
    async def fetch_asset(self, url: str) -> bytes:
        ...

    async def fetch_text(self, url: str) -> str:
        """Fetch a JSON/text endpoint (e.g. transcode) using the same session."""
        return (await self.fetch_asset(url)).decode("utf-8")

    async def close(self) -> None:
        return None


class HttpFetcher(Fetcher):
    """Fallback direct HTTP fetcher (requires TWBOOK_COOKIE to pass challenges)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        headers = {
            "User-Agent": settings.twbook_user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        }
        if settings.twbook_cookie:
            headers["Cookie"] = settings.twbook_cookie
        self._client = httpx.AsyncClient(headers=headers, timeout=settings.page_timeout_sec)
        self._nav_count = 0

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_allowed(self, url: str, *, main_only: bool) -> httpx.Response:
        current = validate_url(url, main_only=main_only)
        for _ in range(5):
            resp = await self._client.get(current, follow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                nxt = urljoin(current, resp.headers["location"])
                validate_url(nxt, main_only=False)
                current = nxt
                continue
            return resp
        raise FetchError("too many redirects")

    async def fetch_html(self, url: str) -> str:
        validate_url(url, main_only=True)
        if self._nav_count:
            await asyncio.sleep(
                random.uniform(
                    self.settings.scrape_delay_min_sec, self.settings.scrape_delay_max_sec
                )
            )
        self._nav_count += 1
        try:
            resp = await self._get_allowed(url, main_only=True)
        except httpx.HTTPError as exc:
            raise FetchError(f"HTTP error fetching {url}: {exc}") from exc
        if resp.headers.get("cf-mitigated", "").lower() == "challenge" or (
            resp.status_code == 403 and looks_like_challenge(resp.text)
        ):
            raise ChallengeError(f"Cloudflare challenge at {url}")
        if resp.status_code >= 400:
            raise FetchError(f"HTTP {resp.status_code} fetching {url}")
        if looks_like_challenge(resp.text):
            raise ChallengeError(f"Cloudflare challenge at {url}")
        return resp.text

    async def fetch_asset(self, url: str) -> bytes:
        validate_url(url, main_only=False)
        try:
            resp = await self._get_allowed(url, main_only=False)
        except httpx.HTTPError as exc:
            raise FetchError(f"HTTP error fetching asset {url}: {exc}") from exc
        if resp.headers.get("cf-mitigated", "").lower() == "challenge" or (
            resp.status_code == 403 and looks_like_challenge(resp.text)
        ):
            raise ChallengeError(f"Cloudflare challenge fetching asset {url}")
        if resp.status_code >= 400:
            raise FetchError(f"HTTP {resp.status_code} fetching asset {url}")
        return resp.content

    async def fetch_text(self, url: str) -> str:
        validate_url(url, main_only=True)
        try:
            resp = await self._get_allowed(url, main_only=True)
        except httpx.HTTPError as exc:
            raise FetchError(f"HTTP error fetching {url}: {exc}") from exc
        if resp.headers.get("cf-mitigated", "").lower() == "challenge" or (
            resp.status_code == 403 and looks_like_challenge(resp.text)
        ):
            raise ChallengeError(f"Cloudflare challenge at {url}")
        if resp.status_code >= 400:
            raise FetchError(f"HTTP {resp.status_code} fetching {url}")
        return resp.text


class BrowserFetcher(Fetcher):
    """Primary fetcher: headed Chromium via Playwright (persistent or CDP)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._started = False
        self._start_lock = asyncio.Lock()
        self._nav_count = 0
        self._next_break = random.randint(
            settings.human_break_every_min_pages, max(settings.human_break_every_min_pages, settings.human_break_every_max_pages)
        )
        self._asset_client = httpx.AsyncClient(
            headers={
                "User-Agent": settings.twbook_user_agent,
                "Accept": "*/*",
            },
            timeout=settings.page_timeout_sec,
        )

    async def _ensure_started(self) -> None:
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            try:
                from playwright.async_api import async_playwright
            except Exception as exc:  # pragma: no cover
                raise FetchError(f"Playwright unavailable: {exc}") from exc
            try:
                self._pw = await async_playwright().start()
                if self.settings.browser_cdp_url:
                    self._browser = await self._pw.chromium.connect_over_cdp(
                        self.settings.browser_cdp_url
                    )
                    contexts = self._browser.contexts
                    self._context = contexts[0] if contexts else await self._browser.new_context(
                        locale="zh-TW", timezone_id="Asia/Taipei",
                        viewport={"width": 1280, "height": 900},
                    )
                else:
                    browser_args = [
                        "--disable-blink-features=AutomationControlled",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ]
                    if hasattr(os, "geteuid") and os.geteuid() == 0:
                        browser_args.append("--no-sandbox")
                    self._context = await self._pw.chromium.launch_persistent_context(
                        str(self.settings.browser_profile_dir),
                        headless=False,
                        viewport={"width": 1280, "height": 900},
                        locale="zh-TW",
                        timezone_id="Asia/Taipei",
                        ignore_default_args=["--enable-automation"],
                        args=browser_args,
                    )
                    self._browser = self._context.browser
                self._page = (
                    self._context.pages[0]
                    if getattr(self._context, "pages", None)
                    else await self._context.new_page()
                )
                self._started = True
            except Exception as exc:
                await self.close()
                raise FetchError(f"could not start headed Chromium: {exc}") from exc

    async def _human_pause(self, lo: float, hi: float) -> None:
        await asyncio.sleep(random.uniform(lo, hi))

    async def _mouse_wander(self, steps: int = 2) -> None:
        if self._page is None:
            return
        try:
            viewport = self._page.viewport_size or {"width": 1280, "height": 900}
            for _ in range(steps):
                await self._page.mouse.move(
                    random.randint(60, viewport["width"] - 60),
                    random.randint(60, viewport["height"] - 60),
                    steps=random.randint(8, 22),
                )
                await asyncio.sleep(random.uniform(0.04, 0.12))
        except Exception:
            pass

    async def _scroll_a_bit(self, chunks: int = 2) -> None:
        if self._page is None:
            return
        try:
            for _ in range(chunks):
                await self._page.mouse.wheel(0, random.randint(160, 480))
                await asyncio.sleep(random.uniform(0.3, 0.8))
        except Exception:
            pass

    async def _wait_challenge(self, url: str) -> str | None:
        """Poll until a challenge clears; return HTML or raise ChallengeError."""
        assert self._page is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.browser_challenge_timeout_sec
        while loop.time() < deadline:
            await self._mouse_wander(1)
            if random.random() < 0.4:
                await self._scroll_a_bit(1)
            await asyncio.sleep(random.uniform(1.0, 2.2))
            try:
                title = await self._page.title()
                html = await self._page.content()
            except Exception:
                continue
            if not looks_like_challenge(html, title):
                return html
        raise ChallengeError(
            f"Cloudflare challenge did not clear within "
            f"{self.settings.browser_challenge_timeout_sec}s at {url}"
        )

    async def fetch_html(self, url: str) -> str:
        validate_url(url, main_only=True)
        await self._ensure_started()
        assert self._page is not None
        from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

        if self._nav_count > 0:
            await self._human_pause(
                self.settings.scrape_delay_min_sec, self.settings.scrape_delay_max_sec
            )
        self._nav_count += 1
        log.debug("browser navigating to %s", url)
        try:
            resp = await self._page.goto(
                url, wait_until="domcontentloaded", timeout=self.settings.page_timeout_sec * 1000
            )
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            raise FetchError(f"browser navigation failed for {url}: {exc}") from exc
        final_url = self._page.url
        if not allowed_host(urlparse(final_url).hostname, main_only=True):
            raise FetchError(f"browser redirected to disallowed host: {final_url}")

        try:
            await self._page.wait_for_load_state("load", timeout=10000)
        except Exception:
            pass

        title = ""
        try:
            title = await self._page.title()
        except Exception:
            pass
        html = await self._page.content()
        status = resp.status if resp else None
        if (
            (status == 403 and looks_like_challenge(html, title))
            or looks_like_challenge(html, title)
            or (resp is not None and resp.headers.get("cf-mitigated", "").lower() == "challenge")
        ):
            log.debug("challenge detected at %s; waiting for it to clear", url)
            # Give Cloudflare JS a chance to solve the challenge automatically.
            await self._mouse_wander(2)
            html = await self._wait_challenge(url)
            title = ""
            try:
                title = await self._page.title()
            except Exception:
                pass
            if looks_like_challenge(html, title):
                raise ChallengeError(f"Cloudflare challenge at {url}")
        elif status is not None and status >= 400:
            raise FetchError(f"HTTP {status} in browser for {url}")

        await self._mouse_wander(2)
        if random.random() < 0.7:
            await self._scroll_a_bit(2)

        self._next_break -= 1
        if self._next_break <= 0:
            await self._human_pause(
                self.settings.human_break_min_sec, self.settings.human_break_max_sec
            )
            self._next_break = random.randint(
                self.settings.human_break_every_min_pages,
                max(self.settings.human_break_every_min_pages, self.settings.human_break_every_max_pages),
            )

        final_html = await self._page.content()
        if looks_like_challenge(final_html):
            raise ChallengeError(f"Cloudflare challenge at {url}")
        log.debug("browser fetch complete %s (status=%s, %d chars)", url, status, len(final_html))
        return final_html

    async def fetch_asset(self, url: str) -> bytes:
        validate_url(url, main_only=False)
        try:
            resp = await self._asset_client.get(url, follow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                nxt = urljoin(url, resp.headers["location"])
                validate_url(nxt, main_only=False)
                resp = await self._asset_client.get(nxt)
            content_type = resp.headers.get("content-type", "")
            if resp.status_code == 200 and not (
                "html" in content_type.lower() and looks_like_challenge(resp.text[:4000])
            ):
                return resp.content
        except httpx.HTTPError:
            pass
        # Fallback through the browser context's request API (shares cookies).
        await self._ensure_started()
        try:
            bresp = await self._context.request.get(url)  # type: ignore[union-attr]
            if bresp.status == 200:
                return await bresp.body()
            if bresp.status == 403:
                raise ChallengeError(f"Cloudflare challenge fetching asset {url}")
            raise FetchError(f"HTTP {bresp.status} fetching asset {url}")
        except FetchError:
            raise
        except Exception as exc:
            raise FetchError(f"could not fetch asset {url}: {exc}") from exc

    async def fetch_text(self, url: str) -> str:
        validate_url(url, main_only=True)
        await self._ensure_started()
        try:
            bresp = await self._context.request.get(url)  # type: ignore[union-attr]
            text = await bresp.text()
            if bresp.status == 200:
                if looks_like_challenge(text[:4000]):
                    raise ChallengeError(f"Cloudflare challenge at {url}")
                return text
            if bresp.status == 403:
                raise ChallengeError(f"Cloudflare challenge at {url}")
            raise FetchError(f"HTTP {bresp.status} fetching {url}")
        except FetchError:
            raise
        except Exception as exc:
            raise FetchError(f"could not fetch text {url}: {exc}") from exc

    async def close(self) -> None:
        await self._asset_client.aclose()
        try:
            if self._context is not None and not self.settings.browser_cdp_url:
                await self._context.close()
            elif self._browser is not None and not self.settings.browser_cdp_url:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._started = False
        self._pw = self._browser = self._context = self._page = None


def make_fetcher(settings: Settings) -> Fetcher:
    if settings.fetch_mode == "http":
        return HttpFetcher(settings)
    return BrowserFetcher(settings)
