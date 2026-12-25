from __future__ import annotations

import logging

from app.config import Settings
from app.logging_config import (
    RedactKoboTokenFilter,
    configure_logging,
    redact_kobo_tokens,
)


def test_env_enables_debug_and_debug_log_level():
    settings = Settings.from_env({"DEBUG": "true"})
    assert settings.debug is True
    assert settings.log_level == "DEBUG"
    off = Settings.from_env({})
    assert off.debug is False and off.log_level == "INFO"
    custom = Settings.from_env({"DEBUG": "1", "LOG_LEVEL": "WARNING"})
    assert custom.debug is True and custom.log_level == "WARNING"


def test_kobo_tokens_are_redacted_from_log_messages():
    text = "GET /kobo/super-secret-token/v1/library/sync?x=1"
    assert redact_kobo_tokens(text) == "GET /kobo/<redacted>/v1/library/sync?x=1"

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1234",
            "GET",
            "/kobo/another-secret/v1/library/sync",
            "1.1",
            200,
        ),
        None,
    )
    RedactKoboTokenFilter().filter(record)
    message = record.getMessage()
    assert "another-secret" not in message
    assert "/kobo/<redacted>/v1/library/sync" in message


def test_configure_logging_sets_debug_level(tmp_path):
    settings = Settings(data_dir=tmp_path, debug=True, log_level="DEBUG")
    configure_logging(settings)
    assert logging.getLogger("app").level == logging.DEBUG
    assert logging.getLogger("app.scraper").getEffectiveLevel() == logging.DEBUG
    assert logging.getLogger("httpcore").level == logging.WARNING
