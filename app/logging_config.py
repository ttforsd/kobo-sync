"""Application logging configuration with Kobo endpoint token redaction."""

from __future__ import annotations

import logging
import re
import sys

from .config import Settings

TOKEN_PATH_RE = re.compile(r"(/kobo/)[^/\s?&#]+")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def redact_kobo_tokens(text: str) -> str:
    return TOKEN_PATH_RE.sub(r"\1<redacted>", text)


class RedactKoboTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "/kobo/" in record.msg:
            record.msg = redact_kobo_tokens(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_kobo_tokens(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    key: redact_kobo_tokens(value) if isinstance(value, str) else value
                    for key, value in record.args.items()
                }
        return True


def _resolve_level(settings: Settings) -> int:
    name = (settings.log_level or ("DEBUG" if settings.debug else "INFO")).upper()
    level = getattr(logging, name, None)
    if not isinstance(level, int):
        level = logging.DEBUG if settings.debug else logging.INFO
    if settings.debug and level > logging.DEBUG:
        level = logging.DEBUG
    return level


def _attach_filter(handler: logging.Handler) -> None:
    if not any(isinstance(f, RedactKoboTokenFilter) for f in handler.filters):
        handler.addFilter(RedactKoboTokenFilter())


def configure_logging(settings: Settings) -> None:
    """Configure app/root/uvicorn logging and redact Kobo tokens in paths."""
    level = _resolve_level(settings)
    root = logging.getLogger()
    root.setLevel(level)

    app_handler = next(
        (h for h in root.handlers if getattr(h, "_kobo_sync_handler", False)), None
    )
    if app_handler is None:
        app_handler = logging.StreamHandler(sys.stdout)
        app_handler._kobo_sync_handler = True  # type: ignore[attr-defined]
        app_handler.setFormatter(logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT))
        root.addHandler(app_handler)
    app_handler.setLevel(level)
    _attach_filter(app_handler)

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        for handler in logger.handlers:
            _attach_filter(handler)

    # Avoid extremely chatty low-level transport/debug noise.
    for name in ("httpcore", "asyncio", "multipart"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.INFO)

    logging.getLogger("app").setLevel(level)
    logging.getLogger("app").debug("logging configured (level=%s debug=%s)", logging.getLevelName(level), settings.debug)
