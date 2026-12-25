"""Application configuration loaded from the environment / .env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from dotenv import load_dotenv

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/161.0.0.0 Safari/537.36"
)


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


def _float(value: str | None, default: float) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except ValueError:
        return default


@dataclass
class Settings:
    data_dir: Path = Path("./data")
    host: str = "0.0.0.0"
    port: int = 8083
    public_base_url: str = ""
    kobo_auth_token: str = "change-me-to-a-random-hex-string"
    check_interval_minutes: int = 360  # 6 hours
    proxy_official_kobo: bool = True
    fetch_mode: str = "browser"
    browser_cdp_url: str = ""
    browser_profile_dir: Path | None = None
    browser_challenge_timeout_sec: int = 120
    scrape_delay_min_sec: float = 1.0
    scrape_delay_max_sec: float = 2.5
    human_break_every_min_pages: int = 20
    human_break_every_max_pages: int = 40
    human_break_min_sec: float = 5.0
    human_break_max_sec: float = 15.0
    twbook_cookie: str = ""
    twbook_user_agent: str = DEFAULT_USER_AGENT
    page_timeout_sec: int = 45
    admin_username: str = "admin"
    admin_password: str = ""
    session_days: int = 30
    session_cookie_name: str = "kobo_session"
    debug: bool = False
    log_level: str = "INFO"

    books_dir: Path = field(init=False)
    covers_dir: Path = field(init=False)
    fonts_dir: Path = field(init=False)
    db_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.books_dir = self.data_dir / "books"
        self.covers_dir = self.data_dir / "covers"
        self.fonts_dir = self.data_dir / "fonts"
        self.db_path = self.data_dir / "app.db"
        if self.browser_profile_dir is None or str(self.browser_profile_dir) == "":
            self.browser_profile_dir = self.data_dir / "browser-profile"
        else:
            self.browser_profile_dir = Path(self.browser_profile_dir)
        if self.scrape_delay_max_sec < self.scrape_delay_min_sec:
            self.scrape_delay_max_sec = self.scrape_delay_min_sec

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        data_dir = Path(source.get("DATA_DIR", "./data"))
        profile_raw = source.get("BROWSER_PROFILE_DIR", "").strip()
        debug = _bool(source.get("DEBUG"), False)
        log_level = (
            source.get("LOG_LEVEL") or ("DEBUG" if debug else "INFO")
        ).strip().upper()
        return cls(
            data_dir=data_dir,
            host=source.get("HOST", "0.0.0.0"),
            port=_int(source.get("PORT"), 8083),
            public_base_url=source.get("PUBLIC_BASE_URL", "").strip(),
            kobo_auth_token=source.get("KOBO_AUTH_TOKEN", "change-me-to-a-random-hex-string"),
            check_interval_minutes=_int(source.get("CHECK_INTERVAL_MINUTES"), 360),
            proxy_official_kobo=_bool(source.get("PROXY_OFFICIAL_KOBO"), True),
            fetch_mode=(source.get("TWBOOK_FETCH_MODE", "browser") or "browser").strip().lower(),
            browser_cdp_url=source.get("BROWSER_CDP_URL", "").strip(),
            browser_profile_dir=Path(profile_raw) if profile_raw else None,
            browser_challenge_timeout_sec=_int(source.get("BROWSER_CHALLENGE_TIMEOUT_SEC"), 120),
            scrape_delay_min_sec=_float(source.get("SCRAPE_DELAY_MIN_SEC"), 1.0),
            scrape_delay_max_sec=_float(source.get("SCRAPE_DELAY_MAX_SEC"), 2.5),
            human_break_every_min_pages=_int(source.get("HUMAN_BREAK_EVERY_MIN_PAGES"), 20),
            human_break_every_max_pages=_int(source.get("HUMAN_BREAK_EVERY_MAX_PAGES"), 40),
            human_break_min_sec=_float(source.get("HUMAN_BREAK_MIN_SEC"), 5.0),
            human_break_max_sec=_float(source.get("HUMAN_BREAK_MAX_SEC"), 15.0),
            twbook_cookie=source.get("TWBOOK_COOKIE", "").strip(),
            twbook_user_agent=source.get("TWBOOK_USER_AGENT", "") or DEFAULT_USER_AGENT,
            admin_username=(source.get("ADMIN_USERNAME", "admin") or "admin").strip(),
            admin_password=source.get("ADMIN_PASSWORD", ""),
            session_days=_int(source.get("SESSION_DAYS"), 30),
            debug=debug,
            log_level=log_level,
        )

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.books_dir, self.covers_dir, self.fonts_dir, self.browser_profile_dir):
            Path(path).mkdir(parents=True, exist_ok=True)

    @property
    def endpoint_path(self) -> str:
        return f"/kobo/{self.kobo_auth_token}"


def get_settings() -> Settings:
    load_dotenv(override=False)
    return Settings.from_env()
