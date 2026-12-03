from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
BOOKS_DIR = DATA_DIR / "books"
DB_PATH = DATA_DIR / "gokdeniz_books.db"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utcnow_epoch() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def hash_password_scrypt(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password_scrypt(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, dk_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=2**14,
            r=8,
            p=1,
            dklen=32,
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)


def get_secret_key() -> str:
    ensure_dirs()
    key_file = DATA_DIR / ".session_secret"
    if key_file.exists():
        val = key_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = secrets.token_urlsafe(48)
    key_file.write_text(val, encoding="utf-8")
    os.chmod(key_file, 0o600)
    return val


@contextmanager
def db_conn() -> Iterator[sqlite3.Connection]:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                kosync_key TEXT NOT NULL,
                kobo_token TEXT UNIQUE NOT NULL,
                opds_token TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                authors TEXT NOT NULL DEFAULT '',
                language TEXT NOT NULL DEFAULT 'tr',
                publisher TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                epub_path TEXT,
                kepub_path TEXT,
                cover_path TEXT,
                epub_size INTEGER NOT NULL DEFAULT 0,
                kepub_size INTEGER NOT NULL DEFAULT 0,
                spine_count INTEGER NOT NULL DEFAULT 0,
                total_chars INTEGER NOT NULL DEFAULT 0,
                original_filename TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS book_hashes (
                hash TEXT PRIMARY KEY,
                book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                kind TEXT NOT NULL DEFAULT 'partial_md5',
                label TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_book_hashes_book ON book_hashes(book_id);

            CREATE TABLE IF NOT EXISTS spine_items (
                book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                spine_index INTEGER NOT NULL,
                href TEXT NOT NULL,
                char_count INTEGER NOT NULL DEFAULT 0,
                cum_start_pct REAL NOT NULL DEFAULT 0.0,
                cum_end_pct REAL NOT NULL DEFAULT 0.0,
                kobo_spans_json TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (book_id, spine_index)
            );

            CREATE TABLE IF NOT EXISTS reading_states (
                book_id INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
                percentage REAL NOT NULL DEFAULT 0.0,
                spine_index INTEGER NOT NULL DEFAULT 1,
                chapter_progress REAL NOT NULL DEFAULT 0.0,
                kosync_progress TEXT NOT NULL DEFAULT '',
                kosync_device TEXT NOT NULL DEFAULT '',
                kosync_device_id TEXT NOT NULL DEFAULT '',
                kobo_location_source TEXT NOT NULL DEFAULT '',
                kobo_location_value TEXT NOT NULL DEFAULT '',
                kobo_location_type TEXT NOT NULL DEFAULT 'KoboSpan',
                kobo_status TEXT NOT NULL DEFAULT 'ReadyToRead',
                times_started INTEGER NOT NULL DEFAULT 0,
                spent_minutes INTEGER NOT NULL DEFAULT 0,
                remaining_minutes INTEGER NOT NULL DEFAULT 0,
                last_source TEXT NOT NULL DEFAULT 'web',
                updated_at TEXT NOT NULL,
                updated_epoch INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS kobo_synced (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                synced_at TEXT NOT NULL,
                PRIMARY KEY (user_id, book_id)
            );

            CREATE TABLE IF NOT EXISTS unmatched_kosync (
                document TEXT PRIMARY KEY,
                progress TEXT NOT NULL DEFAULT '',
                percentage REAL NOT NULL DEFAULT 0.0,
                device TEXT NOT NULL DEFAULT '',
                device_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                authors TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                updated_epoch INTEGER NOT NULL DEFAULT 0
            );
            """
        )


def get_primary_user(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users ORDER BY id ASC LIMIT 1").fetchone()


def get_user_by_username(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()


def get_user_by_kobo_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    tok = (token or "").strip().lower()
    if len(tok) < 16:
        return None
    for row in conn.execute("SELECT * FROM users").fetchall():
        stored = str(row["kobo_token"] or "").lower()
        if stored and hmac.compare_digest(stored, tok):
            return row
    return None


def get_user_by_opds_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    tok = (token or "").strip().lower()
    if len(tok) < 12:
        return None
    for row in conn.execute("SELECT * FROM users").fetchall():
        stored = str(row["opds_token"] or "").lower()
        if stored and hmac.compare_digest(stored, tok):
            return row
    return None


def create_user(conn: sqlite3.Connection, username: str, password: str) -> sqlite3.Row:
    now = utcnow_iso()
    kobo_token = secrets.token_hex(16)
    opds_token = secrets.token_hex(12)
    conn.execute(
        """
        INSERT INTO users (username, password_hash, kosync_key, kobo_token, opds_token, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (username.strip(), hash_password_scrypt(password), md5_hex(password), kobo_token, opds_token, now),
    )
    return conn.execute("SELECT * FROM users WHERE lower(username) = lower(?)", (username.strip(),)).fetchone()
