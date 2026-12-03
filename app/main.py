from __future__ import annotations

import os
import secrets
import shutil
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel

from .db import (
    BOOKS_DIR,
    create_user,
    db_conn,
    get_primary_user,
    get_secret_key,
    get_user_by_username,
    hash_password_scrypt,
    init_db,
    md5_hex,
    utcnow_iso,
    verify_password_scrypt,
)
from .epub_tools import filename_md5, koreader_partial_md5
from .kobo import router as kobo_router
from .kosync import router as kosync_router
from .library import (
    add_book_hash,
    get_book_dict,
    ingest_book,
    list_books,
    safe_slug,
    update_progress_from_kosync,
    update_progress_from_web,
)
from .opds import router as opds_router

SESSION_COOKIE = "gb_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB per e-book file
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILURES = 10
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="gokdeniz-books", docs_url=None, redoc_url=None)
app.include_router(kobo_router)
app.include_router(kosync_router)
app.include_router(opds_router)

_login_failures: dict[str, list[float]] = defaultdict(list)


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _check_login_rate_limit(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECONDS
    recent = [t for t in _login_failures[ip] if t > cutoff]
    if recent:
        _login_failures[ip] = recent
    else:
        _login_failures.pop(ip, None)
    if len(recent) >= LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Çok fazla hatalı giriş denemesi. 5 dakika sonra tekrar dene.")


def _record_login_failure(ip: str) -> None:
    _login_failures[ip].append(time.monotonic())


def _clear_login_failures(ip: str) -> None:
    _login_failures.pop(ip, None)

_serializer: URLSafeTimedSerializer | None = None


def _get_serializer() -> URLSafeTimedSerializer:
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(get_secret_key(), salt="gb-session-v1")
    return _serializer


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}".rstrip("/")


def _current_user(request: Request) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    try:
        data = _get_serializer().loads(token, max_age=SESSION_MAX_AGE)
        uid = int(data.get("uid", 0))
    except (BadSignature, SignatureExpired, Exception):
        return None
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        return dict(row) if row else None


def _require_user(request: Request) -> dict:
    user = _current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Oturum gerekli")
    return user


def _set_session_cookie(resp: JSONResponse, user_id: int, request: Request) -> None:
    token = _get_serializer().dumps({"uid": user_id})
    is_https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=is_https,
    )


def _import_cwa_if_empty() -> None:
    """One-time automatic import of existing CWA books & progress if mounted at /cwa-import."""
    cwa_lib = Path(os.environ.get("CWA_LIBRARY_DIR", "/cwa-import/library"))
    cwa_cfg = Path(os.environ.get("CWA_CONFIG_DIR", "/cwa-import/config"))
    meta_db = cwa_lib / "metadata.db"
    if not meta_db.exists():
        return

    with db_conn() as conn:
        if conn.execute("SELECT count(*) FROM books").fetchone()[0] > 0:
            return

        cwa_meta = sqlite3.connect(meta_db)
        cwa_meta.row_factory = sqlite3.Row
        cwa_books = cwa_meta.execute("SELECT id, title, uuid, path FROM books ORDER BY id ASC").fetchall()
        cwa_meta.close()

        ko_map: dict[str, dict] = {}
        app_db = cwa_cfg / "app.db"
        if app_db.exists():
            try:
                cwa_app = sqlite3.connect(app_db)
                cwa_app.row_factory = sqlite3.Row
                for r in cwa_app.execute(
                    "SELECT document, progress, percentage, device, device_id FROM kosync_progress"
                ).fetchall():
                    ko_map[str(r["document"])] = dict(r)
                cwa_app.close()
            except Exception:
                pass

        for cb in cwa_books:
            folder = cwa_lib / cb["path"]
            if not folder.exists():
                continue
            epubs = sorted(folder.glob("*.epub"))
            kepubs = sorted(folder.glob("*.kepub")) + sorted(folder.glob("*.kepub.epub"))
            src = epubs[0] if epubs else (kepubs[0] if kepubs else None)
            if not src:
                continue
            book = ingest_book(conn, src.read_bytes(), src.name, forced_uuid=cb["uuid"])
            # Also register any sibling kepub/epub hashes
            for extra in epubs + kepubs:
                if extra != src:
                    add_book_hash(conn, book["id"], koreader_partial_md5(extra), "cwa_sibling_md5", extra.name)
                    add_book_hash(conn, book["id"], filename_md5(extra.name), "cwa_filename_md5", extra.name)
            # Import prior KOSync progress if present
            ko = ko_map.get(str(cb["id"])) or ko_map.get(str(cb["uuid"]))
            if ko:
                update_progress_from_kosync(
                    conn,
                    book["id"],
                    progress=ko.get("progress") or "",
                    percentage=float(ko.get("percentage") or 0.0),
                    device=ko.get("device") or "Kobo",
                    device_id=ko.get("device_id") or "",
                )


@app.on_event("startup")
def startup() -> None:
    init_db()
    _import_cwa_if_empty()


