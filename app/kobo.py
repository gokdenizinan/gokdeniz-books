from __future__ import annotations

import base64
import io
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image

from .db import db_conn, get_user_by_kobo_token, utcnow_iso
from .library import update_progress_from_kobo

logger = logging.getLogger("uvicorn.error")
router = APIRouter()

EPOCH_MIN = "1970-01-01T00:00:00Z"


def _parse_iso(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _decode_sync_token(header_val: str | None) -> dict:
    default = {
        "books_last_created": 0.0,
        "books_last_modified": 0.0,
        "reading_state_last_modified": 0.0,
        "archive_last_modified": 0.0,
    }
    if not header_val or "." in header_val:
        return default
    try:
        padded = header_val + "=" * (-len(header_val) % 4)
        obj = json.loads(base64.b64decode(padded).decode("utf-8"))
        data = obj.get("data", {})
        for k in default:
            default[k] = float(data.get(k, 0.0) or 0.0)
    except Exception:
        pass
    return default


def _encode_sync_token(data: dict) -> str:
    payload = {"version": "1-1-0", "data": data}
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8")


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}".rstrip("/")


def _require_token(token: str):
    with db_conn() as conn:
        user = get_user_by_kobo_token(conn, token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid Kobo token")
        return dict(user)


def _kobo_entitlement(book: dict, archived: bool = False) -> dict:
    return {
        "Accessibility": "Full",
        "ActivePeriod": {"From": utcnow_iso()},
        "Created": book["created_at"],
        "CrossRevisionId": book["uuid"],
        "Id": book["uuid"],
        "IsRemoved": archived,
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "LastModified": book["updated_at"],
        "OriginCategory": "Imported",
        "RevisionId": book["uuid"],
        "Status": "Active",
    }


def _kobo_metadata(book: dict, base_url: str, token: str) -> dict:
    download_urls = []
    if book.get("kepub_path") and Path(book["kepub_path"]).exists():
        download_urls.append(
            {
                "Format": "KEPUB",
                "Size": int(book["kepub_size"] or Path(book["kepub_path"]).stat().st_size),
                "Url": f"{base_url}/kobo/{token}/download/{book['id']}/kepub",
                "Platform": "Generic",
                "DrmType": "None",
            }
        )
    elif book.get("epub_path") and Path(book["epub_path"]).exists():
        download_urls.append(
            {
                "Format": "EPUB3",
                "Size": int(book["epub_size"] or Path(book["epub_path"]).stat().st_size),
                "Url": f"{base_url}/kobo/{token}/download/{book['id']}/epub",
                "Platform": "Generic",
                "DrmType": "None",
            }
        )

    authors = [a.strip() for a in (book.get("authors") or "").split(",") if a.strip()]
    return {
        "Categories": ["00000000-0000-0000-0000-000000000001"],
        "Contributors": authors or None,
        "ContributorRoles": [{"Name": a} for a in authors],
        "CoverImageId": book["uuid"],
        "CrossRevisionId": book["uuid"],
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": book.get("description") or None,
        "DownloadUrls": download_urls,
        "EntitlementId": book["uuid"],
        "ExternalIds": [],
        "Genre": "00000000-0000-0000-0000-000000000001",
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": False,
        "Language": (book.get("language") or "tr")[:2],
        "PhoneticPronunciations": {},
        "PublicationDate": book["created_at"],
        "Publisher": {"Imprint": "", "Name": book.get("publisher") or None},
        "RevisionId": book["uuid"],
        "Title": book["title"],
        "WorkId": book["uuid"],
    }


def _kobo_reading_state(book: dict, rs: dict) -> dict:
    last_mod = rs.get("updated_at") or book["created_at"]
    pct_raw = float(rs.get("percentage") or 0.0) * 100.0
    chap_raw = float(rs.get("chapter_progress") or 0.0) * 100.0
    pct_int = max(0, min(100, int(round(pct_raw))))
    chap_int = max(0, min(100, int(round(chap_raw))))

    bookmark: dict = {
        "LastModified": last_mod,
        "ProgressPercent": pct_int,
        "ContentSourceProgressPercent": chap_int,
    }
    if rs.get("kobo_location_source") and rs.get("kobo_location_value"):
        bookmark["Location"] = {
            "Value": rs["kobo_location_value"],
            "Type": rs.get("kobo_location_type") or "KoboSpan",
            "Source": rs["kobo_location_source"],
        }

    status = rs.get("kobo_status") or ("Finished" if pct_int >= 99 else ("Reading" if pct_int > 0 else "ReadyToRead"))
    times_started = int(rs.get("times_started") or 0)
    if status in ("Reading", "Finished") and times_started == 0:
        times_started = 1
    status_info: dict = {
        "LastModified": last_mod,
        "Status": status,
        "TimesStartedReading": times_started,
    }
    if status_info["TimesStartedReading"] > 0:
        status_info["LastTimeStartedReading"] = last_mod

    stats: dict = {"LastModified": last_mod}
    if rs.get("spent_minutes"):
        stats["SpentReadingMinutes"] = int(rs["spent_minutes"])
    if rs.get("remaining_minutes"):
        stats["RemainingTimeMinutes"] = int(rs["remaining_minutes"])

    return {
        "EntitlementId": book["uuid"],
        "Created": book["created_at"],
        "LastModified": last_mod,
        "PriorityTimestamp": last_mod,
        "StatusInfo": status_info,
        "Statistics": stats,
        "CurrentBookmark": bookmark,
    }


@router.get("/kobo/{token}/v1/initialization")
def kobo_init(token: str, request: Request):
    _require_token(token)
    base = _base_url(request)
    resources = {
        "account_page": f"{base}/",
        "account_page_rakuten": f"{base}/",
        "add_entitlement": f"{base}/kobo/{token}/v1/library/{{RevisionIds}}",
        "affiliaterequest": f"{base}/kobo/{token}/v1/affiliate",
        "assets": f"{base}/kobo/{token}/v1/assets",
        "book": f"{base}/kobo/{token}/v1/products/books/{{ProductId}}",
        "book_detail_page": f"{base}/",
        "book_landing_page": f"{base}/",
        "book_subscription": f"{base}/kobo/{token}/v1/products/books/subscriptions",
        "categories": f"{base}/kobo/{token}/v1/categories",
        "configuration_data": f"{base}/kobo/{token}/v1/configuration",
        "delete_entitlement": f"{base}/kobo/{token}/v1/library/{{Ids}}",
        "delete_tag": f"{base}/kobo/{token}/v1/library/tags/{{TagId}}",
        "delete_tag_items": f"{base}/kobo/{token}/v1/library/tags/{{TagId}}/items/delete",
        "device_auth": f"{base}/kobo/{token}/v1/auth/device",
        "device_refresh": f"{base}/kobo/{token}/v1/auth/refresh",
        "dictionary_host": "https://ereaderfiles.kobo.com",
        "discovery_host": "https://discovery.kobobooks.com",
        "get_tests_request": f"{base}/kobo/{token}/v1/analytics/gettests",
        "image_host": base,
        "image_url_quality_template": f"{base}/kobo/{token}/{{ImageId}}/{{width}}/{{height}}/{{Quality}}/isGreyscale/image.jpg",
        "image_url_template": f"{base}/kobo/{token}/{{ImageId}}/{{width}}/{{height}}/false/image.jpg",
        "library_book": f"{base}/kobo/{token}/v1/user/library/books/{{LibraryItemId}}",
        "library_items": f"{base}/kobo/{token}/v1/user/library",
        "library_metadata": f"{base}/kobo/{token}/v1/library/{{Ids}}/metadata",
        "library_prices": f"{base}/kobo/{token}/v1/user/library/previews/summary",
        "library_search": f"{base}/kobo/{token}/v1/library/search",
        "library_stack": f"{base}/kobo/{token}/v1/user/library/stacks/{{LibraryItemId}}",
        "library_sync": f"{base}/kobo/{token}/v1/library/sync",
        "oauth_host": f"{base}/kobo/{token}/oauth",
        "reading_services_host": base,
        "reading_state": f"{base}/kobo/{token}/v1/library/{{Ids}}/state",
        "tags": f"{base}/kobo/{token}/v1/library/tags",
        "user_loyalty_benefits": f"{base}/kobo/{token}/v1/user/loyalty/benefits",
        "user_profile": f"{base}/kobo/{token}/v1/user/profile",
        "user_recommendations": f"{base}/kobo/{token}/v1/user/recommendations",
        "user_wishlist": f"{base}/kobo/{token}/v1/user/wishlist",
    }
    resp = JSONResponse({"Resources": resources})
    resp.headers["x-kobo-apitoken"] = "e30="
    return resp


@router.get("/kobo/{token}/v1/library/sync")
def kobo_library_sync(token: str, request: Request):
    user = _require_token(token)
    base = _base_url(request)
    st = _decode_sync_token(request.headers.get("x-kobo-synctoken"))

    results: list[dict] = []
    new_created = st["books_last_created"]
    new_modified = st["books_last_modified"]
    new_rs_mod = st["reading_state_last_modified"]
    new_arch_mod = st["archive_last_modified"]

    with db_conn() as conn:
        synced_rows = conn.execute(
            "SELECT book_id FROM kobo_synced WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        synced_ids = {r["book_id"] for r in synced_rows}
        if not synced_ids:
            st = {k: 0.0 for k in st}

        books = conn.execute("SELECT * FROM books ORDER BY created_at ASC").fetchall()
        for b_row in books:
            b = dict(b_row)
            rs_row = conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (b["id"],)).fetchone()
            rs = dict(rs_row) if rs_row else {}

            b_created = _parse_iso(b["created_at"])
            b_updated = _parse_iso(b["updated_at"])
            rs_updated = _parse_iso(rs.get("updated_at"))

            if b["archived"]:
                if b["id"] in synced_ids and b_updated > st["archive_last_modified"]:
                    results.append(
                        {
                            "ChangedEntitlement": {
                                "BookEntitlement": _kobo_entitlement(b, archived=True),
                                "BookMetadata": _kobo_metadata(b, base, token),
                            }
                        }
                    )
                    conn.execute(
                        "DELETE FROM kobo_synced WHERE user_id = ? AND book_id = ?",
                        (user["id"], b["id"]),
                    )
                    new_arch_mod = max(new_arch_mod, b_updated)
                continue

            entitlement = {
                "BookEntitlement": _kobo_entitlement(b, archived=False),
                "BookMetadata": _kobo_metadata(b, base, token),
            }

            if b["id"] not in synced_ids or b_created > st["books_last_created"]:
                entitlement["ReadingState"] = _kobo_reading_state(b, rs)
                results.append({"NewEntitlement": entitlement})
                conn.execute(
                    "INSERT OR REPLACE INTO kobo_synced (user_id, book_id, synced_at) VALUES (?, ?, ?)",
                    (user["id"], b["id"], utcnow_iso()),
                )
                new_created = max(new_created, b_created)
                new_modified = max(new_modified, b_updated)
                new_rs_mod = max(new_rs_mod, rs_updated)
            else:
                if b_updated > st["books_last_modified"]:
                    results.append({"ChangedEntitlement": entitlement})
                    new_modified = max(new_modified, b_updated)
                if rs_updated > st["reading_state_last_modified"]:
                    results.append({"ChangedReadingState": {"ReadingState": _kobo_reading_state(b, rs)}})
                    new_rs_mod = max(new_rs_mod, rs_updated)

    resp = JSONResponse(results)
    resp.headers["x-kobo-synctoken"] = _encode_sync_token(
        {
            "books_last_created": new_created,
            "books_last_modified": new_modified,
            "reading_state_last_modified": new_rs_mod,
            "archive_last_modified": new_arch_mod,
        }
    )
    return resp


@router.get("/kobo/{token}/v1/library/{book_uuid}/metadata")
def kobo_book_metadata(token: str, book_uuid: str, request: Request):
    _require_token(token)
    base = _base_url(request)
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE uuid = ?", (book_uuid,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Book not found")
        return JSONResponse([_kobo_metadata(dict(b), base, token)])


