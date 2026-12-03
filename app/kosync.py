from __future__ import annotations

import base64
import hmac
import logging

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .db import (
    db_conn,
    get_user_by_username,
    utcnow_epoch,
    utcnow_iso,
    verify_password_scrypt,
)
from .library import find_book_for_kosync, update_progress_from_kosync

logger = logging.getLogger("uvicorn.error")
router = APIRouter()


def _authenticate_kosync(request: Request) -> dict:
    # Support both native KOSync headers (x-auth-user / x-auth-key) and HTTP Basic Auth
    x_user = request.headers.get("x-auth-user", "").strip()
    x_key = request.headers.get("x-auth-key", "").strip().lower()
    auth_hdr = request.headers.get("authorization", "")

    with db_conn() as conn:
        if x_user and x_key:
            user = get_user_by_username(conn, x_user)
            if user and hmac.compare_digest(user["kosync_key"].lower(), x_key):
                return dict(user)

        if auth_hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_hdr.split(" ", 1)[1]).decode("utf-8")
                u, p = decoded.split(":", 1)
                user = get_user_by_username(conn, u.strip())
                if user and verify_password_scrypt(p, user["password_hash"]):
                    return dict(user)
            except Exception:
                pass

    raise HTTPException(status_code=401, detail="Unauthorized")


@router.get("/kosync/users/auth")
@router.get("/users/auth")
def kosync_auth(request: Request):
    _authenticate_kosync(request)
    return JSONResponse({"authorized": "OK"})


@router.post("/kosync/users/create")
@router.post("/users/create")
def kosync_create():
    # Accounts are managed via the Web UI; return 402 (USER_EXISTS) to guide CrossPoint to auth
    return JSONResponse({"message": "Use web UI account"}, status_code=402)


@router.get("/kosync/syncs/progress/{document}")
@router.get("/syncs/progress/{document}")
def kosync_get_progress(document: str, request: Request):
    _authenticate_kosync(request)
    with db_conn() as conn:
        book = find_book_for_kosync(conn, document)
        if book:
            rs = conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book["id"],)).fetchone()
            if not rs or (float(rs["percentage"] or 0.0) == 0.0 and not rs["kosync_progress"]):
                return Response(status_code=204)
            out = {
                "document": document,
                "progress": rs["kosync_progress"] or f"/body/DocFragment[{rs['spine_index']}]/body",
                "percentage": round(float(rs["percentage"] or 0.0), 6),
                "device": rs["kosync_device"] or "gokdeniz-books",
                "device_id": rs["kosync_device_id"] or "gokdeniz-books",
                "timestamp": int(rs["updated_epoch"] or utcnow_epoch()),
            }
            logger.info(
                "[KOSYNC GET] doc=%s book=%s pct=%.4f xpath=%s",
                document[:12],
                book["id"],
                out["percentage"],
                out["progress"],
            )
            return JSONResponse(out)

        # Fallback: check unmatched device progress so X4 never loses its own bookmark before linking
        u = conn.execute("SELECT * FROM unmatched_kosync WHERE document = ?", (document.lower(),)).fetchone()
        if u:
            return JSONResponse(
                {
                    "document": document,
                    "progress": u["progress"],
                    "percentage": round(float(u["percentage"] or 0.0), 6),
                    "device": u["device"] or "CrossPoint",
                    "device_id": u["device_id"] or "crosspoint-reader",
                    "timestamp": int(u["updated_epoch"] or utcnow_epoch()),
                }
            )

    return Response(status_code=204)


@router.put("/kosync/syncs/progress")
@router.put("/syncs/progress")
async def kosync_put_progress(request: Request):
    _authenticate_kosync(request)
    body = await request.json()
    document = str(body.get("document") or "").strip()
    if not document:
        raise HTTPException(status_code=400, detail="Missing document")

    progress = str(body.get("progress") or "")
    percentage = float(body.get("percentage") or 0.0)
    if percentage > 1.0:
        percentage = percentage / 100.0
    device = str(body.get("device") or "CrossPoint")
    device_id = str(body.get("device_id") or "crosspoint-reader")
    meta = body.get("metadata") or {}
    title = str(meta.get("title") or "")
    authors = str(meta.get("authors") or "")
    filename = str(meta.get("filename") or "")

    with db_conn() as conn:
        book = find_book_for_kosync(conn, document, title=title, filename=filename)
        if book:
            rs = update_progress_from_kosync(
                conn,
                book_id=book["id"],
                progress=progress,
                percentage=percentage,
                device=device,
                device_id=device_id,
            )
            logger.info(
                "[KOSYNC PUT] doc=%s book=%s in_pct=%.4f in_xpath=%s -> kobo=%s#%s (chap=%.3f)",
                document[:12],
                book["id"],
                percentage,
                progress,
                rs.get("kobo_location_source"),
                rs.get("kobo_location_value"),
                float(rs.get("chapter_progress") or 0.0),
            )
            conn.execute("DELETE FROM unmatched_kosync WHERE document = ?", (document.lower(),))
            return JSONResponse({"document": document, "timestamp": int(rs["updated_epoch"])})

        now = utcnow_iso()
        now_ep = utcnow_epoch()
        conn.execute(
            """
            INSERT INTO unmatched_kosync (
                document, progress, percentage, device, device_id,
                title, authors, filename, updated_at, updated_epoch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document) DO UPDATE SET
                progress = excluded.progress,
                percentage = excluded.percentage,
                device = excluded.device,
                device_id = excluded.device_id,
                title = COALESCE(NULLIF(excluded.title, ''), unmatched_kosync.title),
                authors = COALESCE(NULLIF(excluded.authors, ''), unmatched_kosync.authors),
                filename = COALESCE(NULLIF(excluded.filename, ''), unmatched_kosync.filename),
                updated_at = excluded.updated_at,
                updated_epoch = excluded.updated_epoch
            """,
            (document.lower(), progress, percentage, device, device_id, title, authors, filename, now, now_ep),
        )
        return JSONResponse({"document": document, "timestamp": now_ep})
