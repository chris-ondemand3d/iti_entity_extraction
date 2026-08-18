"""
Scraper for the ITI Academy Consensus Database.

The listing page (https://academy.iti.org/academy/consensus-database) renders
its result list client-side via a JS widget that calls a search API which
requires an authenticated session and returns nothing for guests. Individual
consensus statement detail pages, however, are fully server-rendered and
public, and are resolved purely by a numeric id at the end of the URL -- the
slug text in the URL is cosmetic and ignored by the server:

    https://academy.iti.org/academy/consensus-database/consensus-statement/-/consensus/<any-slug>/<id>

So discovery works by probing a range of ids and keeping the ones that
render a real consensus statement. This was verified against the live site
on 2026-07-27: ids in [1, 3000] contain exactly 71 consensus statements, one
of which (id 2201, "EF-4878") is an empty placeholder/test entry with no
authors, no references and dummy "1,2,3..." content -- excluding it leaves
70 entries, matching the count shown on the site.

Usage:
    python iti_consensus_scraper.py --limit 3               # try first 3
    python iti_consensus_scraper.py                          # all ~70
    python iti_consensus_scraper.py --ids 1819 1808 1701     # specific ids
    python iti_consensus_scraper.py --discover               # re-scan id range instead of using cache
"""

import argparse
import json
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://academy.iti.org"
DETAIL_URL_TEMPLATE = (
    BASE_URL
    + "/academy/consensus-database/consensus-statement/-/consensus/x/{id}"
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; ITIConsensusScraper/1.0; "
        "+for academic/personal knowledge-extraction use)"
    )
}

OUTPUT_DIR = Path(__file__).parent / "output"
PDF_DIR = OUTPUT_DIR / "pdfs"
JSON_PATH = OUTPUT_DIR / "consensus_data.json"
ID_CACHE_PATH = OUTPUT_DIR / "discovered_ids.json"

# Known-good id range as of 2026-07-27 (see module docstring). Used as the
# default discovery window; harmless to widen if the database grows.
DEFAULT_SCAN_START = 1
DEFAULT_SCAN_END = 3000


def slugify(text, maxlen=80):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:maxlen].strip("-") or "untitled"


def fetch(session, url, retries=3, timeout=25):
    last_exc = None
    for attempt in range(retries):
        try:
            resp = session.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise last_exc


def discover_ids(session, start=DEFAULT_SCAN_START, end=DEFAULT_SCAN_END, delay=0.0):
    """Probe every id in [start, end) and return the ones that are real,
    non-placeholder consensus statements, in ascending order."""
    found = []
    for i in range(start, end):
        url = DETAIL_URL_TEMPLATE.format(id=i)
        try:
            resp = fetch(session, url, retries=2)
        except requests.RequestException:
            continue
        soup = BeautifulSoup(resp.text, "lxml")
        if is_valid_consensus_page(soup):
            found.append(i)
            print(f"  [discover] found id={i}: {get_title(soup)!r}")
        if delay:
            time.sleep(delay)
    return found


def is_valid_consensus_page(soup):
    if not soup.select_one(".iti-consensus__content"):
        return False
    title = get_title(soup)
    if not title:
        return False
    # Filter out empty placeholder/test entries (e.g. id 2201 "EF-4878"):
    # no authors, no references, and statement bodies are just "1", "2", ...
    authors = get_authors(soup)
    references = get_references(soup)
    statements_text = " ".join(
        p.get_text(strip=True) for p in soup.select(".iti-consensus__content p")
    )
    if not authors and not references and re.fullmatch(r"[\d\s]*", statements_text):
        return False  # empty placeholder/test entry, e.g. id 2201 "EF-4878"
    return True


def get_title(soup):
    h1 = soup.select_one("main h1, header h1, .academy-header h1")
    if not h1:
        h1 = soup.find("h1")
    return h1.get_text(strip=True) if h1 else None


def get_authors(soup):
    authors = []
    container = soup.select_one(".academy-header__authors")
    if not container:
        return authors
    for a in container.find_all("a"):
        name = a.get_text(strip=True)
        if name:
            authors.append({"name": name, "profile_url": urljoin(BASE_URL, a.get("href", ""))})
    return authors


def get_prepend_meta(soup):
    """The line above the title, e.g. 'Digital Technologies, ITI CC 2018'."""
    el = soup.select_one(".academy-header__prepend")
    raw = el.get_text(strip=True) if el else ""
    year = None
    m = re.search(r"ITI\s*CC\s*(\d{4})", raw)
    if m:
        year = int(m.group(1))
    group = re.sub(r",?\s*ITI\s*CC\s*\d{4}\s*$", "", raw).strip().strip(",").strip()
    return {"raw": raw, "review_group": group or None, "year": year}


def get_domain(soup):
    """The learning-domain slug/name, from the section/header class and the
    last tag in the footer tag list."""
    section = soup.select_one("section[class*='academy-domain--']")
    slug = None
    if section:
        for cls in section.get("class", []):
            m = re.match(r"academy-domain--(.+)", cls)
            if m:
                slug = m.group(1)
                break
    tags = get_footer_tags(soup)
    name = None
    known_non_domain = {"consensus statement", "languages"}
    language_names = {
        "english", "chinese", "french", "german", "italian",
        "japanese", "portuguese", "russian", "spanish",
    }
    for t in reversed(tags):
        low = t.lower()
        if low in known_non_domain or low in language_names:
            continue
        if "consensus conference" in low:
            continue
        name = t
        break
    return {"slug": slug, "name": name}


def get_footer_tags(soup):
    tags = []
    container = soup.select_one("footer .academy-tags")
    if container:
        for span in container.find_all("span"):
            text = span.get_text(strip=True)
            if text:
                tags.append(text)
    return tags


def get_conference(soup):
    for tag in get_footer_tags(soup):
        if "consensus conference" in tag.lower():
            return tag
    return None


# Section headings vary across conference years (e.g. 2008-era pages use
# "General Comments" / "Treatment Guidelines" instead of "Consensus
# Statements" / "Clinical Recommendations", and 2019+ pages add a "Patient
# Perspectives" section). Rather than hardcode heading names, every <h2>
# immediately followed by a .iti-consensus__content <div> is treated as a
# content section (this also naturally excludes "Downloads and References",
# which is followed by .iti-consensus__references, and "Related items",
# which is followed by a slider div).
NUMBER_PATTERNS = [
    # Anchored to the start of the paragraph so that a mid-sentence citation
    # like "Based on Consensus Statement 2, ..." is not mistaken for a new
    # item header.
    re.compile(r"^Consensus\s+Statement\s*(\d+)", re.I),
    re.compile(r"^\(?(\d+)\)"),  # "1)" or "(1)" style clinical recommendations
    re.compile(r"^Statement\s*(\d+)", re.I),
]

CONSENSUS_HEADING_KEYWORDS = ("consensus statement", "general comment", "summary")
RECOMMENDATION_HEADING_KEYWORDS = ("clinical recommendation", "recommendation")


def _detect_number(text):
    for pat in NUMBER_PATTERNS:
        m = pat.search(text)
        if m:
            return int(m.group(1))
    return None


def _parse_section(content_div):
    raw_html = content_div.decode_contents()
    blocks = content_div.find_all(["p", "ul", "ol"], recursive=False)
    raw_text = "\n\n".join(b.get_text(" ", strip=True) for b in blocks)

    items = []
    current = None
    for b in blocks:
        text = b.get_text(" ", strip=True)
        if not text:
            continue
        number = _detect_number(text) if b.name == "p" else None
        if number is not None:
            if current:
                items.append(current)
            current = {"number": number, "heading": text, "text": ""}
        else:
            if current is None:
                current = {"number": None, "heading": None, "text": ""}
            current["text"] = (current["text"] + "\n\n" + text).strip()
    if current:
        items.append(current)

    return {"items": items, "raw_html": raw_html, "raw_text": raw_text}


def get_sections(soup):
    """Return every {heading, items, raw_html, raw_text} content section on
    the page, in document order."""
    sections = []
    for h2 in soup.find_all("h2"):
        sib = h2.find_next_sibling()
        if sib is not None and sib.name == "div" and "iti-consensus__content" in sib.get("class", []):
            heading = h2.get_text(strip=True)
            sections.append({"heading": heading, **_parse_section(sib)})
    return sections


def _pick_section(sections, keywords, used):
    for s in sections:
        if id(s) in used:
            continue
        low = s["heading"].lower()
        if any(k in low for k in keywords):
            used.add(id(s))
            return s
    return None


def get_references(soup):
    refs = []
    container = soup.select_one(".iti-consensus__references")
    if not container:
        return refs
    for a in container.find_all("a", href=True):
        label = a.get_text(" ", strip=True)
        href = urljoin(BASE_URL, a["href"])
        refs.append({"label": label, "url": href, "filename": href.rsplit("/", 1)[-1]})
    return refs


def get_video_url(soup):
    iframe = soup.select_one("#vimeo-frame")
    return iframe.get("src") if iframe else None


def parse_detail_page(html, entry_id, source_url):
    soup = BeautifulSoup(html, "lxml")
    prepend = get_prepend_meta(soup)
    domain = get_domain(soup)

    sections = get_sections(soup)
    used = set()
    consensus_section = _pick_section(sections, CONSENSUS_HEADING_KEYWORDS, used)
    recommendation_section = _pick_section(sections, RECOMMENDATION_HEADING_KEYWORDS, used)
    other_sections = [s for s in sections if id(s) not in used]

    empty_section = {"items": [], "raw_html": None, "raw_text": None}

    return {
        "id": entry_id,
        "source_url": source_url,
        "title": get_title(soup),
        "year": prepend["year"],
        "review_group": prepend["review_group"],
        "conference": get_conference(soup),
        "domain": domain["name"],
        "domain_slug": domain["slug"],
        "authors": get_authors(soup),
        "consensus_statements": {k: v for k, v in (consensus_section or empty_section).items() if k != "heading"},
        "clinical_recommendations": {k: v for k, v in (recommendation_section or empty_section).items() if k != "heading"},
        "other_sections": [{"heading": s["heading"], "items": s["items"], "raw_text": s["raw_text"]} for s in other_sections],
        "references": get_references(soup),
        "video_url": get_video_url(soup),
        "tags": get_footer_tags(soup),
    }


def download_pdfs(session, entry):
    saved = []
    for ref in entry["references"]:
        url = ref["url"]
        if not url.lower().endswith(".pdf"):
            saved.append({**ref, "local_path": None, "status": "skipped-non-pdf"})
            continue
        filename = f"{entry['id']}_{slugify(entry['title'])}_{slugify(Path(ref['filename']).stem, 60)}.pdf"
        local_path = PDF_DIR / filename
        if local_path.exists() and local_path.stat().st_size > 0:
            saved.append({**ref, "local_path": str(local_path.relative_to(OUTPUT_DIR)), "status": "cached"})
            continue
        try:
            resp = fetch(session, url)
            local_path.write_bytes(resp.content)
            saved.append({**ref, "local_path": str(local_path.relative_to(OUTPUT_DIR)), "status": "downloaded"})
            print(f"    saved PDF: {filename} ({len(resp.content)} bytes)")
        except requests.RequestException as exc:
            saved.append({**ref, "local_path": None, "status": f"error: {exc}"})
            print(f"    FAILED to download {url}: {exc}")
    return saved


def scrape_entry(session, entry_id):
    url = DETAIL_URL_TEMPLATE.format(id=entry_id)
    resp = fetch(session, url)
    entry = parse_detail_page(resp.text, entry_id, url)
    entry["references"] = download_pdfs(session, entry)
    return entry


def load_or_discover_ids(session, force_discover):
    if not force_discover and ID_CACHE_PATH.exists():
        cached = json.loads(ID_CACHE_PATH.read_text(encoding="utf-8"))
        print(f"Using cached id list ({len(cached)} ids) from {ID_CACHE_PATH}. Pass --discover to rescan.")
        return cached

    print(f"Discovering consensus statement ids by scanning range [{DEFAULT_SCAN_START}, {DEFAULT_SCAN_END})...")
    ids = discover_ids(session, DEFAULT_SCAN_START, DEFAULT_SCAN_END)
    ID_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ID_CACHE_PATH.write_text(json.dumps(ids, indent=2), encoding="utf-8")
    print(f"Discovered {len(ids)} valid consensus statement ids. Cached to {ID_CACHE_PATH}.")
    return ids


def main():
    parser = argparse.ArgumentParser(description="Scrape the ITI Academy Consensus Database.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N entries.")
    parser.add_argument("--ids", type=int, nargs="+", default=None, help="Scrape only these specific ids.")
    parser.add_argument("--discover", action="store_true", help="Force re-discovery of ids instead of using the cache.")
    args = parser.parse_args()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    PDF_DIR.mkdir(parents=True, exist_ok=True)

    session = requests.Session()

    if args.ids:
        ids = args.ids
    else:
        ids = load_or_discover_ids(session, args.discover)
        if args.limit:
            ids = ids[: args.limit]

    print(f"Scraping {len(ids)} entries: {ids}")

    results = []
    for n, entry_id in enumerate(ids, start=1):
        print(f"[{n}/{len(ids)}] id={entry_id}")
        try:
            entry = scrape_entry(session, entry_id)
            results.append(entry)
            print(f"    title: {entry['title']}")
            print(f"    year: {entry['year']}, authors: {[a['name'] for a in entry['authors']]}")
            print(f"    consensus statements: {len(entry['consensus_statements']['items'])}, "
                  f"clinical recommendations: {len(entry['clinical_recommendations']['items'])}, "
                  f"references: {len(entry['references'])}")
        except requests.RequestException as exc:
            print(f"    FAILED: {exc}")

    JSON_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nWrote {len(results)} entries to {JSON_PATH}")


if __name__ == "__main__":
    main()
