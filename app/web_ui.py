"""Server-rendered Web UI (per-user library) and hidden admin panel."""

from __future__ import annotations

import json
import re
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .auth import hash_password, new_kobo_token, session_expiry, verify_password
from .config import Settings
from .db import Database
from .i18n import (
    DEFAULT_LANG,
    LANG_COOKIE,
    i18n_context,
    make_translator,
    normalize_lang,
)
from .scraper import canonicalize_book_url
from .scheduler import (
    INTERVAL_META_KEY,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
)

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

QUEUE_STATUSES = {"queued", "scraping", "building"}
CUSTOM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
STATUS_SORT = {"scraping": 0, "building": 1, "queued": 2, "waiting_challenge": 3, "error": 4}


def _safe_next(next_path: str | None, default: str = "/library") -> str:
    if next_path and next_path.startswith("/") and not next_path.startswith("//"):
        return next_path
    return default


def _message_redirect(
    msg: str | None = None,
    error: str | None = None,
    *,
    to: str = "/library",
    params: dict[str, Any] | None = None,
) -> RedirectResponse:
    """Redirect with a flash message key (translated at render time)."""
    query = []
    if msg:
        query.append("msg=" + quote(msg))
    if error:
        query.append("error=" + quote(error))
    for name, value in (params or {}).items():
        query.append(f"m_{name}=" + quote(str(value)))
    sep = "&" if "?" in to else "?"
    url = to + (sep + "&".join(query) if query else "")
    return RedirectResponse(url, status_code=303)


def _flash_text(request: Request, t: Any, key: str | None) -> str | None:
    if not key:
        return None
    params = {
        name[2:]: value
        for name, value in request.query_params.items()
        if name.startswith("m_")
    }
    return t(key, **params)


def _session_user(request: Request) -> dict[str, Any] | None:
    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return None
    return request.app.state.db.get_user_by_session(token)


def _require_login(request: Request) -> dict[str, Any]:
    user = _session_user(request)
    if user is None:
        next_path = request.url.path
        if request.url.query:
            next_path += "?" + request.url.query
        raise HTTPException(
            status_code=303,
            headers={"Location": "/login?next=" + quote(next_path, safe="/?=&")},
        )
    return user