@router.api_route("/kobo/{token}/v1/library/{book_uuid}/state", methods=["GET", "PUT"])
async def kobo_book_state(token: str, book_uuid: str, request: Request):
    _require_token(token)
    with db_conn() as conn:
        b_row = conn.execute("SELECT * FROM books WHERE uuid = ?", (book_uuid,)).fetchone()
        if not b_row:
            raise HTTPException(status_code=404, detail="Book not found")
        book = dict(b_row)

        if request.method == "GET":
            rs_row = conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book["id"],)).fetchone()
            out_state = _kobo_reading_state(book, dict(rs_row) if rs_row else {})
            logger.info(
                "[KOBO GET state] book=%s pct=%s chap=%s loc=%s",
                book["id"],
                out_state["CurrentBookmark"].get("ProgressPercent"),
                out_state["CurrentBookmark"].get("ContentSourceProgressPercent"),
                out_state["CurrentBookmark"].get("Location"),
            )
            return JSONResponse([out_state])

        body = await request.json()
        states = body.get("ReadingStates") or []
        if not states:
            raise HTTPException(status_code=400, detail="Missing ReadingStates")
        req_state = states[0]
        res: dict = {"EntitlementId": book_uuid}

        bm = req_state.get("CurrentBookmark") or {}
        st_info = req_state.get("StatusInfo") or {}
        stats = req_state.get("Statistics") or {}
        loc = bm.get("Location") or {}

        saved = update_progress_from_kobo(
            conn,
            book_id=book["id"],
            progress_percent=bm.get("ProgressPercent"),
            content_source_progress_percent=bm.get("ContentSourceProgressPercent"),
            loc_source=loc.get("Source"),
            loc_value=loc.get("Value"),
            loc_type=loc.get("Type"),
            kobo_status=st_info.get("Status"),
            spent_minutes=int(stats["SpentReadingMinutes"]) if stats.get("SpentReadingMinutes") is not None else None,
            remaining_minutes=int(stats["RemainingTimeMinutes"]) if stats.get("RemainingTimeMinutes") is not None else None,
        )
        logger.info(
            "[KOBO PUT state] book=%s in_pct=%s in_chap=%s in_loc=%s -> saved_pct=%.4f xpath=%s",
            book["id"],
            bm.get("ProgressPercent"),
            bm.get("ContentSourceProgressPercent"),
            loc,
            float(saved.get("percentage") or 0.0),
            saved.get("kosync_progress"),
        )
        if bm:
            res["CurrentBookmarkResult"] = {"Result": "Success"}
        if stats:
            res["StatisticsResult"] = {"Result": "Success"}
        if st_info:
            res["StatusInfoResult"] = {"Result": "Success"}

        return JSONResponse({"RequestResult": "Success", "UpdateResults": [res]})


