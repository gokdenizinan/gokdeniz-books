from __future__ import annotations

import hashlib
import html
import io
import json
import posixpath
import re
import shutil
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

CHUNK_SIZE = 1024
OFFSET_COUNT = 12  # i = -1..10 -> exact match with KOReaderDocumentId.cpp


def koreader_partial_md5(file_path: Path) -> str:
    """Exact KOReader / CrossPoint partial MD5 hash."""
    size = file_path.stat().st_size
    md5 = hashlib.md5()
    with file_path.open("rb") as f:
        for i in range(-1, OFFSET_COUNT - 1):
            offset = 0 if i < 0 else (CHUNK_SIZE << (2 * i))
            if offset >= size:
                continue
            f.seek(offset)
            data = f.read(min(CHUNK_SIZE, size - offset))
            if data:
                md5.update(data)
    return md5.hexdigest()


def filename_md5(filename: str) -> str:
    base = Path(filename).name
    return hashlib.md5(base.encode("utf-8")).hexdigest()


def normalize_match_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("ı", "i")
    s = re.sub(r"\.(kepub\.epub|kepub|epub)$", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def run_kepubify(epub_path: Path, out_kepub_path: Path) -> bool:
    kepubify = shutil.which("kepubify")
    if not kepubify:
        return False
    out_kepub_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [kepubify, "-u", "--no-add-dummy-titlepage", "-o", str(out_kepub_path), str(epub_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return res.returncode == 0 and out_kepub_path.exists() and out_kepub_path.stat().st_size > 0


@dataclass
class SpineEntry:
    spine_index: int  # 1-based (matches CrossPoint /body/DocFragment[N])
    href: str  # path inside zip (matches Kobo Location.Source)
    char_count: int
    cum_start_pct: float = 0.0
    cum_end_pct: float = 0.0
    # List of [span_id, frac_in_chapter] sampled for fast bidirectional lookup
    kobo_spans: list[list] = field(default_factory=list)


@dataclass
class EpubMetadata:
    title: str
    authors: str
    language: str
    publisher: str
    description: str
    cover_bytes: bytes | None
    spine: list[SpineEntry]
    total_chars: int


def _strip_tags_visible_text(chunk: str) -> str:
    chunk = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", chunk, flags=re.I | re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
    return re.sub(r"\s+", " ", text).strip()


def _strip_tags_visible_len(xhtml: str) -> int:
    body_m = re.search(r"<body\b[^>]*>(.*)</body>", xhtml, re.I | re.S)
    chunk = body_m.group(1) if body_m else xhtml
    return len(_strip_tags_visible_text(chunk))


def _extract_kobo_spans_detailed(xhtml: str) -> list[tuple[str, float, int]]:
    """
    Extract every (span_id, visible_char_fraction_0_to_1, char_offset) from KEPUB koboSpan elements.
    Uses cumulative visible text length instead of raw HTML byte offset so images/tags don't skew positions.
    """
    body_m = re.search(r"<body\b[^>]*>(.*)</body>", xhtml, re.I | re.S)
    chunk = body_m.group(1) if body_m else xhtml
    chunk = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", chunk, flags=re.I | re.S)

    matches = list(re.finditer(r'<span\b[^>]*\bid="(kobo\.\d+\.\d+)"[^>]*>', chunk))
    if not matches:
        matches = list(re.finditer(r'id="(kobo\.\d+\.\d+)"', chunk))
    if not matches:
        return []

    raw_positions: list[tuple[str, int]] = []
    cum_chars = 0
    prev_end = 0
    for m in matches:
        between = chunk[prev_end : m.start()]
        if between:
            seg = _strip_tags_visible_text(between)
            if seg:
                cum_chars += len(seg) + 1
        raw_positions.append((m.group(1), cum_chars))
        prev_end = m.end()

    tail = chunk[prev_end:]
    if tail:
        seg = _strip_tags_visible_text(tail)
        if seg:
            cum_chars += len(seg)

    total_chars = max(cum_chars, 1)
    return [(sid, min(1.0, c / total_chars), c) for sid, c in raw_positions]


def _extract_kobo_spans(xhtml: str) -> list[list]:
    """Extract sampled [span_id, visible_fraction_0_to_1] for compact SQLite storage."""
    detailed = _extract_kobo_spans_detailed(xhtml)
    if not detailed:
        return []
    step = max(1, len(detailed) // 200)
    result: list[list] = []
    for idx in range(0, len(detailed), step):
        sid, frac, _ = detailed[idx]
        result.append([sid, round(frac, 5)])
    last_sid, last_frac, _ = detailed[-1]
    if result[-1][0] != last_sid:
        result.append([last_sid, round(last_frac, 5)])
    return result


def _find_opf_path(zf: zipfile.ZipFile) -> str | None:
    try:
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        for el in container.iter():
            if el.tag.endswith("rootfile") and el.attrib.get("full-path"):
                return el.attrib["full-path"]
    except Exception:
        pass
    for name in zf.namelist():
        if name.lower().endswith(".opf"):
            return name
    return None


def _resolve_zip_path(base_dir: str, href: str) -> str:
    href_clean = href.split("#", 1)[0].split("?", 1)[0]
    from urllib.parse import unquote

    href_clean = unquote(href_clean)
    if not base_dir:
        return posixpath.normpath(href_clean).lstrip("/")
    return posixpath.normpath(posixpath.join(base_dir, href_clean)).lstrip("/")


def parse_epub(epub_path: Path, kepub_path: Path | None = None, fallback_title: str = "") -> EpubMetadata:
    title = fallback_title or epub_path.stem
    authors_list: list[str] = []
    language = "tr"
    publisher = ""
    description = ""
    cover_bytes: bytes | None = None
    spine: list[SpineEntry] = []

    with zipfile.ZipFile(epub_path, "r") as zf:
        names = set(zf.namelist())
        opf_path = _find_opf_path(zf)
        opf_dir = posixpath.dirname(opf_path) if opf_path else ""
        manifest: dict[str, tuple[str, str, str]] = {}  # id -> (full_href, media_type, properties)
        cover_id: str | None = None

        if opf_path and opf_path in names:
            root = ET.fromstring(zf.read(opf_path))
            for el in root.iter():
                tag = el.tag.rsplit("}", 1)[-1]
                text = (el.text or "").strip()
                if tag == "title" and text and title == (fallback_title or epub_path.stem):
                    title = text
                elif tag == "creator" and text:
                    authors_list.append(text)
                elif tag == "language" and text:
                    language = text.split("-")[0].lower()[:2] or "tr"
                elif tag == "publisher" and text and not publisher:
                    publisher = text
                elif tag == "description" and text and not description:
                    description = re.sub(r"<[^>]+>", " ", html.unescape(text)).strip()[:1000]
                elif tag == "meta" and el.attrib.get("name") == "cover" and el.attrib.get("content"):
                    cover_id = el.attrib["content"]
                elif tag == "item":
                    item_id = el.attrib.get("id", "")
                    href = el.attrib.get("href", "")
                    mt = el.attrib.get("media-type", "")
                    props = el.attrib.get("properties", "")
                    if item_id and href:
                        manifest[item_id] = (_resolve_zip_path(opf_dir, href), mt, props)

            # Find cover image
            cover_href: str | None = None
            for item_id, (full_href, mt, props) in manifest.items():
                if "cover-image" in props.split() and mt.startswith("image/"):
                    cover_href = full_href
                    break
            if not cover_href and cover_id and cover_id in manifest:
                cand_href, cand_mt, _ = manifest[cover_id]
                if cand_mt.startswith("image/"):
                    cover_href = cand_href
            if not cover_href:
                for item_id, (full_href, mt, _) in manifest.items():
                    if mt.startswith("image/") and ("cover" in item_id.lower() or "cover" in full_href.lower()):
                        cover_href = full_href
                        break
            if cover_href and cover_href in names:
                try:
                    raw = zf.read(cover_href)
                    img = Image.open(io.BytesIO(raw)).convert("RGB")
                    img.thumbnail((600, 900))
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=86)
                    cover_bytes = buf.getvalue()
                except Exception:
                    cover_bytes = None

            # Parse spine order
            spine_el = None
            for el in root.iter():
                if el.tag.rsplit("}", 1)[-1] == "spine":
                    spine_el = el
                    break
            if spine_el is not None:
                idx = 0
                for itemref in spine_el:
                    if itemref.tag.rsplit("}", 1)[-1] != "itemref":
                        continue
                    idref = itemref.attrib.get("idref", "")
                    if idref not in manifest:
                        continue
                    idx += 1
                    full_href = manifest[idref][0]
                    chars = 0
                    if full_href in names:
                        try:
                            xhtml = zf.read(full_href).decode("utf-8", errors="ignore")
                            chars = _strip_tags_visible_len(xhtml)
                        except Exception:
                            chars = 0
                    spine.append(SpineEntry(spine_index=idx, href=full_href, char_count=max(chars, 1)))

    # If we have a KEPUB, extract koboSpan anchors per spine item for accurate Kobo <-> X4 mapping
    if kepub_path and kepub_path.exists() and spine:
        try:
            with zipfile.ZipFile(kepub_path, "r") as kzf:
                knames = set(kzf.namelist())
                for entry in spine:
                    if entry.href in knames:
                        khtml = kzf.read(entry.href).decode("utf-8", errors="ignore")
                        entry.kobo_spans = _extract_kobo_spans(khtml)
        except Exception:
            pass

    total_chars = sum(s.char_count for s in spine)
    if total_chars > 0:
        running = 0
        for s in spine:
            s.cum_start_pct = running / total_chars
            running += s.char_count
            s.cum_end_pct = running / total_chars

    authors = ", ".join(dict.fromkeys(authors_list)) or "Bilinmeyen Yazar"
    return EpubMetadata(
        title=title,
        authors=authors,
        language=language,
        publisher=publisher,
        description=description,
        cover_bytes=cover_bytes,
        spine=spine,
        total_chars=total_chars,
    )


def _read_zip_xhtml(zip_path: Path | None, href: str) -> str | None:
    if not zip_path or not zip_path.exists() or not href:
        return None
    target = href.split("#", 1)[0].lstrip("/")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            if target in names:
                return zf.read(target).decode("utf-8", errors="ignore")
            for n in names:
                nc = n.lstrip("/")
                if nc == target or nc.endswith("/" + target) or target.endswith("/" + nc):
                    return zf.read(n).decode("utf-8", errors="ignore")
    except Exception:
        return None
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _parse_xhtml_body(xhtml: str) -> ET.Element | None:
    if not xhtml:
        return None
    cleaned = xhtml.lstrip("\ufeff").strip()
    cleaned = re.sub(r"<!DOCTYPE[^>]*>", "", cleaned, flags=re.I)
    # Strip named HTML entities XML doesn't know (e.g., &nbsp;)
    cleaned = re.sub(r"&nbsp;", "&#160;", cleaned, flags=re.I)
    try:
        root = ET.fromstring(cleaned)
    except Exception:
        # Fallback: extract just <body>...</body>
        m = re.search(r"<body\b[^>]*>.*</body>", cleaned, flags=re.I | re.S)
        if not m:
            return None
        try:
            root = ET.fromstring(m.group(0))
        except Exception:
            return None
    if _local_tag(root.tag) == "body":
        return root
    for el in root.iter():
        if _local_tag(el.tag) == "body":
            return el
    return None


def _elem_text(el: ET.Element) -> str:
    raw = "".join(el.itertext())
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def _unwrap_kobo_container(body: ET.Element) -> ET.Element:
    """If body is wrapped in kepubify's <div id='book-columns'><div id='book-inner'>, return book-inner."""
    cur = body
    for expected_id in ("book-columns", "book-inner"):
        children = [c for c in cur if isinstance(c.tag, str)]
        if len(children) == 1 and _local_tag(children[0].tag) == "div" and children[0].attrib.get("id") == expected_id:
            cur = children[0]
        else:
            break
    return cur


def _walk_xpath_steps(start_el: ET.Element, rel_path: str) -> tuple[ET.Element | None, int]:
    """
    Walk KOReader/CrossPoint relative XPath like '/section[1]/p[60]/text()[2].16' or '/p[271]/text().0'.
    Returns (matched_element, char_offset_in_element).
    """
    char_offset = 0
    m_off = re.search(r"\.(\d+)$", rel_path)
    if m_off:
        char_offset = int(m_off.group(1))
        rel_path = rel_path[: m_off.start()]

    steps = [s for s in rel_path.strip("/").split("/") if s and not s.startswith("text(")]
    cur = start_el
    for step in steps:
        sm = re.match(r"^([a-zA-Z0-9_-]+)(?:\[(\d+)\])?$", step)
        if not sm:
            return None, char_offset
        tag_want = sm.group(1).lower()
        idx_want = int(sm.group(2)) if sm.group(2) else 1
        same_tag = [c for c in cur if _local_tag(c.tag) == tag_want]
        if 1 <= idx_want <= len(same_tag):
            cur = same_tag[idx_want - 1]
        else:
            return None, char_offset
    return cur, char_offset


def _first_kobo_span_in_elem(el: ET.Element, char_offset: int = 0) -> str | None:
    """Find the koboSpan inside `el` corresponding to `char_offset` visible chars into `el`."""
    spans: list[tuple[str, int]] = []
    seen = 0
    for node in el.iter():
        sid = node.attrib.get("id", "")
        if re.match(r"^kobo\.\d+\.\d+$", sid):
            spans.append((sid, seen))
        if node.text:
            seen += len(re.sub(r"\s+", " ", node.text))
    if not spans:
        return None
    if char_offset <= 0:
        return spans[0][0]
    best = spans[0][0]
    for sid, off in spans:
        if off <= char_offset:
            best = sid
        else:
            break
    return best


def _find_kobo_span_from_xpath(
    kepub_xhtml: str,
    epub_xhtml: str | None,
    kosync_progress: str | None,
    fallback_chap_prog: float,
) -> tuple[str, float] | None:
    """
    Resolve a KOReader/CrossPoint XPath to the exact (kobo_span_id, visible_char_fraction) in `kepub_xhtml`.
    """
    detailed = _extract_kobo_spans_detailed(kepub_xhtml)
    if not detailed:
        return None
    span_frac_map = {sid: frac for sid, frac, _ in detailed}

    rel_path = ""
    if kosync_progress:
        m = re.search(r"DocFragment\[\d+\]/body(.*)$", kosync_progress)
        if m:
            rel_path = m.group(1)

    if rel_path and rel_path not in ("", "/"):
        # 1. Try walking kepub DOM directly (both raw body for KEPUB-style /div/div/p[N] and unwrapped body for EPUB-style /p[N])
        k_body = _parse_xhtml_body(kepub_xhtml)
        if k_body is not None:
            for root_cand in (k_body, _unwrap_kobo_container(k_body)):
                el, ch_off = _walk_xpath_steps(root_cand, rel_path)
                if el is not None:
                    sid = _first_kobo_span_in_elem(el, ch_off)
                    if sid and sid in span_frac_map:
                        frac = span_frac_map[sid]
                        # Sanity check: don't accept wild mismatches if file editions differ
                        if fallback_chap_prog <= 0.0 or abs(frac - fallback_chap_prog) <= 0.25:
                            return sid, frac

        # 2. Walk epub DOM to get exact target text, then match that text inside kepub DOM
        if epub_xhtml and k_body is not None:
            e_body = _parse_xhtml_body(epub_xhtml)
            if e_body is not None:
                el, ch_off = _walk_xpath_steps(e_body, rel_path)
                if el is not None:
                    target_txt = _elem_text(el)
                    key = target_txt[:48]
                    if len(key) >= 12:
                        k_inner = _unwrap_kobo_container(k_body)
                        best_match: tuple[str, float, float] | None = None
                        for cand in k_inner.iter():
                            if _local_tag(cand.tag) in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote"):
                                ct = _elem_text(cand)
                                if ct.startswith(key) or key in ct:
                                    sid = _first_kobo_span_in_elem(cand, ch_off)
                                    if sid and sid in span_frac_map:
                                        frac = span_frac_map[sid]
                                        dist = abs(frac - fallback_chap_prog)
                                        if best_match is None or dist < best_match[2]:
                                            best_match = (sid, frac, dist)
                        if best_match is not None:
                            return best_match[0], best_match[1]

    # 3. Fallback: pick exact koboSpan closest to fallback_chap_prog using exact visible-char fractions
    best_sid, best_frac, _ = min(detailed, key=lambda item: abs(item[1] - fallback_chap_prog))
    return best_sid, best_frac


def _build_element_xpath(body: ET.Element, target: ET.Element, spine_idx: int) -> str:
    """Construct CrossPoint/KOReader XPath from `body` to `target`, e.g. /body/DocFragment[4]/body/p[271]/text().0."""
    parent_map: dict[ET.Element, ET.Element] = {}
    for parent in body.iter():
        for child in parent:
            parent_map[child] = parent

    parts: list[str] = []
    cur = target
    while cur is not body and cur in parent_map:
        parent = parent_map[cur]
        tag = _local_tag(cur.tag)
        siblings = [c for c in parent if _local_tag(c.tag) == tag]
        idx = siblings.index(cur) + 1
        parts.append(f"{tag}[{idx}]")
        cur = parent
    parts.reverse()
    if parts:
        return f"/body/DocFragment[{spine_idx}]/body/" + "/".join(parts) + "/text().0"
    return f"/body/DocFragment[{spine_idx}]/body"


def _build_xpath_from_kobo_span(
    epub_xhtml: str | None,
    kepub_xhtml: str | None,
    spine_idx: int,
    kobo_value: str | None,
    fallback_chap_prog: float,
) -> tuple[str, float]:
    """
    Resolve Kobo's `kobo_value` (e.g. 'kobo.275.1') into:
    (exact CrossPoint XPath in epub DOM, exact visible_char_fraction 0..1).
    """
    exact_frac = fallback_chap_prog
    target_block_text = ""

    if kepub_xhtml and kobo_value:
        detailed = _extract_kobo_spans_detailed(kepub_xhtml)
        for sid, frac, _ in detailed:
            if sid == kobo_value:
                exact_frac = frac
                break
        k_body = _parse_xhtml_body(kepub_xhtml)
        if k_body is not None:
            parent_map: dict[ET.Element, ET.Element] = {}
            span_el: ET.Element | None = None
            for parent in k_body.iter():
                if parent.attrib.get("id") == kobo_value:
                    span_el = parent
                for child in parent:
                    parent_map[child] = parent
            if span_el is not None:
                # Walk up to nearest block element (<p>, <h1..6>, <li>, <blockquote>)
                blk = span_el
                while blk in parent_map and _local_tag(blk.tag) not in (
                    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "body"
                ):
                    blk = parent_map[blk]
                target_block_text = _elem_text(blk)
                if not target_block_text and blk in parent_map:
                    # e.g., koboSpan wraps an <img>; use next sibling block with text
                    parent = parent_map[blk]
                    children = list(parent)
                    i = children.index(blk)
                    for nxt in children[i + 1 : i + 5]:
                        t = _elem_text(nxt)
                        if t:
                            target_block_text = t
                            break

    # Match block element inside epub_xhtml (preferring the actual EPUB X4 reads)
    source_html = epub_xhtml or kepub_xhtml
    if source_html:
        e_body = _parse_xhtml_body(source_html)
        if e_body is not None:
            # Strip kepubify wrapper only if we fell back to kepub_xhtml
            blocks: list[tuple[ET.Element, str, int]] = []
            cum = 0
            for el in e_body.iter():
                if _local_tag(el.tag) in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote"):
                    txt = _elem_text(el)
                    blocks.append((el, txt, cum))
                    cum += len(txt) + 1
            total_c = max(cum, 1)

            if target_block_text and blocks:
                key = target_block_text[:48]
                matches: list[tuple[ET.Element, float]] = []
                for el, txt, pos in blocks:
                    if txt and (txt == target_block_text or (len(key) >= 10 and (txt.startswith(key) or key in txt))):
                        matches.append((el, abs((pos / total_c) - exact_frac)))
                if matches:
                    best_el = min(matches, key=lambda x: x[1])[0]
                    return _build_element_xpath(e_body, best_el, spine_idx), exact_frac

            if blocks:
                best_el = min(blocks, key=lambda b: abs((b[2] / total_c) - exact_frac))[0]
                return _build_element_xpath(e_body, best_el, spine_idx), exact_frac

    return f"/body/DocFragment[{spine_idx}]/body", exact_frac


def translate_kobo_to_kosync(
    spine_rows: list[dict],
    kobo_source: str | None,
    kobo_value: str | None,
    kobo_progress_pct: float | None,
    kobo_chapter_pct: float | None,
    epub_path: Path | None = None,
    kepub_path: Path | None = None,
) -> tuple[int, float, float, str]:
    """
    Map Kobo Nickel Location + ProgressPercent -> (spine_index, chapter_progress, overall_pct_0_1, kosync_xpath).
    """
    overall_pct = max(0.0, min(1.0, (kobo_progress_pct or 0.0) / 100.0))
    chapter_prog = max(0.0, min(1.0, (kobo_chapter_pct or 0.0) / 100.0))
    matched = None

    if kobo_source:
        src_clean = kobo_source.split("#", 1)[0].lstrip("/")
        for row in spine_rows:
            href = row["href"].lstrip("/")
            if href == src_clean or href.endswith("/" + src_clean) or src_clean.endswith("/" + href):
                matched = row
                break

    if matched is None and spine_rows:
        for row in spine_rows:
            if row["cum_start_pct"] <= overall_pct <= row["cum_end_pct"]:
                matched = row
                break
        if matched is None:
            matched = spine_rows[-1] if overall_pct >= 0.99 else spine_rows[0]

    if matched is None:
        return 1, chapter_prog, overall_pct, "/body/DocFragment[1]/body"

    spine_idx = int(matched["spine_index"])
    href = str(matched["href"])

    # Compute exact chapter_progress + exact CrossPoint XPath from real XHTML files if available
    kepub_xhtml = _read_zip_xhtml(kepub_path, href)
    epub_xhtml = _read_zip_xhtml(epub_path, href)

    spans = json.loads(matched.get("kobo_spans_json") or "[]")
    if not kepub_xhtml and kobo_value and spans:
        for sid, frac in spans:
            if sid == kobo_value:
                chapter_prog = float(frac)
                break
        else:
            m = re.match(r"kobo\.(\d+)\.(\d+)", kobo_value)
            if m:
                target_p = int(m.group(1))
                max_p = 1
                for sid, _ in spans:
                    sm = re.match(r"kobo\.(\d+)\.", sid)
                    if sm:
                        max_p = max(max_p, int(sm.group(1)))
                chapter_prog = max(0.0, min(1.0, target_p / max(max_p, 1)))

    xpath, exact_frac = _build_xpath_from_kobo_span(epub_xhtml, kepub_xhtml, spine_idx, kobo_value, chapter_prog)
    chapter_prog = max(0.0, min(1.0, exact_frac))

    # Recompute exact overall percentage from spine cumulative chars + exact koboSpan visible-char offset
    # (Kobo's ProgressPercent is rounded to integer 0..100, which loses up to 0.5% precision)
    span_width = max(0.0, float(matched["cum_end_pct"]) - float(matched["cum_start_pct"]))
    if span_width > 0 and (kobo_value or chapter_prog > 0.0 or spine_idx > 1):
        computed_overall = min(1.0, float(matched["cum_start_pct"]) + span_width * chapter_prog)
        if overall_pct == 0.0 or abs(computed_overall - overall_pct) <= 0.05:
            overall_pct = computed_overall
    elif span_width > 0 and chapter_prog == 0.0 and overall_pct > float(matched["cum_start_pct"]):
        chapter_prog = max(0.0, min(1.0, (overall_pct - float(matched["cum_start_pct"])) / span_width))

    return spine_idx, chapter_prog, overall_pct, xpath


def translate_kosync_to_kobo(
    spine_rows: list[dict],
    kosync_progress: str | None,
    percentage_0_1: float,
    epub_path: Path | None = None,
    kepub_path: Path | None = None,
) -> tuple[int, float, str, str, str]:
    """
    Map CrossPoint/KOReader XPath + percentage(0..1) ->
    (spine_index, chapter_progress, kobo_source, kobo_value, kobo_type).
    Cross-checks DocFragment[N] against percentage so EPUB/KEPUB spine shifts
    (e.g. kepubify-titlepage-dummy.xhtml) can never land in the wrong chapter.
    """
    pct = max(0.0, min(1.0, float(percentage_0_1)))
    spine_idx = None
    if kosync_progress:
        m = re.search(r"DocFragment\[(\d+)\]", kosync_progress)
        if m:
            spine_idx = int(m.group(1))

    by_idx = {int(r["spine_index"]): r for r in spine_rows}

    def _pct_fits_row(row: dict, tol: float = 0.035) -> bool:
        return (float(row["cum_start_pct"]) - tol) <= pct <= (float(row["cum_end_pct"]) + tol)

    matched = None
    if spine_idx is not None and spine_idx in by_idx:
        cand = by_idx[spine_idx]
        if pct == 0.0 or _pct_fits_row(cand):
            matched = cand
        else:
            # Handle +/-1 or +/-2 spine offset (e.g. kepubify-titlepage-dummy.xhtml or cover page)
            for delta in (1, -1, 2, -2):
                alt = by_idx.get(spine_idx + delta)
                if alt is not None and _pct_fits_row(alt, tol=0.025):
                    matched = alt
                    break

    if matched is None and spine_rows:
        for row in spine_rows:
            if float(row["cum_start_pct"]) <= pct <= float(row["cum_end_pct"]):
                matched = row
                break
        if matched is None:
            matched = spine_rows[-1] if pct >= 0.99 else spine_rows[0]

    if matched is None:
        return spine_idx or 1, 0.0, "", "", "KoboSpan"

    s_idx = int(matched["spine_index"])
    href = str(matched["href"])
    span_width = max(0.0, float(matched["cum_end_pct"]) - float(matched["cum_start_pct"]))
    if span_width > 0:
        chap_prog = max(0.0, min(1.0, (pct - float(matched["cum_start_pct"])) / span_width))
    else:
        chap_prog = 0.0

    # Prefer exact DOM/visible-text lookup in the actual KEPUB/EPUB XHTML
    loc_val = "kobo.1.1"
    kepub_xhtml = _read_zip_xhtml(kepub_path, href)
    epub_xhtml = _read_zip_xhtml(epub_path, href)
    if kepub_xhtml:
        resolved = _find_kobo_span_from_xpath(kepub_xhtml, epub_xhtml, kosync_progress, chap_prog)
        if resolved:
            loc_val, chap_prog = resolved
            return s_idx, chap_prog, href, loc_val, "KoboSpan"

    # Fallback to sampled spans stored in SQLite
    spans = json.loads(matched.get("kobo_spans_json") or "[]")
    if spans:
        best_sid = spans[0][0]
        best_diff = 2.0
        for sid, frac in spans:
            diff = abs(float(frac) - chap_prog)
            if diff < best_diff:
                best_diff = diff
                best_sid = sid
        loc_val = best_sid
    elif kosync_progress:
        pm = re.search(r"/p\[(\d+)\]", kosync_progress)
        if pm:
            loc_val = f"kobo.{pm.group(1)}.1"

    return s_idx, chap_prog, href, loc_val, "KoboSpan"