def _require_admin(request: Request) -> dict[str, Any]:
    user = _require_login(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    return user


def _status_label(book: dict[str, Any], t: Any) -> str:
    status = book.get("status") or "queued"
    if status == "scraping":
        total = int(book.get("total_chapters_found") or 0)
        count = int(book.get("chapter_count") or 0)
        return t("status.scraping", count=count, total=total) if total else t("status.scraping_generic")
    key = f"status.{status}"
    label = t(key)
    return status if label == key else label


def _book_view(book: dict[str, Any], t: Any) -> dict[str, Any]:
    out = dict(book)
    out["status_label"] = _status_label(book, t)
    out["can_download"] = bool(book.get("built_at") and not book.get("deleted_at"))
    out["download_url"] = f"/books/{book['id']}/download" if out["can_download"] else None
    status = book.get("status") or "queued"
    out["is_ready"] = status == "ready"
    out["is_preparing"] = status in QUEUE_STATUSES
    out["needs_attention"] = status in ("waiting_challenge", "error")
    cover = book.get("cover_path")
    out["cover_url"] = f"/covers/{book['id']}" if cover and Path(cover).is_file() else None
    pct = book.get("progress_percent")
    out["progress_display"] = f"{round(float(pct), 1)}%" if pct is not None else "0%"
    try:
        out["reading_progress_pct"] = max(0, min(100, round(float(pct)))) if pct is not None else 0
    except (TypeError, ValueError):
        out["reading_progress_pct"] = 0
    total = int(book.get("total_chapters_found") or 0)
    count = int(book.get("chapter_count") or 0)
    if status == "ready":
        out["task_progress_pct"] = 100
    elif total > 0:
        out["task_progress_pct"] = min(100, round(count * 100 / total))
    else:
        out["task_progress_pct"] = 0
    return out


def _base_context(request: Request, active_page: str, user: dict[str, Any]) -> dict[str, Any]:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    i18n = i18n_context(request)
    t = i18n["t"]
    books = [_book_view(b, t) for b in db.list_books(active_only=True, user_id=int(user["id"]))]
    scheduler = getattr(request.app.state, "scheduler_service", None)
    next_run = scheduler.next_run_time() if scheduler else None
    queue_count = sum(1 for b in books if b.get("status") in QUEUE_STATUSES)
    waiting_count = sum(1 for b in books if b.get("status") == "waiting_challenge")
    error_count = sum(1 for b in books if b.get("status") == "error")
    active_tasks = [b for b in books if b.get("status") != "ready"]
    active_tasks.sort(
        key=lambda b: (STATUS_SORT.get(str(b.get("status")), 9), str(b.get("title") or ""))
    )
    return {
        "active_page": active_page,
        "current_user": user,
        "books": books,
        "endpoint_path": f"/kobo/{user['kobo_token']}",
        "next_run": next_run.strftime("%Y-%m-%d %H:%M:%S UTC") if next_run else t("status.not_scheduled"),
        "message": _flash_text(request, t, request.query_params.get("msg")),
        "error": _flash_text(request, t, request.query_params.get("error")),
        "waiting_count": waiting_count,
        "error_count": error_count,
        "queue_count": queue_count,
        "ready_count": sum(1 for b in books if b.get("status") == "ready"),
        "attention_count": waiting_count + error_count,
        "active_tasks": active_tasks,
        "recent_books": books[:6],
        **i18n,
    }


# ------------------------------------------------------------------ language

@router.get("/lang/{lang}")
async def set_language(request: Request, lang: str, next: str = "/"):
    code = normalize_lang(lang) if lang else DEFAULT_LANG
    response = RedirectResponse(_safe_next(next, "/"), status_code=303)
    response.set_cookie(
        LANG_COOKIE,
        code,
        max_age=365 * 86400,
        httponly=False,
        samesite="lax",
        path="/",
    )
    return response


# ------------------------------------------------------------------ auth

@router.get("/login")
async def login_page(request: Request, next: str = "/"):
    if _session_user(request) is not None:
        return RedirectResponse(_safe_next(next, "/"), status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "next": _safe_next(next, "/"),
            "error_key": request.query_params.get("error"),
            **i18n_context(request),
        },
    )


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
):
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    user = db.get_user_by_username(username.strip())
    if user is None or not verify_password(password, user.get("password_hash")):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next": _safe_next(next, "/"),
                "error_key": "login.invalid",
                **i18n_context(request),
            },
            status_code=400,
        )
    session_token = secrets.token_urlsafe(32)
    db.create_session(session_token, int(user["id"]), session_expiry(settings.session_days))
    response = RedirectResponse(_safe_next(next, "/"), status_code=303)
    response.set_cookie(
        settings.session_cookie_name,
        session_token,
        max_age=max(1, settings.session_days) * 86400,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        request.app.state.db.delete_session(token)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return response


# ------------------------------------------------------------- main pages

@router.get("/")
async def home(request: Request):
    user = _require_login(request)
    ctx = _base_context(request, "home", user)
    ctx["book_count"] = len(ctx["books"])
    return templates.TemplateResponse(request, "home.html", ctx)


@router.get("/add")
async def add_page(request: Request):
    user = _require_login(request)
    return templates.TemplateResponse(request, "add.html", _base_context(request, "add", user))


@router.get("/progress")
async def progress_page(request: Request):
    user = _require_login(request)
    return templates.TemplateResponse(
        request, "progress.html", _base_context(request, "progress", user)
    )


@router.get("/library")
async def library_page(request: Request, filter: str = "all"):
    user = _require_login(request)
    ctx = _base_context(request, "library", user)
    books = ctx["books"]
    key = filter if filter in {"all", "ready", "preparing", "attention"} else "all"
    counts = {
        "all": len(books),
        "ready": sum(1 for b in books if b.get("is_ready")),
        "preparing": sum(1 for b in books if b.get("is_preparing")),
        "attention": sum(1 for b in books if b.get("needs_attention")),
    }
    if key == "ready":
        shown = [b for b in books if b.get("is_ready")]
    elif key == "preparing":
        shown = [b for b in books if b.get("is_preparing")]
    elif key == "attention":
        shown = [b for b in books if b.get("needs_attention")]
    else:
        shown = books
    ctx.update(
        {
            "library_books": shown,
            "library_filter": key,
            "library_counts": counts,
        }
    )
    return templates.TemplateResponse(request, "library.html", ctx)


@router.post("/books")
async def add_book(request: Request, url: str = Form(...), next: str = Form("")):
    user = _require_login(request)
    db: Database = request.app.state.db
    manager = request.app.state.scrape_manager
    user_id = int(user["id"])
    try:
        canonical = canonicalize_book_url(url)
    except ValueError as exc:
        return _message_redirect(error=str(exc), to=_safe_next(next, "/add"))
    existing = db.get_book_by_source(canonical, user_id=user_id)
    if existing:
        if existing.get("deleted_at"):
            book_id = existing["id"]
            restored = db.restore_book(book_id, user_id)
            built_path = Path(
                (restored or existing).get("kepub_path")
                or (request.app.state.settings.books_dir / f"{book_id}.kepub")
            )
            if restored and restored.get("built_at") and built_path.is_file():
                return _message_redirect(
                    msg="msg.book_restored",
                    to=_safe_next(next, "/library"),
                )
            if restored and restored.get("built_at"):
                db.clear_built_at(book_id)
            manager.enqueue(book_id)
            return _message_redirect(
                msg="msg.book_restored_rebuild",
                to=_safe_next(next, "/library"),
            )
        return _message_redirect(
            error="error.book_exists",
            to=_safe_next(next, "/add"),
        )
    book_id = str(uuid.uuid4())
    inserted = db.insert_book(book_id, canonical, title=canonical, author="Unknown", user_id=user_id)
    canonical_id = inserted["id"]
    built_path = Path(
        inserted.get("kepub_path")
        or (request.app.state.settings.books_dir / f"{canonical_id}.kepub")
    )
    if inserted.get("built_at") and built_path.is_file():
        # Another user already built this canonical book; join without rescraping.
        return _message_redirect(
            msg="msg.book_added_ready", to=_safe_next(next, "/library")
        )
    if inserted.get("built_at"):
        db.clear_built_at(canonical_id)
    manager.enqueue(canonical_id)
    return _message_redirect(
        msg="msg.book_queued", to=_safe_next(next, "/library")
    )


def _owned_ui_book(request: Request, user: dict[str, Any], book_id: str) -> dict[str, Any]:
    db: Database = request.app.state.db
    book = db.get_book_for_user(int(user["id"]), book_id)
    if book is None and user.get("is_admin"):
        book = db.get_active_book_for_admin(book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="book not found")
    return book


@router.post("/books/{book_id}/refresh")
async def refresh_book(book_id: str, request: Request, next: str = Form("")):
    user = _require_login(request)
    db: Database = request.app.state.db
    manager = request.app.state.scrape_manager
    book = _owned_ui_book(request, user, book_id)
    canonical_id = book["id"]
    if manager.is_scheduled(canonical_id):
        return _message_redirect(
            msg="msg.book_refresh_already", to=_safe_next(next, "/progress")
        )
    db.set_book_status(canonical_id, "queued", None)
    if not manager.enqueue(canonical_id):
        # The queue may be stopped (tests/startup); keep the queued status so
        # the next start picks it up from queued_books().
        pass
    return _message_redirect(
        msg="msg.book_refresh_queued", to=_safe_next(next, "/progress")
    )


@router.post("/books/{book_id}/delete")
async def delete_book(book_id: str, request: Request, next: str = Form("")):
    user = _require_login(request)
    db: Database = request.app.state.db
    manager = request.app.state.scrape_manager
    book = _owned_ui_book(request, user, book_id)
    # Remove only this owner's membership; shared content stays for other users.
    db.soft_delete_book(book["id"], int(book["user_id"]))
    manager.cancel_pending_if_unused(book["id"])
    return _message_redirect(
        msg="msg.book_deleted",
        to=_safe_next(next, "/library"),
    )


@router.get("/books/{book_id}/download")
async def download_book(book_id: str, request: Request):
    user = _require_login(request)
    settings: Settings = request.app.state.settings
    book = _owned_ui_book(request, user, book_id)
    if not book.get("built_at"):
        raise HTTPException(status_code=404, detail="book not built")
    canonical_id = book["id"]
    path = Path(book.get("kepub_path") or (settings.books_dir / f"{canonical_id}.kepub"))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    return FileResponse(path, media_type="application/epub+zip", filename=f"{canonical_id}.kepub.epub")


@router.get("/admin/books/{book_id}/download")
async def admin_download_book(book_id: str, request: Request):
    """Admin download for any canonical book, including books with no active users."""
    admin = _require_admin(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    book = db.get_book(book_id)
    if book is None or not book.get("built_at"):
        raise HTTPException(status_code=404, detail="book not built")
    path = Path(book.get("kepub_path") or (settings.books_dir / f"{book_id}.kepub"))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    try:
        db.record_sync_event(
            int(admin["id"]),
            "admin_download",
            {
                "book_id": book_id,
                "title": book.get("title", ""),
                "revision": book.get("revision_id") or "",
            },
            ip=(request.client.host if request.client else "")[:64],
            user_agent=request.headers.get("user-agent", "")[:300],
        )
    except Exception:
        pass
    return FileResponse(path, media_type="application/epub+zip", filename=f"{book_id}.kepub.epub")


@router.get("/covers/{book_id}")
async def cover(book_id: str, request: Request):
    user = _require_login(request)
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    book = _owned_ui_book(request, user, book_id)
    canonical_id = book["id"]
    path = None
    if book.get("cover_path"):
        path = Path(book["cover_path"])
    if path is None or not path.is_file():
        path = settings.covers_dir / f"{canonical_id}.jpg"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="cover not found")
    return FileResponse(path, media_type="image/jpeg")


@router.get("/api/books")
async def api_books(request: Request):
    user = _session_user(request)
    if user is None:
        return JSONResponse(content={"error": "unauthorized"}, status_code=401)
    db: Database = request.app.state.db
    t = make_translator(request.cookies.get(LANG_COOKIE) or DEFAULT_LANG)
    return JSONResponse(
        content=[
            _book_view(b, t)
            for b in db.list_books(active_only=True, user_id=int(user["id"]))
        ]
    )


# ------------------------------------------------------------------ admin

def _fmt_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _dir_stats(path: Path) -> tuple[int, int]:
    files = 0
    total = 0
    try:
        entries = list(Path(path).rglob("*"))
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_file():
            try:
                total += entry.stat().st_size
                files += 1
            except OSError:
                pass
    return files, total


def _device_label(event: dict[str, Any] | None) -> str:
    if not event:
        return ""
    detail = event.get("detail") or {}
    device = detail.get("device") or {}
    parts = []
    for key in ("model", "os", "app"):
        value = device.get(key)
        if value and str(value) not in parts:
            parts.append(str(value))
    return " · ".join(parts)


def _event_summary(t: Any, event: dict[str, Any] | None) -> str:
    if not event:
        return ""
    detail = event.get("detail") or {}
    kind = event.get("event_type")
    if kind == "initialization":
        text = t("event.init_upstream") if detail.get("upstream") else t("event.init_local")
        base = detail.get("base_url")
        return f"{text} · {base}" if base else text
    if kind == "library_sync":
        text = t(
            "event.sync_summary",
            cursor=detail.get("cursor", 0),
            to_seq=detail.get("to_seq", 0),
            new=detail.get("new", 0),
            changed=detail.get("changed", 0),
            removed=detail.get("removed", 0),
            reading_state=detail.get("reading_state", 0),
        )
        if detail.get("upstream"):
            text += " + " + t("event.upstream_n", n=detail["upstream"])
        return text
    if kind == "state_put":
        return t(
            "event.state_summary",
            title=detail.get("title") or detail.get("book_id", ""),
            status=detail.get("status", ""),
            progress=detail.get("progress", 0),
        )
    if kind == "download":
        return t(
            "event.download_summary",
            title=detail.get("title") or detail.get("book_id", ""),
            revision=detail.get("revision", ""),
        )
    if kind == "admin_download":
        return t(
            "event.admin_download_summary",
            title=detail.get("title") or detail.get("book_id", ""),
            revision=detail.get("revision", ""),
        )
    if kind == "admin_delete_book":
        return t(
            "event.admin_delete_book_summary",
            title=detail.get("title") or detail.get("book_id", ""),
        )
    if kind == "delete":
        return t("event.delete_summary", title=detail.get("title") or detail.get("book_id", ""))
    return json.dumps(detail, ensure_ascii=False) if detail else ""


def _diagnostics(request: Request, t: Any) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    stats = db.diagnostics()
    db_path = Path(settings.db_path)
    wal_path = Path(str(db_path) + "-wal")
    books_files, books_bytes = _dir_stats(settings.books_dir)
    covers_files, covers_bytes = _dir_stats(settings.covers_dir)
    manager = getattr(request.app.state, "scrape_manager", None)
    worker = (
        manager.worker_status()
        if manager is not None and hasattr(manager, "worker_status")
        else {"running": False, "pending": 0, "active": 0}
    )
    scheduler = getattr(request.app.state, "scheduler_service", None)
    next_run = scheduler.next_run_time() if scheduler else None
    if scheduler is not None and hasattr(scheduler, "interval_minutes"):
        interval_minutes = scheduler.interval_minutes()
    else:
        try:
            interval_minutes = int(
                db.get_meta(INTERVAL_META_KEY) or settings.check_interval_minutes
            )
        except (TypeError, ValueError):
            interval_minutes = settings.check_interval_minutes
    return {
        "server_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "stats": stats,
        "db_path": str(db_path),
        "db_size": _fmt_bytes(_file_size(db_path)),
        "wal_size": _fmt_bytes(_file_size(wal_path)),
        "books_path": str(settings.books_dir),
        "books_files": books_files,
        "books_size": _fmt_bytes(books_bytes),
        "covers_path": str(settings.covers_dir),
        "covers_files": covers_files,
        "covers_size": _fmt_bytes(covers_bytes),
        "fetch_mode": settings.fetch_mode,
        "browser_profile_dir": str(settings.browser_profile_dir),
        "public_base_url": settings.public_base_url or t("admin.diag_from_request"),
        "proxy_official_kobo": t("admin.diag_enabled")
        if settings.proxy_official_kobo
        else t("admin.diag_disabled"),
        "check_interval_minutes": max(1, interval_minutes),
        "next_run": next_run.strftime("%Y-%m-%d %H:%M:%S UTC")
        if next_run
        else t("status.not_scheduled"),
        "worker": worker,
        "worker_state": t("admin.diag_worker_running")
        if worker.get("running")
        else t("admin.diag_worker_stopped"),
    }


def _admin_context(request: Request, admin: dict[str, Any]) -> dict[str, Any]:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    ctx = _base_context(request, "admin", admin)
    t = ctx["t"]
    users = db.list_users()
    download_counts = db.download_counts_by_book()
    all_books = []
    for raw_book in db.list_books_for_admin():
        view = _book_view(raw_book, t)
        view["download_count"] = download_counts.get(view["id"], 0)
        all_books.append(view)
    all_books.sort(key=lambda b: (STATUS_SORT.get(str(b.get("status")), 9), str(b.get("title") or "")))
    stats = db.diagnostics()
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    for u in users:
        u["kobo_endpoint"] = f"{base}/kobo/{u['kobo_token']}"
        last_sync = db.latest_sync_for_user(int(u["id"]))
        last_event = db.latest_event_for_user(int(u["id"]))
        u["last_sync"] = last_sync
        u["last_event"] = last_event
        u["last_sync_summary"] = _event_summary(t, last_sync) if last_sync else None
        u["last_sync_device"] = _device_label(last_sync)
        u["last_sync_ip"] = (last_sync or {}).get("ip") or ""
        u["last_sync_device_label"] = _device_label(last_sync) or _device_label(last_event)
    events = []
    for raw in db.list_sync_events(limit=60):
        ev = dict(raw)
        ev["summary"] = _event_summary(t, ev)
        ev["device_label"] = _device_label(ev)
        ev["event_key"] = f"event.{ev.get('event_type', '')}"
        events.append(ev)
    ctx.update(
        {
            "users": users,
            "all_books": all_books,
            "global_book_count": len(all_books),
            "global_queue_count": sum(
                1
                for b in all_books
                if b.get("status") in QUEUE_STATUSES and int(b.get("active_members") or 0) > 0
            ),
            "global_ready_count": sum(1 for b in all_books if b.get("status") == "ready"),
            "global_waiting_count": sum(
                1
                for b in all_books
                if b.get("status") == "waiting_challenge"
                and int(b.get("active_members") or 0) > 0
            ),
            "global_error_count": sum(
                1
                for b in all_books
                if b.get("status") == "error" and int(b.get("active_members") or 0) > 0
            ),
            "global_download_count": stats.get("downloads", 0),
            "global_membership_count": stats.get("memberships_active", 0),
            "global_chapter_count": stats.get("chapters", 0),
            "sync_events": events,
            "diagnostics": _diagnostics(request, t),
        }
    )
    return ctx


@router.get("/admin")
async def admin_page(request: Request):
    admin = _require_admin(request)
    return templates.TemplateResponse(request, "admin.html", _admin_context(request, admin))


def _valid_username(username: str) -> str | None:
    username = username.strip()
    if not (2 <= len(username) <= 50) or any(c.isspace() for c in username):
        return None
    return username


@router.post("/admin/settings/interval")
async def admin_set_interval(request: Request, minutes: str = Form(...)):
    _require_admin(request)
    db: Database = request.app.state.db
    try:
        value = int(str(minutes).strip())
    except (TypeError, ValueError):
        return _message_redirect(error="error.interval_invalid", to="/admin")
    if not (MIN_INTERVAL_MINUTES <= value <= MAX_INTERVAL_MINUTES):
        return _message_redirect(error="error.interval_invalid", to="/admin")
    db.set_meta(INTERVAL_META_KEY, str(value))
    scheduler = getattr(request.app.state, "scheduler_service", None)
    if scheduler is not None:
        scheduler.apply_interval(value)
    return _message_redirect(
        msg="msg.interval_updated", to="/admin", params={"minutes": value}
    )


@router.post("/admin/users")
async def admin_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    is_admin: str | None = Form(None),
):
    _require_admin(request)
    db: Database = request.app.state.db
    clean_username = _valid_username(username)
    if clean_username is None:
        return _message_redirect(error="error.username_invalid", to="/admin")
    if len(password) < 4:
        return _message_redirect(error="error.password_short", to="/admin")
    try:
        user = db.create_user(
            clean_username,
            hash_password(password),
            is_admin=bool(is_admin),
            kobo_token=new_kobo_token(),
        )
    except ValueError as exc:
        return _message_redirect(error=str(exc), to="/admin")
    return _message_redirect(
        msg="msg.user_created",
        to="/admin",
        params={"username": user["username"], "token": user["kobo_token"]},
    )