@router.delete("/kobo/{token}/v1/library/{book_uuid}")
def kobo_delete_book(token: str, book_uuid: str):
    _require_token(token)
    with db_conn() as conn:
        conn.execute("UPDATE books SET archived = 1, updated_at = ? WHERE uuid = ?", (utcnow_iso(), book_uuid))
    return Response(status_code=204)


@router.get("/kobo/{token}/download/{book_id}/{fmt}")
def kobo_download(token: str, book_id: int, fmt: str):
    _require_token(token)
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Book not found")
        path = Path(b["kepub_path"]) if fmt.lower() == "kepub" and b["kepub_path"] else Path(b["epub_path"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="File not found")
        ext = ".kepub.epub" if fmt.lower() == "kepub" else ".epub"
        return FileResponse(
            path,
            media_type="application/epub+zip",
            filename=f"{b['uuid']}{ext}",
        )


@router.get("/kobo/{token}/{book_uuid}/{width}/{height}/{is_greyscale}/image.jpg")
@router.get("/kobo/{token}/{book_uuid}/{width}/{height}/{quality}/{is_greyscale}/image.jpg")
def kobo_cover(
    token: str,
    book_uuid: str,
    width: int,
    height: int,
    is_greyscale: str,
    quality: str = "85",
):
    _require_token(token)
    with db_conn() as conn:
        b = conn.execute("SELECT cover_path FROM books WHERE uuid = ?", (book_uuid,)).fetchone()
        if not b or not b["cover_path"] or not Path(b["cover_path"]).exists():
            raise HTTPException(status_code=404, detail="Cover not found")
        img = Image.open(b["cover_path"]).convert("L" if is_greyscale.lower() == "true" else "RGB")
        w = max(60, min(width, 1200))
        h = max(80, min(height, 1600))
        img.thumbnail((w, h))
        q = int(quality) if quality.isdigit() else 85
        q = max(40, min(q, 95))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q)
        return Response(content=buf.getvalue(), media_type="image/jpeg")


