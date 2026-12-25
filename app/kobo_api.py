"""Kobo sync REST API implementation."""

from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from PIL import Image, ImageOps

from .config import Settings
from .db import Database, utc_now
from .i18n import LANG_COOKIE

log = logging.getLogger(__name__)

STORE_BASE = "https://storeapi.kobo.com"
# Hop-by-hop and local-routing headers that must never go to the official
# store. Everything else the Kobo device sends is forwarded so discovery and
# storefront requests behave like a direct connection; unknown Kobo headers are
# important, and hard-coded allowlists silently drop them.
STORE_REQUEST_HEADERS_EXCLUDED = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "accept-encoding",  # let httpx negotiate and transparently decode
        "origin",
        "referer",
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "x-kobo-synctoken",  # local cursor token; library_sync passes raw store token explicitly
    }
)
STORE_RESPONSE_HEADERS_EXCLUDED = frozenset(
    {
        "content-length",  # recomputed by our response
        "content-encoding",  # httpx already decoded the body
        "transfer-encoding",
        "connection",
        "keep-alive",
        "date",
        "server",
    }
)
# Auth/session response headers that must flow back to the device so it keeps
# the official Kobo session for proxied routes. Local routes authenticate by
# the path token and ignore these.
STORE_AUTH_RESPONSE_HEADERS = (
    "x-kobo-apitoken",
    "x-kobo-userkey",
    "x-kobo-deviceid",
    "x-kobo-deviceauth",
)
LOCAL_FALLBACK_APITOKEN = "e30="

router: APIRouter  # created after require_token is defined


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Database:
    return request.app.state.db


def require_token(token: str, request: Request) -> None:
    user = request.app.state.db.get_user_by_kobo_token(token)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid Kobo token")
    request.state.kobo_user = user


def _kobo_user(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "kobo_user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid Kobo token")
    return user