@router.post("/admin/users/{user_id}/password")
async def admin_reset_password(request: Request, user_id: int, new_password: str = Form(...)):
    _require_admin(request)
    db: Database = request.app.state.db
    target = db.get_user(user_id)
    if target is None:
        return _message_redirect(error="error.user_not_found", to="/admin")
    if len(new_password) < 4:
        return _message_redirect(error="error.password_short", to="/admin")
    db.set_user_password(user_id, hash_password(new_password))
    return _message_redirect(
        msg="msg.password_updated", to="/admin", params={"username": target["username"]}
    )


@router.post("/admin/users/{user_id}/token")
async def admin_regenerate_token(request: Request, user_id: int):
    _require_admin(request)
    db: Database = request.app.state.db
    target = db.get_user(user_id)
    if target is None:
        return _message_redirect(error="error.user_not_found", to="/admin")
    for _ in range(5):
        token = new_kobo_token()
        try:
            db.set_user_kobo_token(user_id, token)
            break
        except ValueError:
            continue
    else:
        return _message_redirect(error="error.token_generation", to="/admin")
    return _message_redirect(
        msg="msg.token_regenerated",
        to="/admin",
        params={"username": target["username"]},
    )


@router.post("/admin/users/{user_id}/token/custom")
async def admin_set_custom_token(request: Request, user_id: int, token: str = Form(...)):
    _require_admin(request)
    db: Database = request.app.state.db
    target = db.get_user(user_id)
    if target is None:
        return _message_redirect(error="error.user_not_found", to="/admin")
    value = token.strip()
    if not CUSTOM_TOKEN_RE.fullmatch(value):
        return _message_redirect(error="error.token_invalid", to="/admin")
    try:
        db.set_user_kobo_token(user_id, value)
    except ValueError:
        return _message_redirect(error="error.token_exists", to="/admin")
    return _message_redirect(
        msg="msg.token_set",
        to="/admin",
        params={"username": target["username"]},
    )


