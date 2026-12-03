# gokdeniz-books

A lightweight, self-hosted e-book library and **cross-ecosystem reading-progress sync server** that unifies **Kobo Stock Nickel** (no KOReader required) and **CrossPoint / KOReader** devices (e.g., Xteink X4) behind a single drag-and-drop web app.

Upload an `.epub` or `.kepub.epub` once: the server automatically generates both EPUB and KEPUB (`kepubify`), indexes spine geometry and `koboSpan` anchors, delivers KEPUBs via Kobo's native 1-tap Sync and EPUBs via OPDS, and translates reading positions bidirectionally at paragraph granularity.

## Architecture

```mermaid
flowchart LR
    Web["Web UI (Drag & Drop)"] -->|Upload EPUB / KEPUB| App["gokdeniz-books (FastAPI + SQLite)"]
    App -->|kepubify| Store["EPUB + KEPUB + Spine Index"]
    Kobo["Kobo (Stock Nickel)"] <-->|Kobo Sync API v1 + OIDC + KoboSpan| App
    X4["Xteink X4 / CrossPoint / KOReader"] <-->|OPDS + KOSync XPath| App
```

## Key Features

- **Unified Drag-and-Drop Library:** Drop `.epub` or `.kepub.epub` files in the browser; metadata, covers, EPUB/KEPUB pairs, and KOReader partial-MD5 / filename hashes are indexed automatically.
- **Native Kobo Stock Nickel Sync (4.38+):** Implements Kobo initialization, OpenID Connect discovery/token stubs, library sync (`NewEntitlement`, `ChangedEntitlement`, `ChangedReadingState`), KEPUB downloads, cover resizing, and `/v1/library/{uuid}/state` reading-state sync — no third-party reader firmware needed on Kobo.
- **CrossPoint & KOReader Integration:**
  - Compact token-authenticated OPDS feed (`/o/{token}`, designed to fit embedded 64-character URL inputs) plus HTTP Basic `/opds`.
  - Full KOSync server (`/kosync/users/auth`, `/kosync/syncs/progress/{doc}`) with automatic title/filename/hash matching and 1-click manual linking for pre-existing side-loaded books.
- **Bidirectional DOM-Aware Position Translation (`app/epub_tools.py`):**
  - Translates CrossPoint/KOReader XPaths (`/body/DocFragment[N]/body/...`) ↔ Kobo `KoboSpan` anchors (`main-3.xhtml#kobo.275.1`) using real XHTML DOM traversal and visible-character offsets rather than coarse raw-byte percentages.
  - Cross-checks `DocFragment[N]` against cumulative book percentage to remain accurate even when side-loaded EPUB and KEPUB editions have shifted spine indices (e.g., `kepubify-titlepage-dummy.xhtml`).

## Quick Start (Docker)

```bash
git clone https://github.com/gokdenizinan/gokdeniz-books.git
cd gokdeniz-books
docker compose up -d --build
```

By default the container listens on port `8000` (place behind Caddy, Nginx, or Traefik for HTTPS). Open the web UI to complete one-time account setup and copy your device URLs:

- **Kobo (`Kobo eReader.conf`):** `api_endpoint=https://your-domain.example/kobo/<token>`
- **CrossPoint / X4 OPDS:** `https://your-domain.example/o/<short-token>`
- **CrossPoint / KOReader KOSync:** `https://your-domain.example/kosync` (username + password from web UI)

## Project Structure

- `app/main.py` — FastAPI app, session auth (`scrypt`), upload/library REST API, optional one-time CWA import.
- `app/kobo.py` — Kobo Stock Nickel Sync API v1, OAuth/OIDC stubs for firmware 4.38+, cover resizing, reading-state endpoints.
- `app/kosync.py` — KOReader / CrossPoint KOSync server endpoints.
- `app/opds.py` — OPDS 1.2 Atom catalog (Basic Auth & compact token route).
- `app/epub_tools.py` — `kepubify` wrapper, partial-MD5 hashing, visible-text `koboSpan` indexer, bidirectional DOM XPath ↔ `KoboSpan` translator.
- `app/library.py` & `app/db.py` — SQLite schema, book ingestion, hash matching, progress state management.
- `app/static/index.html` — Zero-dependency single-page Web UI.

## License

MIT — see [LICENSE](LICENSE).