def _resolve_entitlement(
    db: Database, entitlement_id: str, user: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Resolve a device entitlement id for a user.

    Returns (book_with_entitlement, membership, exists_for_anyone_or_known_book).
    """
    membership = db.get_membership_by_entitlement(int(user["id"]), entitlement_id)
    if membership is not None:
        book = db.get_book(membership["book_id"])
        if book is not None:
            enriched = {
                **book,
                "entitlement_id": membership["entitlement_id"],
                "removed_at": membership.get("removed_at"),
                "deleted_at": membership.get("removed_at"),
            }
            return enriched, membership, True
    return None, None, db.entitlement_exists(entitlement_id)


def _eid(book: dict[str, Any]) -> str:
    return str(book.get("entitlement_id") or book["id"])


router = APIRouter(prefix="/kobo/{token}", dependencies=[Depends(require_token)])


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for", "")
    if peer in {"127.0.0.1", "::1"} and forwarded:
        peer = forwarded.split(",")[0].strip()
    return peer[:64]


def _device_info(request: Request) -> dict[str, str]:
    headers = request.headers
    fields = {
        "model": headers.get("x-kobo-device-model") or headers.get("x-kobo-devicemodel") or "",
        "os": headers.get("x-kobo-device-os") or headers.get("x-kobo-deviceos") or "",
        "app": headers.get("x-kobo-app-version") or headers.get("x-kobo-appversion") or "",
        "device_id": headers.get("x-kobo-deviceid") or "",
    }
    return {k: v[:120] for k, v in fields.items() if v}


def _record_sync_event(
    request: Request, user: dict[str, Any], event_type: str, detail: dict[str, Any]
) -> None:
    """Log a Kobo API event for the admin panel; never break the sync itself."""
    try:
        db = get_db(request)
        device = _device_info(request)
        if device:
            detail = {**detail, "device": device}
        db.record_sync_event(
            int(user["id"]),
            event_type,
            detail,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", "")[:300],
        )
    except Exception as exc:  # pragma: no cover - diagnostics must not break sync
        log.warning("failed to record sync event %s: %s", event_type, exc)


def base_url(request: Request) -> str:
    settings = get_settings(request)
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    host_header = request.headers.get("host") or ""
    parsed = urlparse(f"{request.url.scheme}://{host_header}")
    hostname = (parsed.hostname or "").lower()
    if not hostname or hostname in {"0.0.0.0", "127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=400, detail="cannot derive a usable public base URL")
    scheme = parsed.scheme or "http"
    port = parsed.port
    if port is None:
        # Some clients (including the Kobo device) omit the port from Host
        # even when connected to a non-default port. Recover it from the
        # actual server socket so generated download/cover URLs stay usable.
        server = request.scope.get("server")
        if isinstance(server, (tuple, list)) and len(server) >= 2:
            try:
                server_port = int(server[1])
            except (TypeError, ValueError):
                server_port = 0
            if server_port not in (0, 80, 443):
                port = server_port
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        return f"{scheme}://{host_part}:{port}"
    return f"{scheme}://{host_part}"


# --------------------------------------------------------------- sync token


def encode_sync_token(settings: Settings, db: Database, local_seq: int, raw_store_token: str) -> str:
    payload = {
        "v": 1,
        "instance_id": db.instance_id(),
        "local_seq": int(local_seq),
        "raw_kobo_store_token": raw_store_token or "",
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def decode_sync_token(header: str | None, instance_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {"local_seq": 0, "raw_kobo_store_token": ""}
    if not header:
        return result
    header = header.strip()
    if "." in header:
        # Official Kobo store token on first sync: opaque blob.blob
        result["raw_kobo_store_token"] = header
        return result
    try:
        padded = header + "=" * (-len(header) % 4)
        payload = json.loads(base64.b64decode(padded))
    except Exception:
        return result
    if not isinstance(payload, dict):
        return result
    raw_store = payload.get("raw_kobo_store_token")
    if isinstance(raw_store, str):
        result["raw_kobo_store_token"] = raw_store
    if payload.get("v") == 1 and payload.get("instance_id") == instance_id:
        try:
            result["local_seq"] = max(0, int(payload.get("local_seq", 0)))
        except (TypeError, ValueError):
            result["local_seq"] = 0
    return result


# --------------------------------------------------------------- payloads


def _clean_num(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and float(value).is_integer():
        return int(value)
    return value


def _book_entitlement(book: dict[str, Any], *, removed: bool = False) -> dict[str, Any]:
    eid = _eid(book)
    one_canonical_id = book["id"]
    return {
        "Id": eid,
        "RevisionId": book.get("revision_id") or one_canonical_id,
        "CrossRevisionId": eid,
        "Created": book["created_at"],
        "LastModified": (book.get("deleted_at") or book.get("removed_at"))
        if removed
        else book["last_updated_at"],
        "IsRemoved": bool(removed),
        "Status": "Active",
        "Accessibility": "Full",
        "ActivePeriod": {"From": book["created_at"]},
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "OriginCategory": "Imported",
    }


def _download_urls(
    book: dict[str, Any], settings: Settings, base: str, token: str
) -> list[dict[str, Any]]:
    revision = book.get("revision_id")
    if not revision:
        return []
    path = Path(book.get("kepub_path") or (settings.books_dir / f"{book['id']}.kepub"))
    size = path.stat().st_size if path.is_file() else 0
    return [
        {
            "Format": "KEPUB",
            "Size": size,
            "Url": f"{base}/kobo/{token}/download/{_eid(book)}/{revision}.kepub",
            "Platform": "Generic",
            "DrmType": "None",
        }
    ]


def _book_metadata(
    book: dict[str, Any],
    settings: Settings,
    base: str,
    token: str,
    *,
    include_downloads: bool = True,
) -> dict[str, Any]:
    author = book.get("author") or "Unknown"
    author_list = [author]
    eid = _eid(book)
    metadata = {
        "Categories": ["00000000-0000-0000-0000-000000000001"],
        "ContributorRoles": [{"Name": author}],
        "Contributors": author_list,
        "CoverImageId": eid,
        "CrossRevisionId": eid,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": "",
        "DownloadUrls": (
            _download_urls(book, settings, base, token) if include_downloads else []
        ),
        "EntitlementId": eid,
        "ExternalIds": [],
        "Genre": "00000000-0000-0000-0000-000000000001",
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "Language": book.get("language") or "zh-TW",
        "PhoneticPronunciations": {},
        "PublicationDate": book["created_at"],
        "Publisher": {"Imprint": "", "Name": None},
        "RevisionId": book.get("revision_id") or book["id"],
        "Title": book.get("title") or "",
        "WorkId": eid,
    }
    return metadata


def _normalized_reading_state(book: dict[str, Any], state: dict[str, Any] | None) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if state and state.get("raw_state_json"):
        try:
            parsed = json.loads(state["raw_state_json"])
            if isinstance(parsed, dict):
                raw = parsed
        except (ValueError, TypeError):
            raw = {}
    created = book["created_at"]
    last_modified = (state or {}).get("last_read_time") or created
    status = (state or {}).get("status") or "ReadyToRead"
    out: dict[str, Any] = dict(raw)
    out["EntitlementId"] = _eid(book)
    out["Created"] = created
    out["LastModified"] = last_modified
    out["PriorityTimestamp"] = last_modified

    raw_status = raw.get("StatusInfo") if isinstance(raw.get("StatusInfo"), dict) else {}
    status_info = dict(raw_status)
    status_info["Status"] = status
    status_info["LastModified"] = last_modified
    status_info.setdefault("TimesStartedReading", 0)
    out["StatusInfo"] = status_info

    raw_stats = raw.get("Statistics") if isinstance(raw.get("Statistics"), dict) else {}
    stats = dict(raw_stats)
    stats["LastModified"] = last_modified
    out["Statistics"] = stats

    raw_bookmark = raw.get("CurrentBookmark") if isinstance(raw.get("CurrentBookmark"), dict) else {}
    bookmark = dict(raw_bookmark)
    bookmark["LastModified"] = last_modified
    progress = (state or {}).get("progress_percent")
    if progress is None:
        progress = bookmark.get("ProgressPercent", 0)
    bookmark["ProgressPercent"] = _clean_num(progress if progress is not None else 0)
    if "ContentSourceProgressPercent" in bookmark:
        bookmark["ContentSourceProgressPercent"] = _clean_num(bookmark["ContentSourceProgressPercent"])
    else:
        bookmark["ContentSourceProgressPercent"] = 0
    loc = bookmark.get("Location")
    if isinstance(loc, dict) and state and state.get("location_source"):
        loc["Source"] = state["location_source"]
    out["CurrentBookmark"] = bookmark
    return out


# ------------------------------------------------------------- store proxy


def _filtered_cookie_header(raw: str, request: Request) -> str | None:
    """Drop cookies that belong to this server's own Web UI, keep the rest."""
    drop = {"kobo_session", LANG_COOKIE.lower()}
    try:
        settings = get_settings(request)
        drop.add(settings.session_cookie_name.lower())
    except Exception:
        pass
    kept: list[str] = []
    for part in raw.split(";"):
        item = part.strip()
        if "=" not in item:
            continue
        name = item.split("=", 1)[0].strip().lower()
        if not name or name in drop:
            continue
        kept.append(item)
    return "; ".join(kept) if kept else None


def _store_headers(request: Request, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, val in request.headers.items():
        lname = name.lower()
        if lname in STORE_REQUEST_HEADERS_EXCLUDED:
            continue
        if lname == "cookie":
            filtered = _filtered_cookie_header(val, request)
            if not filtered:
                continue
            val = filtered
        headers[lname] = val
    if extra:
        headers.update(extra)
    return headers


def _rewrite_set_cookie(value: str) -> str:
    """Relay official cookies over our (often HTTP) endpoint.

    Domain/Secure attributes are tied to storeapi.kobo.com/HTTPS and would
    make the device reject the cookie when the API endpoint is our host.
    """
    parts = [p.strip() for p in value.split(";") if p.strip()]
    if not parts:
        return value
    kept = [parts[0]]
    for attr in parts[1:]:
        low = attr.lower()
        if low.startswith("domain="):
            continue
        if low == "secure":
            continue
        if low.replace(" ", "") == "samesite=none":
            continue
        kept.append(attr)
    return "; ".join(kept)


async def _forward_to_store(
    request: Request,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    url = STORE_BASE + "/" + path.lstrip("/")
    headers = _store_headers(request, extra_headers)
    apitoken_state = (
        "dummy"
        if headers.get("x-kobo-apitoken") == LOCAL_FALLBACK_APITOKEN
        else ("present" if headers.get("x-kobo-apitoken") else "absent")
    )
    log.debug(
        "store request %s %s headers=%s authorization=%s apitoken=%s cookie=%s",
        method,
        path,
        ",".join(sorted(headers)),
        "authorization" in headers,
        apitoken_state,
        "cookie" in headers,
    )
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.request(
            method,
            url,
            headers=headers,
            params=list(request.query_params.multi_items()) or None,
            content=body,
        )
    log.debug(
        "store response %s %s status=%s headers=%s set_cookie=%d",
        method,
        path,
        resp.status_code,
        ",".join(sorted({k.lower() for k in resp.headers.keys()})),
        len(resp.headers.get_list("set-cookie")),
    )
    return resp


def _auth_response_headers(resp: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in STORE_AUTH_RESPONSE_HEADERS:
        val = resp.headers.get(name)
        if val:
            headers[name] = val
    return headers


def _passthrough(resp: httpx.Response, extra_headers: dict[str, str] | None = None) -> Response:
    response = Response(content=resp.content, status_code=resp.status_code)
    for name, value in resp.headers.multi_items():
        lname = name.lower()
        if lname in STORE_RESPONSE_HEADERS_EXCLUDED:
            continue
        if lname == "set-cookie":
            value = _rewrite_set_cookie(value)
        response.headers.append(lname, value)
    if extra_headers:
        for name, value in extra_headers.items():
            response.headers[name] = value
    return response


def _is_upstream_auth_rejected(resp: httpx.Response) -> bool:
    return resp.status_code in (401, 403)


async def _proxy_fallback(request: Request, method: str, path: str, body: bytes | None = None) -> Response:
    settings = get_settings(request)
    if not settings.proxy_official_kobo:
        raise HTTPException(status_code=404, detail="not found")
    log.debug("proxy %s %s to official store", method, path)
    try:
        resp = await _forward_to_store(request, method, path, body=body)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"store proxy failed: {exc}") from exc
    if _is_upstream_auth_rejected(resp):
        # The device has no valid official account/session for this route.
        # Fall back to the local view (unknown book/route -> 404).
        log.debug(
            "proxy %s %s rejected upstream (%s); local fallback 404",
            method,
            path,
            resp.status_code,
        )
        raise HTTPException(status_code=404, detail="not found")
    return _passthrough(resp)


# ------------------------------------------------------------- routes: init


def _local_resources(settings: Settings, base: str, token: str) -> dict[str, Any]:
    return {
        "image_host": base,
        "image_url_template": f"{base}/kobo/{token}/{{ImageId}}/{{width}}/{{height}}/false/image.jpg",
        "image_url_quality_template": (
            f"{base}/kobo/{token}/{{ImageId}}/{{width}}/{{height}}/{{Quality}}/{{isGreyscale}}/image.jpg"
        ),
        "library_sync": f"{base}/kobo/{token}/v1/library/sync",
    }


@router.get("/v1/initialization")
async def initialization(token: str, request: Request) -> JSONResponse:
    settings = get_settings(request)
    base = base_url(request)
    resources: dict[str, Any] | None = None
    extra_fields: dict[str, Any] = {}
    upstream_used = False
    auth_headers: dict[str, str] = {}
    if settings.proxy_official_kobo:
        try:
            resp = await _forward_to_store(request, "GET", "/v1/initialization")
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("Resources"), dict):
                    resources = dict(data["Resources"])
                    extra_fields = {k: v for k, v in data.items() if k != "Resources"}
                    upstream_used = True
                    auth_headers = _auth_response_headers(resp)
                    log.debug(
                        "initialization upstream ok: resources=%s top_level_keys=%s auth_headers=%s",
                        ",".join(sorted(resources)),
                        ",".join(sorted(extra_fields)) or "-",
                        ",".join(sorted(auth_headers)) or "-",
                    )
                else:
                    log.debug("initialization upstream payload missing Resources; using local fallback")
            else:
                log.debug(
                    "initialization upstream status=%s; using local fallback",
                    resp.status_code,
                )
        except Exception as exc:
            log.warning("initialization upstream failed, using local resources: %s", exc)
    if resources is None:
        resources = {}
    resources.update(_local_resources(settings, base, token))
    response_headers = dict(auth_headers)
    if not upstream_used:
        # No valid official session: hand the device the local dummy token so
        # local sync still works; proxied routes will fall back locally too.
        response_headers["x-kobo-apitoken"] = LOCAL_FALLBACK_APITOKEN
    elif not response_headers.get("x-kobo-apitoken"):
        # Upstream accepted initialization but returned no new token header:
        # leave the device's existing token untouched instead of clobbering it.
        log.debug("initialization upstream ok without x-kobo-apitoken; keeping device token")
    else:
        log.debug("initialization upstream ok; official auth headers preserved")
    _record_sync_event(
        request,
        _kobo_user(request),
        "initialization",
        {
            "upstream": upstream_used,
            "official_auth": bool(auth_headers),
            "base_url": base,
        },
    )
    content: dict[str, Any] = {"Resources": resources}
    content.update(extra_fields)
    return JSONResponse(
        content=content,
        headers=response_headers,
    )


# ------------------------------------------------------------- routes: sync


def _active_entitlement_entry(
    book: dict[str, Any],
    state: dict[str, Any] | None,
    *,
    is_new: bool,
    include_state: bool,
    settings: Settings,
    base: str,
    token: str,
) -> dict[str, Any]:
    entitlement: dict[str, Any] = {
        "BookEntitlement": _book_entitlement(book, removed=False),
        "BookMetadata": _book_metadata(book, settings, base, token, include_downloads=True),
    }
    if include_state:
        entitlement["ReadingState"] = _normalized_reading_state(book, state)
    key = "NewEntitlement" if is_new else "ChangedEntitlement"
    return {key: entitlement}


def _removed_entitlement_entry(
    book: dict[str, Any], settings: Settings, base: str, token: str
) -> dict[str, Any]:
    return {
        "ChangedEntitlement": {
            "BookEntitlement": _book_entitlement(book, removed=True),
            "BookMetadata": _book_metadata(book, settings, base, token, include_downloads=False),
        }
    }


@router.get("/v1/library/sync")
async def library_sync(token: str, request: Request) -> Response:
    settings = get_settings(request)
    db = get_db(request)
    user = _kobo_user(request)
    instance_id = db.instance_id()
    token_info = decode_sync_token(request.headers.get("x-kobo-synctoken"), instance_id)
    cursor = int(token_info["local_seq"])
    raw_store_token = str(token_info.get("raw_kobo_store_token") or "")
    base = base_url(request)

    snapshot = db.sync_snapshot(cursor, int(user["id"]))
    snapshot_seq = int(snapshot["snapshot_seq"])
    states_by_book = {s["book_id"]: s for s in snapshot["states"]}

    entries: list[dict[str, Any]] = []
    emitted_books: set[str] = set()
    emitted_states: set[str] = set()
    counts = {"new": 0, "changed": 0, "removed": 0, "reading_state": 0}

    for book in snapshot["books"]:
        book_id = book["id"]
        if book.get("deleted_at"):
            if book.get("was_built"):
                entries.append(_removed_entitlement_entry(book, settings, base, token))
                emitted_books.add(book_id)
                counts["removed"] += 1
            continue
        if not book.get("built_at"):
            continue
        created_seq = book.get("created_seq")
        is_new = created_seq is None or int(created_seq) > cursor
        state = states_by_book.get(book_id)
        state_changed = bool(state and state.get("change_seq") is not None and int(state["change_seq"]) > cursor)
        include_state = is_new or state_changed
        entries.append(
            _active_entitlement_entry(
                book,
                state,
                is_new=is_new,
                include_state=include_state,
                settings=settings,
                base=base,
                token=token,
            )
        )
        counts["new" if is_new else "changed"] += 1
        emitted_books.add(book_id)
        if include_state:
            emitted_states.add(book_id)

    for book_id, state in states_by_book.items():
        if book_id in emitted_books or book_id in emitted_states:
            continue
        book = db.get_book_for_user(int(user["id"]), book_id)
        if book is None or not book.get("built_at"):
            continue
        book["entitlement_id"] = state.get("entitlement_id") or book.get("entitlement_id")
        entries.append(
            {"ChangedReadingState": {"ReadingState": _normalized_reading_state(book, state)}}
        )
        emitted_states.add(book_id)
        counts["reading_state"] += 1

    extra_headers: dict[str, str] = {}
    upstream_entries = 0
    if settings.proxy_official_kobo:
        try:
            store_extra: dict[str, str] = {}
            if raw_store_token:
                store_extra["x-kobo-synctoken"] = raw_store_token
            resp = await _forward_to_store(
                request, "GET", "/v1/library/sync", extra_headers=store_extra or None
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    entries.extend(data)
                    upstream_entries = len(data)
                    raw_store_token = resp.headers.get("x-kobo-synctoken") or raw_store_token
                    for h in ("x-kobo-sync", "x-kobo-sync-mode", "x-kobo-recent-reads"):
                        if resp.headers.get(h):
                            extra_headers[h] = resp.headers[h]
                    extra_headers.update(_auth_response_headers(resp))
        except Exception as exc:
            log.warning("store sync merge failed (returning local results): %s", exc)

    new_token = encode_sync_token(settings, db, snapshot_seq, raw_store_token)
    log.debug(
        "library sync user=%s cursor=%s->%s new=%d changed=%d removed=%d reading_state=%d upstream=%d",
        user["username"],
        cursor,
        snapshot_seq,
        counts["new"],
        counts["changed"],
        counts["removed"],
        counts["reading_state"],
        upstream_entries,
    )
    _record_sync_event(
        request,
        user,
        "library_sync",
        {
            "cursor": cursor,
            "to_seq": snapshot_seq,
            **counts,
            "upstream": upstream_entries,
            "returned": len(entries),
            "sync_mode": request.headers.get("x-kobo-sync-mode", ""),
        },
    )
    headers = {"x-kobo-synctoken": new_token}
    headers.update(extra_headers)
    return Response(
        content=json.dumps(entries, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
        headers=headers,
    )


# --------------------------------------------------------- routes: metadata


@router.get("/v1/library/{book_id}/metadata")
async def metadata(book_id: str, token: str, request: Request) -> Response:
    settings = get_settings(request)
    db = get_db(request)
    user = _kobo_user(request)
    book, membership, exists = _resolve_entitlement(db, book_id, user)
    if book and membership and membership.get("removed_at") is None and book.get("built_at"):
        base = base_url(request)
        return JSONResponse(
            content=[_book_metadata(book, settings, base, token, include_downloads=True)]
        )
    if exists and membership is None:
        raise HTTPException(status_code=404, detail="not found")
    return await _proxy_fallback(request, "GET", f"/v1/library/{book_id}/metadata")


# ------------------------------------------------------------ routes: state


def _parse_state_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="malformed state payload")
    states = payload.get("ReadingStates")
    if not isinstance(states, list) or not states or not isinstance(states[0], dict):
        raise HTTPException(status_code=400, detail="missing ReadingStates")
    obj = states[0]
    status_info = obj.get("StatusInfo")
    if not isinstance(status_info, dict) or not status_info.get("Status"):
        raise HTTPException(status_code=400, detail="missing StatusInfo.Status")
    status = status_info.get("Status")
    if status not in ("ReadyToRead", "Reading", "Finished"):
        raise HTTPException(status_code=400, detail="invalid StatusInfo.Status")
    bookmark = obj.get("CurrentBookmark")
    if bookmark is not None and not isinstance(bookmark, dict):
        raise HTTPException(status_code=400, detail="invalid CurrentBookmark")
    bookmark = bookmark or {}
    location = bookmark.get("Location") if isinstance(bookmark.get("Location"), dict) else {}
    try:
        progress = float(bookmark.get("ProgressPercent", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="invalid ProgressPercent") from exc
    return {
        "raw": obj,
        "status": status,
        "progress": progress,
        "location_source": location.get("Source"),
    }


@router.get("/v1/library/{book_id}/state")
async def get_state(book_id: str, token: str, request: Request) -> Response:
    db = get_db(request)
    user = _kobo_user(request)
    book, membership, exists = _resolve_entitlement(db, book_id, user)
    if book is None or membership is None:
        if exists:
            raise HTTPException(status_code=404, detail="not found")
        return await _proxy_fallback(request, "GET", f"/v1/library/{book_id}/state")
    state = db.get_reading_state(int(user["id"]), book["id"])
    return JSONResponse(content=[_normalized_reading_state(book, state)])


@router.put("/v1/library/{book_id}/state")
async def put_state(book_id: str, token: str, request: Request) -> Response:
    db = get_db(request)
    user = _kobo_user(request)
    book, membership, exists = _resolve_entitlement(db, book_id, user)
    if book is None or membership is None:
        if exists:
            raise HTTPException(status_code=404, detail="not found")
        body = await request.body()
        return await _proxy_fallback(request, "PUT", f"/v1/library/{book_id}/state", body)
    entitlement_id = membership["entitlement_id"]
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="malformed JSON") from exc
    parsed = _parse_state_payload(payload)
    row = db.put_reading_state(
        int(user["id"]),
        book["id"],
        json.dumps(parsed["raw"], ensure_ascii=False),
        parsed["status"],
        parsed["progress"],
        parsed["location_source"],
    )
    _record_sync_event(
        request,
        user,
        "state_put",
        {
            "book_id": book["id"],
            "entitlement_id": entitlement_id,
            "title": book.get("title", ""),
            "status": parsed["status"],
            "progress": round(float(parsed["progress"]), 2),
        },
    )
    ts = row["last_read_time"]
    return JSONResponse(
        content={
            "RequestResult": "Success",
            "UpdateResults": [
                {
                    "EntitlementId": entitlement_id,
                    "CurrentBookmarkResult": {"Result": "Success"},
                    "StatisticsResult": {"Result": "Success"},
                    "StatusInfoResult": {"Result": "Success"},
                    "LastModified": ts,
                    "PriorityTimestamp": ts,
                }
            ],
        }
    )


# --------------------------------------------------------- routes: download


@router.get("/download/{book_id}/{revision_id}.kepub")
async def download(book_id: str, revision_id: str, token: str, request: Request) -> FileResponse:
    settings = get_settings(request)
    db = get_db(request)
    user = _kobo_user(request)
    book, membership, _ = _resolve_entitlement(db, book_id, user)
    if (
        not book
        or membership is None
        or membership.get("removed_at") is not None
        or not book.get("built_at")
        or book.get("revision_id") != revision_id
    ):
        raise HTTPException(status_code=404, detail="not found")
    path = Path(book.get("kepub_path") or (settings.books_dir / f"{book['id']}.kepub"))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    log.debug("download user=%s book=%s revision=%s", user["username"], book["id"], revision_id)
    _record_sync_event(
        request,
        user,
        "download",
        {
            "book_id": book["id"],
            "entitlement_id": str(book_id),
            "title": book.get("title", ""),
            "revision": revision_id,
        },
    )
    return FileResponse(
        path,
        media_type="application/epub+zip",
        filename=f"{book_id}.kepub.epub",
    )


# ------------------------------------------------------------ routes: cover


def _serve_cover(book_id: str, width: str, height: str, is_greyscale: str, request: Request) -> Response:
    settings = get_settings(request)
    db = get_db(request)
    try:
        w = int(width)
        h = int(height)
        if not (1 <= w <= 4096 and 1 <= h <= 4096):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid image dimensions")
    grey = str(is_greyscale).lower() in {"true", "1", "yes"}
    user = _kobo_user(request)
    book, membership, exists = _resolve_entitlement(db, book_id, user)
    if membership is None and exists:
        raise HTTPException(status_code=404, detail="cover not found")
    if membership is not None and membership.get("removed_at") is not None:
        raise HTTPException(status_code=404, detail="cover not found")
    cover_path = None
    if book and book.get("cover_path"):
        cover_path = Path(book["cover_path"])
    if cover_path is None or not cover_path.is_file():
        canonical_id = book["id"] if book else book_id
        cover_path = settings.covers_dir / f"{canonical_id}.jpg"
    if cover_path.is_file():
        try:
            with Image.open(cover_path) as img:
                img = img.convert("RGB")
                thumb = ImageOps.contain(img, (w, h), Image.Resampling.LANCZOS)
                if grey:
                    thumb = ImageOps.grayscale(thumb)
                import io

                buf = io.BytesIO()
                thumb.save(buf, format="JPEG", quality=85)
            return Response(content=buf.getvalue(), media_type="image/jpeg")
        except Exception as exc:
            log.warning("cover resize failed for %s: %s", book_id, exc)
    if settings.proxy_official_kobo:
        return RedirectResponse(
            url=f"https://cdn.kobo.com/book-images/{book_id}/{w}/{h}/false/image.jpg",
            status_code=307,
        )
    raise HTTPException(status_code=404, detail="cover not found")


@router.get("/{book_id}/{width}/{height}/{is_greyscale}/image.jpg")
async def cover_image(
    book_id: str, width: str, height: str, is_greyscale: str, token: str, request: Request
) -> Response:
    return _serve_cover(book_id, width, height, is_greyscale, request)


@router.get("/{book_id}/{width}/{height}/{quality}/{is_greyscale}/image.jpg")
async def cover_image_quality(
    book_id: str,
    width: str,
    height: str,
    quality: str,
    is_greyscale: str,
    token: str,
    request: Request,
) -> Response:
    return _serve_cover(book_id, width, height, is_greyscale, request)


# ------------------------------------------------------ device delete/auth


@router.delete("/v1/library/{book_id}")
async def delete_book(book_id: str, token: str, request: Request) -> Response:
    settings = get_settings(request)
    db = get_db(request)
    user = _kobo_user(request)
    book, membership, exists = _resolve_entitlement(db, book_id, user)
    if book is None or membership is None:
        if exists:
            raise HTTPException(status_code=404, detail="not found")
        return await _proxy_fallback(request, "DELETE", f"/v1/library/{book_id}")
    if membership.get("removed_at"):
        return Response(status_code=204)
    db.soft_delete_book(book["id"], int(user["id"]))
    manager = getattr(request.app.state, "scrape_manager", None)
    if manager is not None:
        manager.cancel_pending_if_unused(book["id"])
    _record_sync_event(
        request,
        user,
        "delete",
        {
            "book_id": book["id"],
            "entitlement_id": str(book_id),
            "title": book.get("title", ""),
        },
    )
    return Response(status_code=204)


def _dummy_auth_response(body: Any) -> JSONResponse:
    user_key = ""
    if isinstance(body, dict):
        user_key = str(body.get("UserKey") or "")
    return JSONResponse(
        content={
            "AccessToken": base64.b64encode(secrets.token_bytes(24)).decode("ascii"),
            "RefreshToken": base64.b64encode(secrets.token_bytes(24)).decode("ascii"),
            "TokenType": "Bearer",
            "TrackingId": str(uuid.uuid4()),
            "UserKey": user_key,
        }
    )


def _parse_json_body(body: bytes) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


async def _auth_endpoint(path: str, request: Request) -> Response:
    """Proxy official auth token rotation, falling back to local dummy tokens."""
    settings = get_settings(request)
    body = await request.body()
    if settings.proxy_official_kobo:
        try:
            resp = await _forward_to_store(request, "POST", path, body=body)
            if 200 <= resp.status_code < 300:
                log.debug("auth %s proxied upstream status=%s", path, resp.status_code)
                return _passthrough(resp)
            log.debug(
                "auth %s upstream status=%s; falling back to local dummy tokens",
                path,
                resp.status_code,
            )
        except httpx.HTTPError as exc:
            log.debug("auth %s upstream failed (%s); falling back to local dummy tokens", path, exc)
        except Exception as exc:
            log.warning("auth %s proxy failed, using local dummy tokens: %s", path, exc)
    return _dummy_auth_response(_parse_json_body(body))


@router.post("/v1/auth/device")
async def auth_device(token: str, request: Request) -> Response:
    return await _auth_endpoint("/v1/auth/device", request)


@router.post("/v1/auth/refresh")
async def auth_refresh(token: str, request: Request) -> Response:
    return await _auth_endpoint("/v1/auth/refresh", request)


# -------------------------------------------------- local store fallback
# Startup endpoints belong to the official store. When the device has a valid
# official session they are proxied; otherwise (no account, rejected token,
# upstream outage) we answer with minimal local responses so local sync works.


async def _proxy_or_local_json(
    request: Request, path: str, fallback: dict[str, Any], label: str
) -> Response:
    settings = get_settings(request)
    if settings.proxy_official_kobo:
        method = request.method
        body: bytes | None = None
        if method in ("POST", "PUT", "PATCH"):
            body = await request.body()
        try:
            resp = await _forward_to_store(request, method, path, body=body)
            if 200 <= resp.status_code < 300:
                log.debug("proxied %s %s upstream status=%s", method, path, resp.status_code)
                return _passthrough(resp)
            log.debug(
                "proxy %s %s upstream status=%s; local fallback (%s)",
                method,
                path,
                resp.status_code,
                label,
            )
        except httpx.HTTPError as exc:
            log.debug("proxy %s %s upstream failed (%s); local fallback (%s)", method, path, exc, label)
        except Exception as exc:
            log.warning("proxy %s %s failed, using local fallback: %s", method, path, exc)
    else:
        log.debug("local fallback: %s (proxy disabled)", label)
    return JSONResponse(content=fallback)


@router.api_route("/v1/user/profile", methods=["GET", "POST"])
async def stub_user_profile(request: Request) -> Response:
    return await _proxy_or_local_json(request, "/v1/user/profile", {}, "user profile")


@router.api_route("/v1/user/loyalty/benefits", methods=["GET", "POST"])
async def stub_loyalty_benefits(request: Request) -> Response:
    return await _proxy_or_local_json(
        request, "/v1/user/loyalty/benefits", {"Benefits": {}}, "loyalty benefits"
    )


@router.api_route("/v1/products/books/subscriptions", methods=["GET", "POST"])
async def stub_book_subscriptions(request: Request) -> Response:
    return await _proxy_or_local_json(
        request, "/v1/products/books/subscriptions", {}, "book subscriptions"
    )


@router.api_route("/v1/deals", methods=["GET", "POST"])
async def stub_deals(request: Request) -> Response:
    return await _proxy_or_local_json(request, "/v1/deals", {}, "deals")


@router.api_route("/v1/analytics/gettests", methods=["GET", "POST"])
async def stub_analytics_gettests(request: Request) -> Response:
    test_key = request.headers.get("x-kobo-userkey", "")
    fallback = {"Result": "Success", "TestKey": test_key, "Tests": {}}
    return await _proxy_or_local_json(request, "/v1/analytics/gettests", fallback, "analytics gettests")


@router.get("")
async def top_level(token: str) -> dict[str, Any]:
    return {}


# ------------------------------------------------------------ catch-all proxy


@router.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def catch_all(path: str, token: str, request: Request) -> Response:
    settings = get_settings(request)
    if not path.startswith("v1/") or not settings.proxy_official_kobo:
        raise HTTPException(status_code=404, detail="not found")
    log.debug("catch-all proxy %s /%s", request.method, path)
    body = await request.body()
    return await _proxy_fallback(request, request.method, f"/{path}", body=body or None)