# --- Auth endpoints ---
class AuthPayload(BaseModel):
    username: str
    password: str


class PasswordPayload(BaseModel):
    current_password: str
    new_password: str


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    with db_conn() as conn:
        has_user = get_primary_user(conn) is not None
    user = _current_user(request)
    return {
        "needs_setup": not has_user,
        "authenticated": user is not None,
        "username": user["username"] if user else None,
    }


@app.post("/api/auth/setup")
def api_auth_setup(payload: AuthPayload, request: Request):
    u = payload.username.strip()
    if len(u) < 2 or len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Kullanıcı adı en az 2, şifre en az 4 karakter olmalı.")
    with db_conn() as conn:
        if get_primary_user(conn) is not None:
            raise HTTPException(status_code=409, detail="Hesap zaten kurulu.")
        user = create_user(conn, u, payload.password)
    resp = JSONResponse({"ok": True, "username": user["username"]})
    _set_session_cookie(resp, user["id"], request)
    return resp


@app.post("/api/auth/login")
def api_auth_login(payload: AuthPayload, request: Request):
    ip = _client_ip(request)
    _check_login_rate_limit(ip)
    with db_conn() as conn:
        user = get_user_by_username(conn, payload.username.strip())
        if not user or not verify_password_scrypt(payload.password, user["password_hash"]):
            _record_login_failure(ip)
            raise HTTPException(status_code=401, detail="Kullanıcı adı veya şifre hatalı.")
    _clear_login_failures(ip)
    resp = JSONResponse({"ok": True, "username": user["username"]})
    _set_session_cookie(resp, user["id"], request)
    return resp


@app.post("/api/auth/logout")
def api_auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.post("/api/auth/password")
def api_auth_password(payload: PasswordPayload, request: Request):
    user = _require_user(request)
    if len(payload.new_password) < 4:
        raise HTTPException(status_code=400, detail="Yeni şifre en az 4 karakter olmalı.")
    if not verify_password_scrypt(payload.current_password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Mevcut şifre yanlış.")
    with db_conn() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, kosync_key = ? WHERE id = ?",
            (hash_password_scrypt(payload.new_password), md5_hex(payload.new_password), user["id"]),
        )
    return {"ok": True}


# --- Setup / Device info ---
@app.get("/api/setup-info")
def api_setup_info(request: Request):
    user = _require_user(request)
    base = _base_url(request)
    return {
        "base_url": base,
        "username": user["username"],
        "kobo_api_endpoint": f"{base}/kobo/{user['kobo_token']}",
        "kobo_conf_line": f"api_endpoint={base}/kobo/{user['kobo_token']}",
        "x4_opds_url": f"{base}/opds",
        "x4_opds_token_url": f"{base}/o/{user['opds_token'][:12]}",
        "x4_kosync_url": f"{base}/kosync",
    }


@app.post("/api/setup-info/rotate-tokens")
def api_rotate_tokens(request: Request):
    user = _require_user(request)
    with db_conn() as conn:
        conn.execute(
            "UPDATE users SET kobo_token = ?, opds_token = ? WHERE id = ?",
            (secrets.token_hex(16), secrets.token_hex(12), user["id"]),
        )
    return api_setup_info(request)


# --- Books API ---
@app.get("/api/books")
def api_books_list(request: Request):
    _require_user(request)
    with db_conn() as conn:
        books = list_books(conn, include_archived=False)
        unmatched = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM unmatched_kosync ORDER BY updated_epoch DESC"
            ).fetchall()
        ]
    return {"books": books, "unmatched": unmatched}


@app.post("/api/books/upload")
async def api_books_upload(request: Request, files: list[UploadFile] = File(...)):
    _require_user(request)
    added = []
    errors = []
    for f in files:
        fname = f.filename or "kitap.epub"
        low = fname.lower()
        if not (low.endswith(".epub") or low.endswith(".kepub") or low.endswith(".kepub.epub")):
            errors.append(f"{fname}: Yalnızca .epub ve .kepub dosyaları desteklenir.")
            continue
        data = await f.read()
        if not data:
            errors.append(f"{fname}: Dosya boş.")
            continue
        if len(data) > MAX_UPLOAD_BYTES:
            errors.append(f"{fname}: Dosya boyutu 100 MB sınırını aşıyor.")
            continue
        try:
            with db_conn() as conn:
                book = ingest_book(conn, data, fname)
                added.append(book)
        except Exception as exc:
            errors.append(f"{fname}: {exc}")
    if not added and errors:
        raise HTTPException(status_code=400, detail="\n".join(errors))
    return {"added": added, "errors": errors}


class BookPatch(BaseModel):
    title: str | None = None
    authors: str | None = None


