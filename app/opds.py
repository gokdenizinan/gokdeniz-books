from __future__ import annotations

import base64
import hmac
import re
from pathlib import Path
from xml.sax.saxutils import escape

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from .db import (
    db_conn,
    get_user_by_opds_token,
    get_user_by_username,
    utcnow_iso,
    verify_password_scrypt,
)
from .library import safe_slug

router = APIRouter()


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}".rstrip("/")


def _auth_basic(request: Request) -> dict:
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_hdr.split(" ", 1)[1]).decode("utf-8")
            u, p = decoded.split(":", 1)
            with db_conn() as conn:
                user = get_user_by_username(conn, u.strip())
                if user and verify_password_scrypt(p, user["password_hash"]):
                    return dict(user)
        except Exception:
            pass
    raise HTTPException(
        status_code=401,
        detail="Unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="gokdeniz-books OPDS"'},
    )


def _auth_token(token: str) -> dict:
    tok = (token or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{12,64}", tok):
        raise HTTPException(status_code=401, detail="Invalid OPDS token")
    with db_conn() as conn:
        rows = conn.execute("SELECT * FROM users").fetchall()
        for row in rows:
            stored = str(row["opds_token"] or "").lower()
            if not stored:
                continue
            if hmac.compare_digest(stored, tok) or (len(tok) == 12 and hmac.compare_digest(stored[:12], tok)):
                return dict(row)
    raise HTTPException(status_code=401, detail="Invalid OPDS token")


def _render_books_feed(base: str, prefix: str, title: str, books: list[dict], feed_id: str) -> Response:
    now = utcnow_iso()
    entries = []
    for b in books:
        slug = safe_slug(b["title"])
        pct = round(float(b.get("percentage") or 0.0) * 100.0)
        summary = f"%{pct} okundu" if pct > 0 else "Yeni"
        if b.get("description"):
            summary += " — " + b["description"][:200]
        cover_links = ""
        if b.get("cover_path") and Path(b["cover_path"]).exists():
            cover_url = f"{base}{prefix}/cover/{b['id']}.jpg"
            cover_links = (
                f'<link rel="http://opds-spec.org/image" href="{escape(cover_url)}" type="image/jpeg"/>'
                f'<link rel="http://opds-spec.org/image/thumbnail" href="{escape(cover_url)}" type="image/jpeg"/>'
            )
        dl_url = f"{base}{prefix}/download/{b['id']}/{slug}.epub"
        entries.append(
            f"""  <entry>
    <title>{escape(b['title'])}</title>
    <id>urn:uuid:{escape(b['uuid'])}</id>
    <updated>{escape(b['updated_at'])}</updated>
    <author><name>{escape(b['authors'] or 'Bilinmeyen Yazar')}</name></author>
    <summary type="text">{escape(summary)}</summary>
    {cover_links}
    <link rel="http://opds-spec.org/acquisition" href="{escape(dl_url)}" type="application/epub+zip" title="EPUB Indir"/>
  </entry>"""
        )

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>{escape(feed_id)}</id>
  <title>{escape(title)}</title>
  <updated>{escape(now)}</updated>
  <link rel="self" href="{escape(base + prefix)}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="start" href="{escape(base + prefix)}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="search" href="{escape(base + prefix + '/search.xml')}" type="application/opensearchdescription+xml"/>
{chr(10).join(entries)}
</feed>
"""
    return Response(content=xml, media_type="application/atom+xml; charset=utf-8")


def _query_books(q: str = "") -> list[dict]:
    with db_conn() as conn:
        if q.strip():
            like = f"%{q.strip()}%"
            rows = conn.execute(
                """
                SELECT b.*, rs.percentage FROM books b
                LEFT JOIN reading_states rs ON rs.book_id = b.id
                WHERE b.archived = 0 AND (b.title LIKE ? OR b.authors LIKE ?)
                ORDER BY b.created_at DESC
                """,
                (like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT b.*, rs.percentage FROM books b
                LEFT JOIN reading_states rs ON rs.book_id = b.id
                WHERE b.archived = 0
                ORDER BY b.created_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]


def _opensearch_xml(base: str, prefix: str) -> Response:
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>gokdeniz-books</ShortName>
  <Description>Kitap Ara</Description>
  <Url type="application/atom+xml;profile=opds-catalog;kind=acquisition" template="{escape(base + prefix)}/search?q={{searchTerms}}"/>
</OpenSearchDescription>"""
    return Response(content=xml, media_type="application/opensearchdescription+xml; charset=utf-8")


def _serve_book(book_id: int) -> FileResponse:
    with db_conn() as conn:
        b = conn.execute("SELECT * FROM books WHERE id = ? AND archived = 0", (book_id,)).fetchone()
        if not b or not b["epub_path"] or not Path(b["epub_path"]).exists():
            raise HTTPException(status_code=404, detail="Book not found")
        slug = safe_slug(b["title"])
        return FileResponse(b["epub_path"], media_type="application/epub+zip", filename=f"{slug}.epub")


def _serve_cover(book_id: int) -> FileResponse:
    with db_conn() as conn:
        b = conn.execute("SELECT cover_path FROM books WHERE id = ?", (book_id,)).fetchone()
        if not b or not b["cover_path"] or not Path(b["cover_path"]).exists():
            raise HTTPException(status_code=404, detail="Cover not found")
        return FileResponse(b["cover_path"], media_type="image/jpeg")


# --- Basic Auth OPDS routes (/opds) ---
@router.get("/opds")
@router.get("/opds/")
def opds_root(request: Request):
    _auth_basic(request)
    return _render_books_feed(_base_url(request), "/opds", "gokdeniz-books", _query_books(), "urn:gokdeniz-books:root")


@router.get("/opds/search")
def opds_search(request: Request, q: str = Query("")):
    _auth_basic(request)
    return _render_books_feed(_base_url(request), "/opds", f"Arama: {q}", _query_books(q), f"urn:gokdeniz-books:search:{q}")


@router.get("/opds/search.xml")
def opds_search_xml(request: Request):
    _auth_basic(request)
    return _opensearch_xml(_base_url(request), "/opds")


@router.get("/opds/download/{book_id}/{filename}")
def opds_download(book_id: int, filename: str, request: Request):
    _auth_basic(request)
    return _serve_book(book_id)


@router.get("/opds/cover/{book_id}.jpg")
def opds_cover(book_id: int, request: Request):
    _auth_basic(request)
    return _serve_cover(book_id)


# --- Short token-based OPDS routes (/o/{token}) and legacy (/opds/t/{token}) for X4 64-char limit ---
@router.get("/o/{token}")
@router.get("/o/{token}/")
def opds_short_root(token: str, request: Request):
    _auth_token(token)
    return _render_books_feed(
        _base_url(request), f"/o/{token}", "gokdeniz-books", _query_books(), "urn:gokdeniz-books:root"
    )


@router.get("/o/{token}/search")
def opds_short_search(token: str, request: Request, q: str = Query("")):
    _auth_token(token)
    return _render_books_feed(
        _base_url(request), f"/o/{token}", f"Arama: {q}", _query_books(q), f"urn:gokdeniz-books:search:{q}"
    )


@router.get("/o/{token}/search.xml")
def opds_short_search_xml(token: str, request: Request):
    _auth_token(token)
    return _opensearch_xml(_base_url(request), f"/o/{token}")


@router.get("/o/{token}/download/{book_id}/{filename}")
def opds_short_download(token: str, book_id: int, filename: str):
    _auth_token(token)
    return _serve_book(book_id)


@router.get("/o/{token}/cover/{book_id}.jpg")
def opds_short_cover(token: str, book_id: int):
    _auth_token(token)
    return _serve_cover(book_id)


@router.get("/opds/t/{token}")
@router.get("/opds/t/{token}/")
def opds_tok_root(token: str, request: Request):
    _auth_token(token)
    return _render_books_feed(
        _base_url(request), f"/opds/t/{token}", "gokdeniz-books", _query_books(), "urn:gokdeniz-books:root"
    )


@router.get("/opds/t/{token}/search")
def opds_tok_search(token: str, request: Request, q: str = Query("")):
    _auth_token(token)
    return _render_books_feed(
        _base_url(request), f"/opds/t/{token}", f"Arama: {q}", _query_books(q), f"urn:gokdeniz-books:search:{q}"
    )


@router.get("/opds/t/{token}/search.xml")
def opds_tok_search_xml(token: str, request: Request):
    _auth_token(token)
    return _opensearch_xml(_base_url(request), f"/opds/t/{token}")


@router.get("/opds/t/{token}/download/{book_id}/{filename}")
def opds_tok_download(token: str, book_id: int, filename: str):
    _auth_token(token)
    return _serve_book(book_id)


@router.get("/opds/t/{token}/cover/{book_id}.jpg")
def opds_tok_cover(token: str, book_id: int):
    _auth_token(token)
    return _serve_cover(book_id)
