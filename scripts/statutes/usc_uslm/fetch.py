"""Download one U.S. Code release point (all titles, USLM XML) from uscode.house.gov.

Two requests: the download page, which names the current release point, and the
all-titles zip it links to. The page, the zip and a fetch.json (release, sha256,
request count) are saved together, and every parse reads them from disk.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

DOWNLOAD_PAGE = "https://uscode.house.gov/download.html"
ZIP_NAME = "uslm_all_titles.zip"
PAGE_NAME = "download_page.html"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def read_download_page(page: str) -> dict:
    """Release point, zip link, currency sentence and title list, as the page prints them."""
    link = re.search(r'href="([^"]*/xml_uscAll@([^"]+)\.zip)"', page)
    if not link:
        raise ValueError("no all-titles XML link on the download page")
    text = _text(page)
    currency = re.search(r"current through (Public Law [\d-]+ \([^)]*\)(?:, except for Public Laws? [^.]*)?)\.", text)
    if not currency:
        raise ValueError("no currency sentence on the download page")
    # Title rows: "17 - Copyrights ٭"; the star (U+066D) marks positive law.
    titles = {}
    for m in re.finditer(r"(?<![\d-])(\d{1,2}) - (.+?) (?=\d+-\d+)", text[text.find("Individual Titles"):]):
        name = m.group(2)
        titles[m.group(1)] = {"name": name.replace("\u066d", "").strip(), "positive_law": "\u066d" in name}
    return {"release": link.group(2), "zip_url": urljoin(DOWNLOAD_PAGE, html.unescape(link.group(1))),
            "currency_statement": "current through " + currency.group(1), "titles": titles}


def fetch(dest_root: Path) -> Path:
    """Save the current release under ``dest_root/<release>/`` and return that folder."""
    sys.path.append(str(Path(__file__).resolve().parents[2] / "state_scrapers"))
    from vaquill_pipeline.http_client import fetch_bytes, request_counts

    body, _ = fetch_bytes(DOWNLOAD_PAGE)
    info = read_download_page(body.decode("utf-8"))
    dest = dest_root / info["release"]
    dest.mkdir(parents=True)  # refuses an existing folder
    (dest / PAGE_NAME).write_bytes(body)
    data, _ = fetch_bytes(info["zip_url"], timeout=300)
    (dest / ZIP_NAME).write_bytes(data)
    if zipfile.ZipFile(dest / ZIP_NAME).testzip() is not None:
        raise ValueError("the downloaded zip is corrupt")
    meta = {**info, "download_page": DOWNLOAD_PAGE, "fetched_at": utcnow(),
            "zip_bytes": len(data), "zip_sha256": hashlib.sha256(data).hexdigest(),
            "requests_by_host": request_counts()}
    (dest / "fetch.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest
