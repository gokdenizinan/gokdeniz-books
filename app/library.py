from __future__ import annotations

import json
import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from .db import BOOKS_DIR, utcnow_epoch, utcnow_iso
from .epub_tools import (
    filename_md5,
    koreader_partial_md5,
    normalize_match_text,
    parse_epub,
    run_kepubify,
    translate_kobo_to_kosync,
    translate_kosync_to_kobo,
)


def safe_slug(text: str, max_len: int = 72) -> str:
    s = normalize_match_text(text).replace(" ", "-")
    s = re.sub(r"-+", "-", s).strip("-")
    return (s or "kitap")[:max_len]


def get_spine_rows(conn: sqlite3.Connection, book_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM spine_items WHERE book_id = ? ORDER BY spine_index ASC",
        (book_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def add_book_hash(
    conn: sqlite3.Connection, book_id: int, h: str, kind: str = "partial_md5", label: str = ""
) -> None:
    if not h:
        return
    conn.execute(
        """
        INSERT INTO book_hashes (hash, book_id, kind, label, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(hash) DO UPDATE SET book_id = excluded.book_id, kind = excluded.kind, label = excluded.label
        """,
        (h.strip().lower(), book_id, kind, label, utcnow_iso()),
    )


def ingest_book(
    conn: sqlite3.Connection,
    file_bytes: bytes,
    original_filename: str,
    forced_uuid: str | None = None,
) -> dict:
    book_uuid = forced_uuid or str(uuid.uuid4())
    book_dir = BOOKS_DIR / book_uuid
    book_dir.mkdir(parents=True, exist_ok=True)

    lower_name = original_filename.lower()
    is_kepub_input = lower_name.endswith(".kepub.epub") or lower_name.endswith(".kepub")

    raw_stem = re.sub(r"\.(kepub\.epub|kepub|epub)$", "", Path(original_filename).name, flags=re.I)
    epub_path = book_dir / "book.epub"
    kepub_path = book_dir / "book.kepub.epub"
    cover_path = book_dir / "cover.jpg"

    if is_kepub_input:
        kepub_path.write_bytes(file_bytes)
        # Keep an .epub copy for X4 OPDS download (CrossPoint reads KEPUB XHTML natively)
        epub_path.write_bytes(file_bytes)
    else:
        epub_path.write_bytes(file_bytes)
        if not run_kepubify(epub_path, kepub_path):
            # Fallback to epub copy if kepubify fails on a malformed archive
            shutil.copy2(epub_path, kepub_path)

    meta = parse_epub(epub_path, kepub_path=kepub_path, fallback_title=raw_stem)
    saved_cover: str | None = None
    if meta.cover_bytes:
        cover_path.write_bytes(meta.cover_bytes)
        saved_cover = str(cover_path)

    now = utcnow_iso()
    now_ep = utcnow_epoch()
    epub_size = epub_path.stat().st_size if epub_path.exists() else 0
    kepub_size = kepub_path.stat().st_size if kepub_path.exists() else 0

    cur = conn.execute(
        """
        INSERT INTO books (
            uuid, title, authors, language, publisher, description,
            epub_path, kepub_path, cover_path, epub_size, kepub_size,
            spine_count, total_chars, original_filename, archived, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            book_uuid,
            meta.title,
            meta.authors,
            meta.language,
            meta.publisher,
            meta.description,
            str(epub_path),
            str(kepub_path),
            saved_cover,
            epub_size,
            kepub_size,
            len(meta.spine),
            meta.total_chars,
            Path(original_filename).name,
            now,
            now,
        ),
    )
    book_id = cur.lastrowid
    assert book_id is not None

    for s in meta.spine:
        conn.execute(
            """
            INSERT INTO spine_items (book_id, spine_index, href, char_count, cum_start_pct, cum_end_pct, kobo_spans_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (book_id, s.spine_index, s.href, s.char_count, s.cum_start_pct, s.cum_end_pct, json.dumps(s.kobo_spans)),
        )

    conn.execute(
        """
        INSERT INTO reading_states (book_id, percentage, spine_index, chapter_progress, updated_at, updated_epoch)
        VALUES (?, 0.0, 1, 0.0, ?, ?)
        """,
        (book_id, now, now_ep),
    )

    # Index all hashes so X4 (KOSync) recognizes this book whether downloaded via OPDS or side-loaded
    dl_name = f"{safe_slug(meta.title)}.epub"
    add_book_hash(conn, book_id, koreader_partial_md5(epub_path), "epub_partial_md5", Path(original_filename).name)
    if kepub_path.exists():
        add_book_hash(conn, book_id, koreader_partial_md5(kepub_path), "kepub_partial_md5", Path(original_filename).name)
    add_book_hash(conn, book_id, filename_md5(original_filename), "filename_md5", Path(original_filename).name)
    add_book_hash(conn, book_id, filename_md5(dl_name), "opds_filename_md5", dl_name)

    # Auto-absorb any pending unmatched KOSync entries that match this newly uploaded book
    unmatched = conn.execute("SELECT * FROM unmatched_kosync").fetchall()
    norm_title = normalize_match_text(meta.title)
    for u in unmatched:
        u_title = normalize_match_text(u["title"] or u["filename"])
        if u_title and norm_title and (u_title == norm_title or u_title in norm_title or norm_title in u_title):
            add_book_hash(conn, book_id, u["document"], "auto_matched", u["filename"] or u["title"])
            update_progress_from_kosync(
                conn,
                book_id,
                progress=u["progress"],
                percentage=float(u["percentage"]),
                device=u["device"] or "X4",
                device_id=u["device_id"] or "",
            )
            conn.execute("DELETE FROM unmatched_kosync WHERE document = ?", (u["document"],))

    return get_book_dict(conn, book_id)


def find_book_for_kosync(
    conn: sqlite3.Connection,
    document: str,
    title: str = "",
    filename: str = "",
) -> sqlite3.Row | None:
    doc_clean = (document or "").strip()
    if not doc_clean:
        return None

    row = conn.execute(
        """
        SELECT b.* FROM books b
        JOIN book_hashes bh ON bh.book_id = b.id
        WHERE bh.hash = ? AND b.archived = 0
        LIMIT 1
        """,
        (doc_clean.lower(),),
    ).fetchone()
    if row:
        return row

    row = conn.execute(
        "SELECT * FROM books WHERE (uuid = ? OR CAST(id AS TEXT) = ?) AND archived = 0 LIMIT 1",
        (doc_clean, doc_clean),
    ).fetchone()
    if row:
        return row

    # Smart auto-match by title or filename for existing books already on X4
    candidates = [normalize_match_text(x) for x in (title, filename) if normalize_match_text(x)]
    if candidates:
        all_books = conn.execute("SELECT * FROM books WHERE archived = 0").fetchall()
        for b in all_books:
            b_norms = [normalize_match_text(b["title"]), normalize_match_text(b["original_filename"])]
            for c in candidates:
                for bn in b_norms:
                    if bn and len(c) >= 4 and (c == bn or c in bn or bn in c):
                        add_book_hash(conn, b["id"], doc_clean, "auto_matched", filename or title)
                        return b
    return None


def _book_paths(conn: sqlite3.Connection, book_id: int) -> tuple[Path | None, Path | None]:
    row = conn.execute("SELECT epub_path, kepub_path FROM books WHERE id = ?", (book_id,)).fetchone()
    if not row:
        return None, None
    ep = Path(row["epub_path"]) if row["epub_path"] else None
    kp = Path(row["kepub_path"]) if row["kepub_path"] else None
    return ep, kp


def update_progress_from_kosync(
    conn: sqlite3.Connection,
    book_id: int,
    progress: str,
    percentage: float,
    device: str = "CrossPoint",
    device_id: str = "",
) -> dict:
    # Normalize percentage (some clients send 0..100, standard KOSync sends 0..1)
    pct = float(percentage or 0.0)
    if pct > 1.0:
        pct = pct / 100.0
    pct = max(0.0, min(1.0, pct))

    spine_rows = get_spine_rows(conn, book_id)
    epub_path, kepub_path = _book_paths(conn, book_id)
    spine_idx, chap_prog, k_src, k_val, k_type = translate_kosync_to_kobo(
        spine_rows, progress, pct, epub_path=epub_path, kepub_path=kepub_path
    )

    status = "Finished" if pct >= 0.99 else ("Reading" if pct > 0.0 else "ReadyToRead")
    now = utcnow_iso()
    now_ep = utcnow_epoch()

    existing = conn.execute("SELECT times_started FROM reading_states WHERE book_id = ?", (book_id,)).fetchone()
    times = int(existing["times_started"]) if existing else 0
    if status == "Reading" and times == 0:
        times = 1

    conn.execute(
        """
        INSERT INTO reading_states (
            book_id, percentage, spine_index, chapter_progress,
            kosync_progress, kosync_device, kosync_device_id,
            kobo_location_source, kobo_location_value, kobo_location_type,
            kobo_status, times_started, last_source, updated_at, updated_epoch
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            percentage = excluded.percentage,
            spine_index = excluded.spine_index,
            chapter_progress = excluded.chapter_progress,
            kosync_progress = excluded.kosync_progress,
            kosync_device = excluded.kosync_device,
            kosync_device_id = excluded.kosync_device_id,
            kobo_location_source = excluded.kobo_location_source,
            kobo_location_value = excluded.kobo_location_value,
            kobo_location_type = excluded.kobo_location_type,
            kobo_status = excluded.kobo_status,
            times_started = excluded.times_started,
            last_source = excluded.last_source,
            updated_at = excluded.updated_at,
            updated_epoch = excluded.updated_epoch
        """,
        (
            book_id,
            pct,
            spine_idx,
            chap_prog,
            progress or f"/body/DocFragment[{spine_idx}]/body",
            device or "X4",
            device_id or "",
            k_src,
            k_val,
            k_type,
            status,
            times,
            "x4" if "crosspoint" in (device or "").lower() else (device or "x4"),
            now,
            now_ep,
        ),
    )
    return dict(conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book_id,)).fetchone())


def update_progress_from_kobo(
    conn: sqlite3.Connection,
    book_id: int,
    progress_percent: float | None,
    content_source_progress_percent: float | None,
    loc_source: str | None,
    loc_value: str | None,
    loc_type: str | None,
    kobo_status: str | None = None,
    spent_minutes: int | None = None,
    remaining_minutes: int | None = None,
) -> dict:
    spine_rows = get_spine_rows(conn, book_id)
    epub_path, kepub_path = _book_paths(conn, book_id)
    spine_idx, chap_prog, overall_pct, kosync_xpath = translate_kobo_to_kosync(
        spine_rows,
        loc_source,
        loc_value,
        progress_percent,
        content_source_progress_percent,
        epub_path=epub_path,
        kepub_path=kepub_path,
    )
    existing = conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book_id,)).fetchone()
    status = kobo_status or ("Finished" if overall_pct >= 0.99 else ("Reading" if overall_pct > 0.0 else "ReadyToRead"))
    times = int(existing["times_started"]) if existing else 0
    if status == "Reading" and times == 0:
        times = 1
    spent = spent_minutes if spent_minutes is not None else (int(existing["spent_minutes"]) if existing else 0)
    rem = remaining_minutes if remaining_minutes is not None else (int(existing["remaining_minutes"]) if existing else 0)

    now = utcnow_iso()
    now_ep = utcnow_epoch()
    conn.execute(
        """
        INSERT INTO reading_states (
            book_id, percentage, spine_index, chapter_progress,
            kosync_progress, kosync_device, kosync_device_id,
            kobo_location_source, kobo_location_value, kobo_location_type,
            kobo_status, times_started, spent_minutes, remaining_minutes,
            last_source, updated_at, updated_epoch
        ) VALUES (?, ?, ?, ?, ?, 'Kobo', 'kobo-nickel', ?, ?, ?, ?, ?, ?, ?, 'kobo', ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            percentage = excluded.percentage,
            spine_index = excluded.spine_index,
            chapter_progress = excluded.chapter_progress,
            kosync_progress = excluded.kosync_progress,
            kosync_device = 'Kobo',
            kosync_device_id = 'kobo-nickel',
            kobo_location_source = COALESCE(NULLIF(excluded.kobo_location_source, ''), reading_states.kobo_location_source),
            kobo_location_value = COALESCE(NULLIF(excluded.kobo_location_value, ''), reading_states.kobo_location_value),
            kobo_location_type = COALESCE(NULLIF(excluded.kobo_location_type, ''), reading_states.kobo_location_type),
            kobo_status = excluded.kobo_status,
            times_started = excluded.times_started,
            spent_minutes = excluded.spent_minutes,
            remaining_minutes = excluded.remaining_minutes,
            last_source = 'kobo',
            updated_at = excluded.updated_at,
            updated_epoch = excluded.updated_epoch
        """,
        (
            book_id,
            overall_pct,
            spine_idx,
            chap_prog,
            kosync_xpath,
            loc_source or "",
            loc_value or "",
            loc_type or "KoboSpan",
            status,
            times,
            spent,
            rem,
            now,
            now_ep,
        ),
    )
    return dict(conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book_id,)).fetchone())