# Lightweight stubs for Kobo 4.38+ OAuth / OpenID discovery & auxiliary Nickel endpoints
@router.get("/kobo/{token}/oauth/.well-known/openid-configuration")
def kobo_oauth_discovery(token: str, request: Request):
    _require_token(token)
    issuer = f"{_base_url(request)}/kobo/{token}/oauth"
    return JSONResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/auth",
            "token_endpoint": f"{issuer}/token",
            "userinfo_endpoint": f"{issuer}/userinfo",
            "jwks_uri": f"{issuer}/jwks",
            "response_types_supported": ["code", "token"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "scopes_supported": ["openid", "offline_access"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post",
                "client_secret_basic",
                "none",
            ],
        }
    )


@router.api_route("/kobo/{token}/oauth/token", methods=["GET", "POST"])
@router.api_route("/kobo/{token}/oauth/refresh", methods=["GET", "POST"])
@router.api_route("/kobo/{token}/oauth/{rest:path}", methods=["GET", "POST"])
async def kobo_oauth_token(token: str, request: Request, rest: str = ""):
    _require_token(token)
    try:
        content = await request.json()
    except Exception:
        content = {}
    access_token = base64.b64encode(os.urandom(24)).decode("utf-8")
    refresh_token = base64.b64encode(os.urandom(24)).decode("utf-8")
    return JSONResponse(
        {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": content.get("scope", "") if isinstance(content, dict) else "",
            "user_id": content.get("user_id", "") if isinstance(content, dict) else "",
            "AccessToken": access_token,
            "RefreshToken": refresh_token,
            "TokenType": "Bearer",
        }
    )


