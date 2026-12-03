<div align="center">

# gokdeniz-books

**Self-hosted e-book library & cross-ecosystem reading-progress sync server**  
Uniting **Kobo Stock Nickel** (no KOReader required) and **CrossPoint / KOReader** devices (e.g., Xteink X4) behind a single drag-and-drop web app.

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=flat-square&logo=docker&logoColor=white)](https://www.docker.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b?style=flat-square)](LICENSE)

<br />

<img src="docs/screenshot.png" alt="gokdeniz-books Web UI" width="880" />

</div>

---

## Why `gokdeniz-books`?

Reading across a **Kobo** (with its clean native Nickel UI) and an **ESP32 e-reader like Xteink X4** (running CrossPoint / KOSync) normally forces you into either installing KOReader on Kobo or manually juggling Calibre-Web plugins and broken percentage sync.

With `gokdeniz-books`, you **drag and drop an `.epub` or `.kepub.epub` once**:
- The server automatically generates both **KEPUB** (`kepubify --no-add-dummy-titlepage`) and **EPUB**, extracts covers and metadata, and indexes spine geometry, visible-text `koboSpan` anchors, and KOReader partial-MD5 hashes.
- **Kobo** downloads KEPUBs and syncs reading progress natively with its built-in **1-tap Sync**.
- **X4 / CrossPoint / KOReader** downloads EPUBs over a compact **OPDS** feed and syncs progress via **KOSync**.
- Reading positions are translated **bidirectionally at paragraph granularity** (`CrossPoint XPath ↔ KoboSpan`).

---

## Device Compatibility Matrix

| Ecosystem | Delivery Protocol | Progress Sync | Auth | Position Granularity |
| :--- | :--- | :--- | :--- | :--- |
| **Kobo (Stock Nickel 4.38+)** | Kobo Sync API v1 (`KEPUB`) | Native `/v1/library/{uuid}/state` | Per-user 32-char token + OIDC stubs | Exact `KoboSpan` (`file.xhtml#kobo.X.Y`) |
| **Xteink X4 (CrossPoint 2.0+)** | Compact OPDS (`/o/{12-char}`) | KOSync (`/kosync`) | Token OPDS + KOSync credentials | Exact XPath (`/body/DocFragment[N]/...`) |
| **KOReader (Any Device)** | OPDS 1.2 (`/opds`) | KOSync (`/kosync`) | HTTP Basic / KOSync MD5 key | Exact XPath + percentage |
| **Web Browser** | Direct EPUB / KEPUB download | Manual % slider & device linking | `scrypt` + signed `HttpOnly` cookie | Spine + percentage |

---

## Architecture

```mermaid
flowchart LR
    Web["Web UI<br/>(Drag & Drop)"] -->|Upload EPUB / KEPUB| App["gokdeniz-books<br/>(FastAPI + SQLite WAL)"]
    App -->|kepubify + DOM Indexer| Store["EPUB + KEPUB<br/>Spine & KoboSpan Map"]
    Kobo["Kobo<br/>(Stock Nickel 4.38+)"] <-->|Kobo Sync API v1<br/>OIDC + KoboSpan| App
    X4["Xteink X4 / CrossPoint<br/>& KOReader"] <-->|Compact OPDS +<br/>KOSync XPath| App
```

### Bidirectional Position Translation (`app/epub_tools.py`)

Most cross-platform sync tools only pass coarse book percentages, which frequently lands readers several chapters off inside multi-chapter XHTML files. `gokdeniz-books` solves this with three layers:

1. **Spine-Shift Reconciliation:** Cross-checks `DocFragment[N]` against cumulative book percentage so even pre-existing side-loaded EPUB and KEPUB editions with ±1/±2 spine offsets (e.g., `kepubify-titlepage-dummy.xhtml`) always resolve to the right chapter file.
2. **Visible-Character Offsets:** Measures `koboSpan` positions using stripped visible text length rather than raw HTML byte offsets (preventing embedded images or heavy markup from skewing chapter progress).
3. **DOM-Level XPath ↔ `KoboSpan` Mapping:** Walks the actual EPUB/KEPUB XHTML DOM on disk to match paragraphs between CrossPoint XPaths (`/body/DocFragment[4]/body/p[271]/text().0`) and Kobo anchors (`main-3.xhtml#kobo.275.1`).

---

## Security Highlights

- **Password Hashing:** `scrypt` (`n=16384, r=8, p=1`) with per-user random salt and constant-time verification (`hmac.compare_digest`).
- **Constant-Time Token Auth:** Strict hex validation and `hmac.compare_digest` for both Kobo and compact OPDS tokens (with 1-click token rotation in the Web UI).
- **Brute-Force & Abuse Controls:** Per-IP login rate limiting (`10` failed attempts / `5 min` → `429`), `100 MB` upload cap per file, and `HttpOnly` / `SameSite=Lax` / `Secure` session cookies.
- **Hardened Headers:** `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer` on all responses.

---

## Quick Start

```bash
git clone https://github.com/gokdenizinan/gokdeniz-books.git
cd gokdeniz-books
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

Open `http://localhost:8000` (or your HTTPS reverse proxy URL) to complete one-time account setup and copy your device endpoints from **Cihaz Kurulumu**.

<details>
<summary><b>Kobo Setup (Stock Nickel — no KOReader needed)</b></summary>

1. Connect your Kobo over USB and open `.kobo/Kobo/Kobo eReader.conf`.
2. Replace the `api_endpoint=` line under `[OneStoreServices]` with the line shown in the Web UI:
   ```ini
   api_endpoint=https://your-domain.example/kobo/<your-kobo-token>
   ```
3. Eject safely and tap **Sync** on your Kobo.

</details>

<details>
<summary><b>Xteink X4 / CrossPoint Setup</b></summary>

- **OPDS Server URL** *(uses the compact `/o/{12-char}` route to fit CrossPoint's 64-character URL field)*:
  ```text
  https://your-domain.example/o/<your-12-char-token>
  ```
- **KOReader Sync (KOSync):**
  - Server URL: `https://your-domain.example/kosync`
  - Username & Password: the account created during Web UI setup.

</details>

<details>
<summary><b>Reverse Proxy Example (Caddy Automatic HTTPS)</b></summary>

```caddyfile
books.example.com {
    reverse_proxy gokdeniz-books:8000
}
```

</details>

---

## Project Structure

| File | Responsibility |
| :--- | :--- |
| `app/main.py` | FastAPI app, `scrypt` session auth, login rate limiting, security headers, upload & library REST API |
| `app/kobo.py` | Kobo Stock Nickel Sync API v1, 4.38+ OIDC/OAuth stubs, cover resizing, `/state` sync |
| `app/kosync.py` | KOReader / CrossPoint KOSync server endpoints & unmatched book capture |
| `app/opds.py` | OPDS 1.2 Atom catalog (HTTP Basic `/opds` + compact token `/o/{token}`) |
| `app/epub_tools.py` | `kepubify` wrapper, partial-MD5 hashing, visible-text `koboSpan` indexer, DOM XPath ↔ `KoboSpan` translator |
| `app/library.py` & `app/db.py` | SQLite WAL schema, book ingestion, hash auto-matching, bidirectional progress state |
| `app/static/index.html` | Zero-dependency single-page Web UI (dark/light mode, drag-and-drop upload, device setup) |

---

## License

MIT — see [LICENSE](LICENSE).
