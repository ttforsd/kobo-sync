"""Password hashing, session helpers, and initial admin bootstrap."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from .config import Settings
from .db import Database

log = logging.getLogger(__name__)

PASSWORD_SCHEME = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS, dklen=32
    )
    return f"{PASSWORD_SCHEME}${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, iterations_raw, salt_hex, digest_hex = stored.split("$", 3)
        if scheme != PASSWORD_SCHEME:
            return False
        iterations = int(iterations_raw)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected)
    )
    return hmac.compare_digest(actual, expected)


def new_kobo_token() -> str:
    return secrets.token_hex(16)


def ensure_admin_user(db: Database, settings: Settings) -> dict:
    """Create the initial admin account if needed and adopt orphaned books."""
    admin = db.get_first_admin() if db.count_users() else None
    if admin is None:
        username = (settings.admin_username or "admin").strip() or "admin"
        existing = db.get_user_by_username(username)
        if existing is not None:
            username = f"{username}-admin"
        password = settings.admin_password or secrets.token_urlsafe(12)
        generated = not bool(settings.admin_password)
        token = settings.kobo_auth_token or new_kobo_token()
        try:
            admin = db.create_user(
                username, hash_password(password), is_admin=True, kobo_token=token
            )
        except ValueError:
            # Token collision fallback (very unlikely on a fresh DB).
            admin = db.create_user(
                username, hash_password(password), is_admin=True, kobo_token=new_kobo_token()
            )
        log.info("created initial admin user %r", username)
        if generated:
            log.warning(
                "ADMIN_PASSWORD not set; generated initial admin password for %s: %s",
                username,
                password,
            )
    adopted = db.assign_orphan_books(int(admin["id"]))
    if adopted:
        log.info("assigned %d existing book(s) to admin user %s", adopted, admin["username"])
    return admin


def session_expiry(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=max(1, days))).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