@app.patch("/api/books/{book_id}")
def api_book_patch(book_id: int, payload: BookPatch, request: Request):
    _require_user(request)
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Kitap bulunamadı")
        title = payload.title.strip() if payload.title and payload.title.strip() else b["title"]
        authors = payload.authors.strip() if payload.authors is not None else b["authors"]
        conn.execute(
            "UPDATE books SET title = ?, authors = ?, updated_at = ? WHERE id = ?",
            (title, authors, utcnow_iso(), book_id),
        )
        return get_book_dict(conn, book_id)


class ProgressPayload(BaseModel):
    percent: float


@app.put("/api/books/{book_id}/progress")
def api_book_progress(book_id: int, payload: ProgressPayload, request: Request):
    _require_user(request)
    with db_conn() as conn:
        b = conn.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Kitap bulunamadı")
        update_progress_from_web(conn, book_id, payload.percent)
        return get_book_dict(conn, book_id)


@app.post("/api/books/{book_id}/add-file-hash")
async def api_book_add_file_hash(book_id: int, request: Request, file: UploadFile = File(...)):
    """Drop an existing EPUB from X4 or Kobo to register its exact hash with this book."""
    _require_user(request)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Dosya boş.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Dosya boyutu 100 MB sınırını aşıyor.")
    fname = file.filename or "cihaz.epub"
    tmp = BOOKS_DIR / f"_tmp_{secrets.token_hex(6)}.epub"
    try:
        tmp.write_bytes(data)
        h_part = koreader_partial_md5(tmp)
        h_name = filename_md5(fname)
    finally:
        tmp.unlink(missing_ok=True)
    with db_conn() as conn:
        b = conn.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Kitap bulunamadı")
        add_book_hash(conn, book_id, h_part, "alt_file_md5", fname)
        add_book_hash(conn, book_id, h_name, "alt_filename_md5", fname)
        return get_book_dict(conn, book_id)


@app.delete("/api/books/{book_id}")
def api_book_delete(book_id: int, request: Request, hard: bool = False):
    _require_user(request)
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Kitap bulunamadı")
        if hard:
            book_dir = BOOKS_DIR / b["uuid"]
            conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
            shutil.rmtree(book_dir, ignore_errors=True)
        else:
            conn.execute(
                "UPDATE books SET archived = 1, updated_at = ? WHERE id = ?",
                (utcnow_iso(), book_id),
            )
    return {"ok": True}


@app.get("/api/books/{book_id}/cover.jpg")
def api_book_cover(book_id: int, request: Request):
    _require_user(request)
    with db_conn() as conn:
        b = conn.execute("SELECT cover_path FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b or not b["cover_path"] or not Path(b["cover_path"]).exists():
            raise HTTPException(status_code=404, detail="Kapak yok")
        return FileResponse(b["cover_path"], media_type="image/jpeg")


@app.get("/api/books/{book_id}/download/{fmt}")
def api_book_download(book_id: int, fmt: str, request: Request):
    _require_user(request)
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Kitap bulunamadı")
        slug = safe_slug(b["title"])
        if fmt == "kepub" and b["kepub_path"] and Path(b["kepub_path"]).exists():
            return FileResponse(b["kepub_path"], media_type="application/epub+zip", filename=f"{slug}.kepub.epub")
        if b["epub_path"] and Path(b["epub_path"]).exists():
            return FileResponse(b["epub_path"], media_type="application/epub+zip", filename=f"{slug}.epub")
        raise HTTPException(status_code=404, detail="Dosya bulunamadı")


# --- Unmatched device books linking ---
class LinkPayload(BaseModel):
    book_id: int


@app.post("/api/unmatched/{document}/link")
def api_unmatched_link(document: str, payload: LinkPayload, request: Request):
    _require_user(request)
    with db_conn() as conn:
        u = conn.execute("SELECT * FROM unmatched_kosync WHERE document = ?", (document.lower(),)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail="Kayıt bulunamadı")
        b = conn.execute("SELECT id FROM books WHERE id = ? AND archived = 0", (payload.book_id,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Hedef kitap bulunamadı")
        add_book_hash(conn, payload.book_id, u["document"], "manual_link", u["filename"] or u["title"])
        if float(u["percentage"] or 0.0) > 0:
            existing = conn.execute("SELECT updated_epoch FROM reading_states WHERE book_id = ?", (payload.book_id,)).fetchone()
            if not existing or int(u["updated_epoch"] or 0) >= int(existing["updated_epoch"] or 0):
                update_progress_from_kosync(
                    conn,
                    payload.book_id,
                    progress=u["progress"],
                    percentage=float(u["percentage"]),
                    device=u["device"] or "X4",
                    device_id=u["device_id"] or "",
                )
        conn.execute("DELETE FROM unmatched_kosync WHERE document = ?", (document.lower(),))
        return get_book_dict(conn, payload.book_id)


@app.delete("/api/unmatched/{document}")
def api_unmatched_delete(document: str, request: Request):
    _require_user(request)
    with db_conn() as conn:
        conn.execute("DELETE FROM unmatched_kosync WHERE document = ?", (document.lower(),))
    return {"ok": True}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(STATIC_DIR / "index.html")