@router.post("/admin/users/{user_id}/role")
async def admin_toggle_role(request: Request, user_id: int):
    admin = _require_admin(request)
    db: Database = request.app.state.db
    if int(admin["id"]) == user_id:
        return _message_redirect(error="error.self_role", to="/admin")
    target = db.get_user(user_id)
    if target is None:
        return _message_redirect(error="error.user_not_found", to="/admin")
    new_role = not bool(target.get("is_admin"))
    db.set_user_admin(user_id, new_role)
    return _message_redirect(
        msg="msg.role_changed_admin" if new_role else "msg.role_changed_user",
        to="/admin",
        params={"username": target["username"]},
    )


@router.post("/admin/users/{user_id}/delete")
async def admin_delete_user(request: Request, user_id: int):
    admin = _require_admin(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    manager = request.app.state.scrape_manager
    if int(admin["id"]) == user_id:
        return _message_redirect(error="error.self_delete", to="/admin")
    target = db.get_user(user_id)
    if target is None:
        return _message_redirect(error="error.user_not_found", to="/admin")
    memberships = db.list_books(
        active_only=False, user_id=user_id, include_removed_for_user=True
    )
    db.delete_user(user_id)
    for book in memberships:
        canonical_id = book["id"]
        # Drop any queued scrape now that this book may have no readers left.
        manager.cancel_pending_if_unused(canonical_id)
        # Only purge shared content when no other user still has a membership row.
        if db.count_memberships(canonical_id) > 0:
            continue
        canonical = db.get_book(canonical_id)
        if canonical is not None:
            _unlink_book_files(settings, canonical_id, canonical)
        db.delete_canonical_book(canonical_id)
    return _message_redirect(
        msg="msg.user_deleted", to="/admin", params={"username": target["username"]}
    )


def _unlink_book_files(settings: Settings, book_id: str, book: dict[str, Any]) -> None:
    for path_str in (
        book.get("kepub_path") or str(settings.books_dir / f"{book_id}.kepub"),
        book.get("cover_path") or str(settings.covers_dir / f"{book_id}.jpg"),
    ):
        try:
            Path(path_str).unlink(missing_ok=True)
        except OSError:
            pass


@router.post("/admin/books/{book_id}/delete")
async def admin_delete_book(request: Request, book_id: str):
    """Delete a canonical book and its content for all users."""
    admin = _require_admin(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    manager = request.app.state.scrape_manager
    book = db.get_book(book_id)
    if book is None:
        return _message_redirect(error="error.book_not_found", to="/admin")
    title = str(book.get("title") or book_id)
    members = db.count_memberships(book_id, active_only=True)
    manager.cancel_pending(book_id)
    _unlink_book_files(settings, book_id, book)
    db.delete_canonical_book(book_id)
    try:
        db.record_sync_event(
            int(admin["id"]),
            "admin_delete_book",
            {"book_id": book_id, "title": title, "members": members},
            ip=(request.client.host if request.client else "")[:64],
            user_agent=request.headers.get("user-agent", "")[:300],
        )
    except Exception:
        pass
    return _message_redirect(
        msg="msg.admin_book_deleted", to="/admin", params={"title": title}
    )