def update_progress_from_web(conn: sqlite3.Connection, book_id: int, percent_0_100: float) -> dict:
    pct = max(0.0, min(1.0, float(percent_0_100) / 100.0))
    spine_rows = get_spine_rows(conn, book_id)
    epub_path, kepub_path = _book_paths(conn, book_id)
    spine_idx, chap_prog, k_src, k_val, k_type = translate_kosync_to_kobo(
        spine_rows, None, pct, epub_path=epub_path, kepub_path=kepub_path
    )
    _, _, _, xpath = translate_kobo_to_kosync(
        spine_rows, k_src, k_val, pct * 100.0, chap_prog * 100.0, epub_path=epub_path, kepub_path=kepub_path
    )
    status = "Finished" if pct >= 0.99 else ("Reading" if pct > 0.0 else "ReadyToRead")
    now = utcnow_iso()
    now_ep = utcnow_epoch()
    conn.execute(
        """
        UPDATE reading_states SET
            percentage = ?, spine_index = ?, chapter_progress = ?,
            kosync_progress = ?, kosync_device = 'Web', kosync_device_id = 'web-ui',
            kobo_location_source = ?, kobo_location_value = ?, kobo_location_type = ?,
            kobo_status = ?, last_source = 'web', updated_at = ?, updated_epoch = ?
        WHERE book_id = ?
        """,
        (pct, spine_idx, chap_prog, xpath, k_src, k_val, k_type, status, now, now_ep, book_id),
    )
    return dict(conn.execute("SELECT * FROM reading_states WHERE book_id = ?", (book_id,)).fetchone())