@router.post("/kobo/{token}/v1/auth/device")
@router.post("/kobo/{token}/v1/auth/refresh")
@router.post("/kobo/{token}/v1/user/add-device")
async def kobo_auth_stub(token: str, request: Request):
    _require_token(token)
    try:
        content = await request.json()
    except Exception:
        content = {}
    access_token = base64.b64encode(os.urandom(24)).decode("utf-8")
    refresh_token = base64.b64encode(os.urandom(24)).decode("utf-8")
    return JSONResponse(
        {
            "AccessToken": access_token,
            "RefreshToken": refresh_token,
            "TokenType": "Bearer",
            "TrackingId": str(uuid.uuid4()),
            "UserKey": content.get("UserKey", "") if isinstance(content, dict) else "",
        }
    )


@router.api_route("/kobo/{token}/v1/analytics/gettests", methods=["GET", "POST"])
def kobo_tests_stub(token: str):
    _require_token(token)
    return JSONResponse({"Result": "Success", "TestKey": "", "Tests": {}})


@router.api_route("/kobo/{token}/v1/user/loyalty/benefits", methods=["GET"])
def kobo_benefits_stub(token: str):
    _require_token(token)
    return JSONResponse({"Benefits": {}})


@router.api_route("/kobo/{token}/v1/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
def kobo_catchall(token: str, rest: str):
    _require_token(token)
    return JSONResponse({})


# Site-root Kobo reading-services stubs (Kobo 4.38+ strips path from reading_services_host)
@router.api_route("/api/v3/content/checkforchanges", methods=["GET", "POST"])
def kobo_root_checkforchanges():
    return JSONResponse([])


@router.api_route("/api/v3/content/{content_id}/annotations", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def kobo_root_annotations(content_id: str):
    return JSONResponse({"data": [], "totalResults": 0})


@router.api_route("/api/UserStorage/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
def kobo_root_userstorage(rest: str):
    return JSONResponse({})


@router.api_route("/api/internal/notebooks", methods=["GET", "POST"])
@router.api_route("/api/internal/notebooks/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
def kobo_root_notebooks(rest: str = ""):
    return JSONResponse({"data": [], "totalResults": 0})