def get_book_dict(conn: sqlite3.Connection, book_id: int) -> dict:
    row = conn.execute(
        """
        SELECT b.*,
               rs.percentage, rs.spine_index, rs.chapter_progress,
               rs.kosync_progress, rs.kosync_device, rs.kobo_location_source,
               rs.kobo_location_value, rs.kobo_status, rs.last_source,
               rs.updated_at AS progress_updated_at, rs.updated_epoch AS progress_updated_epoch
        FROM books b
        LEFT JOIN reading_states rs ON rs.book_id = b.id
        WHERE b.id = ?
        """,
        (book_id,),
    ).fetchone()
    if not row:
        return {}
    d = dict(row)
    hashes = conn.execute(
        "SELECT hash, kind, label FROM book_hashes WHERE book_id = ? ORDER BY created_at ASC",
        (book_id,),
    ).fetchall()
    d["hashes"] = [dict(h) for h in hashes]
    d["has_cover"] = bool(d.get("cover_path") and Path(d["cover_path"]).exists())
    d["has_epub"] = bool(d.get("epub_path") and Path(d["epub_path"]).exists())
    d["has_kepub"] = bool(d.get("kepub_path") and Path(d["kepub_path"]).exists())
    d["percent_display"] = round(float(d.get("percentage") or 0.0) * 100.0, 1)
    # Do not expose internal filesystem paths to frontend
    d.pop("epub_path", None)
    d.pop("kepub_path", None)
    d.pop("cover_path", None)
    return d


def list_books(conn: sqlite3.Connection, include_archived: bool = False) -> list[dict]:
    where = "" if include_archived else "WHERE b.archived = 0"
    rows = conn.execute(
        f"""
        SELECT b.id FROM books b
        LEFT JOIN reading_states rs ON rs.book_id = b.id
        {where}
        ORDER BY COALESCE(rs.updated_epoch, 0) DESC, b.created_at DESC
        """
    ).fetchall()
    return [get_book_dict(conn, r["id"]) for r in rows]
