"""
South Carolina Code of Laws scraper.

Source:   https://www.scstatehouse.gov/code/statmast.php
Hierarchy: us/sc/statutes/title=N/chapter=M/section=S
Citation:  S.C. Code Ann. § <SECTION>  (e.g. S.C. Code Ann. § 1-1-10)

Structure of the SC statehouse site:
  - TOC page:       statmast.php         -- links /code/titleN.php
  - Title page:     titleN.php           -- table rows with chapter name + /code/tNNcMMM.php
                                            (Title 62 calls its chapters ARTICLE 1 to ARTICLE 8)
  - Chapter page:   tNNcMMM.php          -- flat inline HTML with:
      <div> ARTICLE N / Article name
      <span style="font-weight: bold;"> SECTION X-Y-Z.
      NavigableString  section title / body text
      NavigableString  HISTORY: ...

No Selenium required -- all content is server-rendered HTML.

Annlex fork: besides the chunk JSONL, the run directory gets
  sections.jsonl     one record per section and version, every status
  chapters.jsonl     one record per chapter: status, notes, conversion tables
  run_summary.json   counts, requests, errors, currency statement, fork git hash
Set ANNLEX_SC_CHAPTERS (e.g. "1-1,36-2A") to scrape only those chapters.
"""

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

current_file = Path(__file__).resolve()
src_directory = current_file.parent
while src_directory.name != "src" and src_directory.parent != src_directory:
    src_directory = src_directory.parent
project_root = src_directory.parent
if str(project_root) not in sys.path:
    sys.path.append(str(project_root))

from src.utils.pydanticModels import Addendum, AddendumType, Node, NodeText
from src.utils.scrapingHelpers import (
    get_url_as_soup,
    insert_jurisdiction_and_corpus_node,
    insert_node,
)

COUNTRY = "us"
JURISDICTION = "sc"
CORPUS = "statutes"
TABLE_NAME = f"{COUNTRY}_{JURISDICTION}_{CORPUS}"
CODE_NAME = "S.C. Code Ann."

BASE_URL = "https://www.scstatehouse.gov"
TOC_URL = "https://www.scstatehouse.gov/code/statmast.php"

# Keywords that mark a title or article structure node as repealed/reserved/expired.
RESERVED_KEYWORDS = ["REPEALED", "RESERVED", "EXPIRED", "RENUMBERED"]

# Section and chapter status (Annlex fork). A status word only counts when the
# heading starts with it ("Repealed by 2014 Act No. 213 ...") or carries it in
# brackets ("[Repealed]"), and only when there is no body: a section with a
# real body is always current_as_published.
_STATUS_WORDS = r"repealed|reserved|renumbered|recodified|transferred|expired|omitted"
_STATUS_START_RE = re.compile(rf"^[\[(]?\s*({_STATUS_WORDS})\b", re.IGNORECASE)
_STATUS_BRACKET_RE = re.compile(rf"[\[(]\s*({_STATUS_WORDS})\b[^\])]*[\])]", re.IGNORECASE)
_STATUS_ANY_RE = re.compile(rf"\b({_STATUS_WORDS})\b", re.IGNORECASE)
# Title-page chapter names put the status after a dash: "CHAPTER 21 - RESERVED".
_STATUS_TRAILING_RE = re.compile(rf"[-\u2013\u2014]\s*({_STATUS_WORDS})\s*$", re.IGNORECASE)
_STATUS_ALIASES = {"recodified": "renumbered"}

# Section header: "SECTION 1-1-10." or "SECTIONS 11-9-230 to 11-9-270. Repealed."
_SEC_NUM = r"\d+[A-Z]?-\d+[A-Z]?-\d+[A-Z]*(?:\.\d+[A-Z]*)?"
_HEADER_RE = re.compile(
    rf"^SECTIONS?\s+({_SEC_NUM})(?:\s+(?:to|through)\s+({_SEC_NUM}))?\.(?:\s+(.*))?$",
    re.IGNORECASE,
)
_LEGACY_HEADER_RE = re.compile(r"SECTION\s+([\w\-.]+?)\.", re.IGNORECASE)

# A note heading before any HISTORY line (repealed stubs have no HISTORY).
_NOTE_HEADING_RE = re.compile(
    r"^(Editor['’]s Note|Effect of Amendment|Code Commissioner['’]s Note|"
    r"Official Comments?|(South Carolina )?Reporter['’]s Comments?)$",
    re.IGNORECASE,
)
# UCC chapters (36-2A, 36-4A) use plain "Part N" lines where others use ARTICLE divs.
_PART_RE = re.compile(r"^Part\s+(\d+[A-Z]?)$", re.IGNORECASE)
# Plain "Part 2" / "Subpart 1" / "Part IV" lines between sections on bold-header pages.
_PART_LINE_RE = re.compile(r"^(?:Sub)?part\s+(?:\d+[A-Z]?|[IVXL]+)$", re.IGNORECASE)
_TABLE_CAPTION_RE = re.compile(r"^(?:DERIVATION|DISPOSITION) TABLE$")
# Title-page rows: the link says a row is a chapter, the label gives its number.
_CHAPTER_LINK_RE = re.compile(r"^/code/t\d+c\d+[A-Z]*\.php$", re.IGNORECASE)
_CHAPTER_LABEL_RE = re.compile(r"(?:CHAPTER|ARTICLE)\s+(\d[\w\-]*)", re.IGNORECASE)
_CURRENCY_RE = re.compile(r"current through the .+? Session of the General Assembly", re.IGNORECASE)

_CURRENCY = ""  # read from the master page by scrape_all_titles
_STATS_LOCK = threading.Lock()
_STATS: dict = {
    "sections": 0,
    "by_status": {},
    "status_checks": {},
    "multi_version_sections": 0,
    "chapters": 0,
    "chapters_by_status": {},
    "chapters_zero_sections": [],
}
_SINKS: dict = {}
# Title numbers: listed on the master page; expected to give chapters in this run;
# with at least one chapter record.
_TITLES: dict = {"listed": set(), "expected": set(), "with_chapters": set()}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    started = _utcnow()
    corpus_node: Node = insert_jurisdiction_and_corpus_node(COUNTRY, JURISDICTION, CORPUS)
    try:
        scrape_all_titles(corpus_node)
    finally:
        _write_run_summary(started)


# ---------------------------------------------------------------------------
# Title-level
# ---------------------------------------------------------------------------

def _titles_done_path():
    """Where we persist the set of titles already fully scraped for resume."""
    from vaquill_pipeline.config import SETTINGS
    return SETTINGS.chunks_dir / "state_sc_titles_done.txt"


def _load_titles_done() -> set:
    try:
        path = _titles_done_path()
    except Exception:
        return set()
    if not path.exists():
        return set()
    return {l.strip() for l in path.read_text().splitlines() if l.strip()}


def _mark_title_done(number: str) -> None:
    try:
        path = _titles_done_path()
    except Exception:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fh.write(f"{number}\n")
        fh.flush()


def _chapter_filter() -> set:
    """Chapters named in ANNLEX_SC_CHAPTERS ("1-1,36-2A"), lower-cased; empty = all."""
    raw = os.environ.get("ANNLEX_SC_CHAPTERS", "")
    return {c.strip().lower() for c in raw.split(",") if c.strip()}


def scrape_all_titles(corpus_node: Node) -> None:
    """Fetch the master TOC and iterate over all title links in parallel.

    Title-level resume via ``state_sc_titles_done.txt``. Concurrency set by
    ``VAQUILL_TITLE_WORKERS`` env var (default 2). Set
    ``VAQUILL_FORCE_RESCRAPE=1`` to ignore the resume file. With
    ``ANNLEX_SC_CHAPTERS`` set, only those chapters' titles are fetched and the
    resume file is neither read nor written.
    """
    global _CURRENCY
    soup = get_url_as_soup(TOC_URL)
    _CURRENCY = read_currency_statement(soup)
    print(f"[scrapeSC] currency: {_CURRENCY or 'NOT FOUND on master page'}", flush=True)

    chapters_only = _chapter_filter()
    wanted_titles = {c.split("-", 1)[0] for c in chapters_only}

    titles_done = set()
    if not chapters_only and not os.environ.get("VAQUILL_FORCE_RESCRAPE"):
        titles_done = _load_titles_done()
    if titles_done:
        print(f"[scrapeSC] resume: {len(titles_done)} titles already done: "
              f"{sorted(titles_done, key=lambda x: int(x) if x.isdigit() else 999)}",
              flush=True)

    title_links: list = []
    for a in soup.find_all("a", href=True):
        href: str = a["href"].strip()
        # Title links look like /code/titleN.php
        m = re.match(r"^/code/title(\d+)\.php$", href)
        if not m:
            continue
        number = m.group(1)
        _TITLES["listed"].add(number)
        if chapters_only and number not in wanted_titles:
            continue
        _TITLES["expected"].add(number)
        title_links.append((number, href))

    work: list = []
    for number, href in title_links:
        title_url = f"{BASE_URL}{href}"

        # One fetch per title page: the name and the chapter rows come from it.
        try:
            title_soup = get_url_as_soup(title_url)
        except Exception:
            title_soup = None
        node_name = _get_title_name(title_soup, number)
        node_id = f"{corpus_node.node_id}/title={number}"
        status = _check_reserved(node_name)

        title_node = Node(
            id=node_id,
            link=title_url,
            top_level_title=number,
            node_type="structure",
            level_classifier="title",
            number=number,
            node_name=node_name,
            parent=corpus_node.node_id,
            status=status,
        )
        insert_node(title_node, TABLE_NAME, ignore_duplicate=True, debug_mode=True)

        if status or number in titles_done:
            _TITLES["expected"].discard(number)
            continue
        work.append((title_node, title_soup))

    def _do_title(tn: Node, ts):
        try:
            scrape_title(tn, ts, chapters_only)
            if not chapters_only:
                _mark_title_done(str(tn.number))
            return (tn.number, "ok", None)
        except Exception as e:
            _record_error("title", url=str(tn.link), node_id=tn.node_id, error=e)
            return (tn.number, "failed", str(e)[:200])

    workers = int(os.environ.get("VAQUILL_TITLE_WORKERS", "2"))
    print(f"[scrapeSC] running {len(work)} titles with {workers} parallel workers", flush=True)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed(ex.submit(_do_title, tn, ts) for tn, ts in work):
            num, status_str, err = fut.result()
            if status_str == "failed":
                print(f"[scrapeSC] title {num}: {status_str}: {err}", flush=True)
            else:
                print(f"[scrapeSC] title {num}: {status_str}", flush=True)


def _get_title_name(soup: Optional[BeautifulSoup], number: str) -> str:
    """Return a clean title name like 'Title 1 - ADMINISTRATION OF THE GOVERNMENT'."""
    try:
        bh = soup.find(class_="barheader") if soup is not None else None
        if bh:
            raw = bh.get_text(" ", strip=True)
            # Strip site-wide prefix 'South Carolina Code of Laws'
            raw = re.sub(r"^South Carolina Code of Laws\s*", "", raw).strip()
            return _clean_text(raw)
    except Exception:
        pass
    return f"Title {number}"


def read_currency_statement(soup: BeautifulSoup) -> str:
    """'current through the 2026 Session of the General Assembly', as printed."""
    m = _CURRENCY_RE.search(_clean_text(soup.get_text(" ")))
    return m.group(0) if m else ""


# ---------------------------------------------------------------------------
# Chapter-level
# ---------------------------------------------------------------------------

def title_chapters(content: Tag) -> tuple:
    """(chapters, unreadable) from a title page's #contentsection.

    A row is a chapter when it links to a chapter page, whatever its label says.
    ``chapters`` holds (number, listed name, href); ``unreadable`` holds the rows
    that link to a chapter page but have no "CHAPTER N" or "ARTICLE N" label.
    """
    chapters: list = []
    unreadable: list = []
    for tr in content.find_all("tr"):
        link = next((a for a in tr.find_all("a", href=True)
                     if _CHAPTER_LINK_RE.match(a["href"].strip())), None)
        if link is None:
            continue
        href = link["href"].strip()
        tds = tr.find_all("td")
        name = _clean_text(tds[0].get_text()) if tds else ""
        m = _CHAPTER_LABEL_RE.match(name)
        if m:
            chapters.append((m.group(1), name, href))
        else:
            unreadable.append(f"{name!r} ({href})")
    return chapters, unreadable


def scrape_title(title_node: Node, soup: Optional[BeautifulSoup] = None,
                 chapters_only: Optional[set] = None) -> None:
    """Iterate over a title page's chapter rows (fetching the page if not given).

    Raises when the page gives no chapters, or, after scraping the readable ones,
    when a row links to a chapter page but has no readable number.
    """
    if soup is None:
        soup = get_url_as_soup(str(title_node.link))
    content = soup.find(id="contentsection")
    chapters, unreadable = title_chapters(content) if content is not None else ([], [])
    if chapters_only:
        chapters = [c for c in chapters if f"{title_node.number}-{c[0]}".lower() in chapters_only]

    for ch_number, chapter_name_raw, href in chapters:
        ch_url = BASE_URL + href
        node_id = f"{title_node.node_id}/chapter={ch_number}"
        status = _check_reserved(chapter_name_raw)

        chapter_node = Node(
            id=node_id,
            link=ch_url,
            top_level_title=title_node.top_level_title,
            node_type="structure",
            level_classifier="chapter",
            number=ch_number,
            node_name=chapter_name_raw,
            parent=title_node.node_id,
            status=status,
        )
        insert_node(chapter_node, TABLE_NAME, ignore_duplicate=True, debug_mode=True)

        # Annlex fork: repealed and reserved chapters are fetched too, so their
        # notes and any conversion table reach chapters.jsonl.
        scrape_chapter(chapter_node)

    if unreadable:
        raise ValueError(f"chapter rows without a readable number: {'; '.join(unreadable)}")
    if not chapters:
        raise ValueError("no chapters found on the title page")


# ---------------------------------------------------------------------------
# Section-level
# ---------------------------------------------------------------------------

def parse_chapter(content: Tag, title_number: str, chapter_number: str) -> dict:
    """Parse a chapter page's #contentsection into sections, articles and chapter notes.

    The page is a flat stream of elements:
      <div>  ARTICLE N  /  <div> Article name      (UCC chapters: plain "Part N" lines)
      <span style="font-weight: bold;">  SECTION X-Y-Z.   then the heading string
      or a plain string "SECTION X-Y-Z. Heading" / "SECTIONS A to B. Repealed."
      body strings separated by <br>, tables inside bodies
      HISTORY: ...  then Editor's Note / Effect of Amendment / ... (notes)

    Plain-text headers only count when the number starts with this chapter's
    "<title>-<chapter>-", so a section number quoted in a note is not a header.

    A plain "Part N" or "Subpart N" heading between two sections ends the first
    one; it goes to the chapter notes. On Title 62's pages, whose own header is
    "ARTICLE N", the Part is instead the ``article`` of the sections under it.
    Returns plain data; nothing is fetched or written.
    """
    plain_prefix = f"{title_number}-{chapter_number}-".lower()
    plain_layout = not any(
        re.match(r"\s*SECTION", s.get_text(), re.IGNORECASE)
        for s in content.find_all(["span", "strong", "b"])
        if _is_bold(s)
    )

    out: dict = {"heading": "", "label": "", "notes": [], "conversion_tables": [], "articles": [], "sections": []}
    article: Optional[dict] = None   # current article {"number", "label", "name"}
    article_pending: Optional[str] = None
    after_chapter_div = False
    caption: list = []               # chapter-level notes since the last section/article
    sec: Optional[dict] = None
    br_since_piece = True
    chapter_is_article = False       # Title 62: the page header is "ARTICLE N"
    nodes = list(content.contents)

    def is_header(text: str) -> bool:
        m = _HEADER_RE.match(text)
        return bool(m) and m.group(1).lower().startswith(plain_prefix)

    def is_part_heading(i: int) -> bool:
        """True when nodes[i], a "Part N" line, is a heading and not quoted text: a name
        line follows, then a section header, another Part, or the Part's own notes."""
        if sec is not None:
            if sec["body"] and not sec["in_notes"]:
                return False
            if _in_quotation(sec["notes"]):
                return False
        following = (_clean_text(n if isinstance(n, NavigableString) else n.get_text())
                     for n in nodes[i + 1:] if not isinstance(n, Comment))
        following = (t for t in following if t)
        name, after = next(following, ""), next(following, "")
        if (not name or is_header(name) or _PART_LINE_RE.match(name) or _NOTE_HEADING_RE.match(name)
                or name.upper().startswith("HISTORY:")):
            return False
        return bool(is_header(after) or _PART_LINE_RE.match(after) or _NOTE_HEADING_RE.match(after)
                    or _TABLE_CAPTION_RE.match(after))

    def emit_article(name_text: str) -> None:
        nonlocal article_pending, article
        label = article_pending
        art_m = re.match(r"(?:ARTICLE|Part)\s+([\w\-]+)", label, re.IGNORECASE)
        article = {
            "number": art_m.group(1) if art_m else label,
            "label": label,
            "name": name_text,
            "full": f"{label} - {name_text}" if name_text else label,
        }
        out["articles"].append(article)
        article_pending = None

    def flush() -> None:
        nonlocal sec
        if sec is not None:
            out["sections"].append(sec)
        sec = None
        caption.clear()

    def start_section(number: str, range_end: Optional[str], header_line: str, heading: str) -> None:
        nonlocal sec, br_since_piece
        if (sec is not None and sec["number"] == number and not range_end and not sec["range_end"]
                and not sec["body"] and not sec["history"] and not sec["notes"]):
            # The site sometimes repeats the header ("SECTION 12-35-40. Heading", then
            # "Section 12-35-40." before the body): same section, the rest is body.
            sec["got_heading"] = True
            if heading:
                add_body(heading)
            return
        flush()
        sec = {
            "number": number,
            "range_end": range_end,
            "header_line": header_line,
            "heading": heading,
            "got_heading": bool(heading),
            "article": dict(article) if article else None,
            "body": [],
            "history": "",
            "extra_history": [],
            "notes": [],
            "in_notes": False,
        }
        br_since_piece = True

    def add_body(text: str) -> None:
        nonlocal br_since_piece
        if sec["body"] and not br_since_piece:
            sec["body"][-1] = f"{sec['body'][-1]} {text}"
        else:
            sec["body"].append(text)
        br_since_piece = False

    for i, elem in enumerate(nodes):
        if isinstance(elem, Comment):
            continue

        # ----- NavigableString -----
        if isinstance(elem, NavigableString):
            text = _clean_text(str(elem))
            if not text:
                continue

            if text == f"TITLE {title_number}".upper():
                # Page footer ("TITLE 36" / "COMMERCIAL CODE"): chapter notes, not a body.
                flush()
                out["notes"].append(text)
                continue
            hm = _HEADER_RE.match(text)
            if hm and hm.group(1).lower().startswith(plain_prefix):
                start_section(hm.group(1), hm.group(2), text, hm.group(3) or "")
                continue
            if plain_layout and _PART_RE.match(text):
                flush()
                article_pending = text
                continue
            if _PART_LINE_RE.match(text) and is_part_heading(i):
                flush()
                if chapter_is_article and _PART_RE.match(text):
                    article_pending = text
                    continue

            if sec is None:
                # Article name delivered as a string after the ARTICLE label.
                if article_pending is not None:
                    emit_article(text)
                    continue
                out["notes"].append(text)
                caption.append(text)
                continue

            # Inside a section: first non-empty string is the heading (bold layout).
            if not sec["got_heading"]:
                sec["heading"] = text
                sec["got_heading"] = True
                continue

            # HISTORY line ends the body; what follows is editorial notes.
            if text.upper().startswith("HISTORY:"):
                if not sec["history"]:
                    sec["history"] = text
                    sec["in_notes"] = True
                    continue
                sec["extra_history"].append(text)
                if sec["range_end"]:
                    continue
            elif not sec["in_notes"] and _NOTE_HEADING_RE.match(text):
                sec["in_notes"] = True
            if sec["in_notes"]:
                sec["notes"].append(text)
                continue

            add_body(text)
            continue

        # ----- Tag -----
        if not isinstance(elem, Tag):
            continue

        tag_name = elem.name
        text = _clean_text(elem.get_text())

        if tag_name == "br":
            br_since_piece = True
            continue

        if tag_name == "table":
            rows = _table_rows(elem)
            if sec is not None:
                lines = [" | ".join(r) for r in rows]
                (sec["notes"] if sec["in_notes"] else sec["body"]).extend(lines)
                br_since_piece = True
                continue
            if rows and len(rows[0]) >= 2 and re.match(r"former", rows[0][0], re.IGNORECASE):
                out["conversion_tables"].append({
                    "caption": "\n".join(caption),
                    "article": article["full"] if article else None,
                    "rows": [{"former_section": r[0], "new_section": r[1]} for r in rows[1:] if len(r) >= 2],
                })
            else:
                out["notes"].extend(" | ".join(r) for r in rows)
            continue

        is_bold = _is_bold(elem)

        # Bold span/strong/b -- section header (or article-name follower).
        if tag_name in ("span", "strong", "b") and is_bold:
            if article_pending is not None and not re.match(r"SECTION\s+", text, re.IGNORECASE):
                emit_article(text)
                continue

            hm = _HEADER_RE.match(text)
            lm = None if hm else _LEGACY_HEADER_RE.match(text)
            if hm:
                start_section(hm.group(1), hm.group(2), text, hm.group(3) or "")
            elif lm:
                start_section(lm.group(1), None, text, "")
            else:
                flush()
            continue

        # <div> -- article label, article name, or chapter header
        if tag_name == "div":
            text_upper = text.upper()

            # A bold centered div is the "Title N - ..." header at the top. Skip.
            if is_bold and not re.match(r"^ARTICLE\s+[\w\-]+$", text_upper):
                if article_pending is not None and text:
                    emit_article(text)
                continue

            if (text_upper == f"ARTICLE {chapter_number}".upper() and not out["label"]
                    and not out["articles"] and not out["sections"] and sec is None
                    and article_pending is None):
                # No "CHAPTER N" came first, so this is the page's own header (Title 62).
                out["label"] = text
                chapter_is_article = True
                after_chapter_div = True
                continue

            if re.match(r"^ARTICLE\s+[\w\-]+$", text_upper):
                flush()
                if article_pending is not None:
                    emit_article("")
                article_pending = text
                continue

            if article_pending is not None and text:
                emit_article(text)
                continue

            if text_upper.startswith("CHAPTER"):
                out["label"] = text
                after_chapter_div = True
                continue

            # The div after "CHAPTER N" is the chapter heading.
            if after_chapter_div and not out["heading"]:
                out["heading"] = text
            after_chapter_div = False
            continue

    flush()
    if article_pending is not None:
        emit_article("")
    return out


def chapter_entries(parsed: dict) -> list:
    """Turn parsed sections into one entry per section and version, with status.

    A "SECTIONS A to B. Repealed." stub becomes one entry per section when its
    HISTORY lines name each former section from A to B; otherwise one entry
    numbered "A to B".
    """
    entries: list = []
    for s in parsed["sections"]:
        body = "\n".join(s["body"])
        status, status_text, status_check = section_status(s["heading"], body)
        if s["range_end"]:
            status_text = s["header_line"]
        base = {
            "number": s["number"],
            "header_line": s["header_line"],
            "heading": s["heading"],
            "article": s["article"],
            "body": body if status == "current_as_published" else "",
            "history": s["history"],
            "notes": "\n".join(s["notes"]),
            "status": status,
            "status_text": status_text,
            "status_check": status_check,
        }
        if not s["range_end"]:
            entries.append(base)
            continue
        lines = [s["history"]] + s["extra_history"] if s["history"] else list(s["extra_history"])
        # Members are named in "HISTORY: Former 11-9-230, titled ..." lines or in
        # Editor's Note lines "Former SECTION 50-13-100 was entitled ...".
        members: dict = {}
        for line in lines:
            fm = re.match(rf"^HISTORY:\s*Former\s+({_SEC_NUM})\b", line, re.IGNORECASE)
            if fm:
                members.setdefault(fm.group(1), line)
        for line in s["notes"]:
            fm = re.match(rf"^Former\s+SECTION\s+({_SEC_NUM})\s+was\b", line, re.IGNORECASE)
            if fm:
                members.setdefault(fm.group(1), "")
        numbers = list(members)
        if numbers and numbers[0] == s["number"] and numbers[-1] == s["range_end"]:
            for number in numbers:
                entries.append({**base, "number": number, "history": members[number]})
        else:
            entries.append({**base, "number": f"{s['number']} to {s['range_end']}",
                            "history": "\n".join(lines)})

    counts: dict = {}
    for e in entries:
        counts[e["number"]] = counts.get(e["number"], 0) + 1
    seen: dict = {}
    for e in entries:
        seen[e["number"]] = seen.get(e["number"], 0) + 1
        e["version_index"] = seen[e["number"]]
        e["version_count"] = counts[e["number"]]
    return entries


def section_status(heading: str, body: str):
    """(status, status_text, status_check) for one section.

    With a body the section is current_as_published, whatever its heading says;
    a status word in such a heading is flagged for review. Without a body, the
    status comes from a heading that starts with a status word or carries one in
    brackets; the heading is kept verbatim as status_text.
    """
    if body.strip():
        if _STATUS_ANY_RE.search(heading):
            return "current_as_published", "", "heading_keyword_with_body"
        return "current_as_published", "", None
    m = _STATUS_START_RE.match(heading) or _STATUS_BRACKET_RE.search(heading)
    if m:
        word = m.group(1).lower()
        return _STATUS_ALIASES.get(word, word), heading, None
    return "unknown", heading, "no_body_no_status_word"


def chapter_status(heading: str, notes: list, entries: list, names: tuple = ()):
    """(status, status_text, status_check) for a chapter, from its heading, its
    other printed names (the page's "CHAPTER N [RESERVED]" label, the title-page
    row) and its notes."""
    current = sum(1 for e in entries if e["status"] == "current_as_published")
    m = None
    status_line = ""
    for name in (heading,) + tuple(names):
        m = _STATUS_BRACKET_RE.search(name) or _STATUS_TRAILING_RE.search(name)
        if m:
            status_line = name
            break
    if not m:
        for line in notes:
            m = _STATUS_BRACKET_RE.fullmatch(line)
            if m:
                status_line = line
                break
    if m:
        word = _STATUS_ALIASES.get(m.group(1).lower(), m.group(1).lower())
        if current:
            return "current_as_published", status_line, "heading_keyword_with_sections"
        return word, status_line, None
    if current:
        return "current_as_published", "", None
    return "unknown", "", ("no_sections" if not entries else "no_current_sections")


def section_record(e: dict, title_number: str, chapter_number: str, source_url: str,
                   run_id: str, scraped_at: str, currency: str) -> dict:
    """The sections.jsonl record (spec section 5) for one entry."""
    return {
        "jurisdiction": JURISDICTION,
        "code": CODE_NAME,
        "title": title_number,
        "chapter": chapter_number,
        "article": e["article"]["full"] if e["article"] else None,
        "section_number": e["number"],
        "citation": f"{CODE_NAME} § {e['number']}",
        "version_index": e["version_index"],
        "version_count": e["version_count"],
        "heading": e["heading"],
        "body": e["body"],
        "history": e["history"],
        "editorial_notes": e["notes"],
        "status": e["status"],
        "status_text": e["status_text"],
        "status_check": e["status_check"],
        "source_url": source_url,
        "run_id": run_id,
        "scraped_at": scraped_at,
        "currency_statement": currency,
        "text_sha256": hashlib.sha256(e["body"].encode("utf-8")).hexdigest(),
    }


def chapter_record(parsed: dict, entries: list, title_number: str, chapter_number: str,
                   listed_name: str, source_url: str, run_id: str, scraped_at: str,
                   currency: str) -> dict:
    """The chapters.jsonl record for one chapter page."""
    heading = parsed["heading"] or listed_name
    status, status_text, status_check = chapter_status(heading, parsed["notes"], entries,
                                                       (parsed.get("label", ""), listed_name))
    return {
        "jurisdiction": JURISDICTION,
        "code": CODE_NAME,
        "title": title_number,
        "chapter": chapter_number,
        "heading": heading,
        "listed_name": listed_name,
        "status": status,
        "status_text": status_text,
        "status_check": status_check,
        "notes": "\n".join(parsed["notes"]),
        "conversion_tables": parsed["conversion_tables"],
        "section_count": len(entries),
        "sections_by_status": _count_by(entries, "status"),
        "source_url": source_url,
        "run_id": run_id,
        "scraped_at": scraped_at,
        "currency_statement": currency,
    }


def scrape_chapter(chapter_node: Node) -> None:
    """Fetch a chapter page; emit article and section nodes (chunk sink) and
    write its section and chapter records.

    Section nodes keep their old shape for the chunk sink: non-current sections
    carry no text (so no chunks), current ones carry the body with its line
    breaks, the HISTORY line, editorial notes and version numbering.
    """
    soup = get_url_as_soup(str(chapter_node.link))
    scraped_at = _utcnow()
    content = soup.find(id="contentsection")
    title_number = str(chapter_node.top_level_title)
    chapter_number = str(chapter_node.number)
    if content is None:
        parsed = {"heading": "", "notes": [], "conversion_tables": [], "articles": [], "sections": []}
    else:
        parsed = parse_chapter(content, title_number, chapter_number)
    entries = chapter_entries(parsed)

    for art in parsed["articles"]:
        insert_node(Node(
            id=f"{chapter_node.node_id}/article={art['number']}",
            link=str(chapter_node.link),
            top_level_title=chapter_node.top_level_title,
            node_type="structure",
            level_classifier="article",
            number=art["number"],
            node_name=art["full"],
            parent=chapter_node.node_id,
            status=_check_reserved(art["full"]),
        ), TABLE_NAME, ignore_duplicate=True, debug_mode=True)

    for e in entries:
        insert_node(_section_node(e, chapter_node), TABLE_NAME, ignore_duplicate=True, debug_mode=True)

    run_id = _patch_attr("run_id", "")
    url = str(chapter_node.link)
    records = [section_record(e, title_number, chapter_number, url, run_id, scraped_at, _CURRENCY)
               for e in entries]
    chapter = chapter_record(parsed, entries, title_number, chapter_number,
                             str(chapter_node.node_name or ""), url, run_id, scraped_at, _CURRENCY)
    _sink("sections.jsonl").write(records)
    _sink("chapters.jsonl").write([chapter])
    _add_stats(records, chapter)

    if not entries and chapter["status"] in ("current_as_published", "unknown"):
        print(
            f"[scrapeSC][warn] chapter {chapter_node.node_id} produced 0 sections "
            f"(url={chapter_node.link}) -- possible layout change",
            flush=True,
        )


def _section_node(e: dict, chapter_node: Node) -> Node:
    parent = (f"{chapter_node.node_id}/article={e['article']['number']}"
              if e["article"] else chapter_node.node_id)
    current = e["status"] == "current_as_published"
    node_text: Optional[NodeText] = None
    addendum: Optional[Addendum] = None
    core_metadata: dict = {}
    if current:
        if e["body"]:
            node_text = NodeText()
            node_text.add_paragraph(text=e["body"])
        if e["history"]:
            addendum = Addendum()
            addendum.history = AddendumType(type="history", text=e["history"])
        if e["notes"]:
            core_metadata["editorial_notes"] = e["notes"]
    if e["version_count"] > 1:
        core_metadata["version_index"] = e["version_index"]
        core_metadata["version_count"] = e["version_count"]
    heading = e["heading"]
    name = e["header_line"] if e["header_line"].upper().startswith("SECTIONS") or not heading \
        else f"SECTION {e['number']}. {heading}"
    return Node(
        id=f"{parent}/section={e['number']}",
        link=str(chapter_node.link),
        top_level_title=chapter_node.top_level_title,
        node_type="content",
        level_classifier="section",
        number=e["number"],
        node_name=_clean_text(name),
        parent=parent,
        citation=f"{CODE_NAME} § {e['number']}",
        status=None if current else e["status"],
        node_text=node_text,
        addendum=addendum,
        core_metadata=core_metadata,
    )


# ---------------------------------------------------------------------------
# Record sinks and run summary (Annlex fork)
# ---------------------------------------------------------------------------

def _record_error(stage: str, **fields) -> None:
    """Add a row to the run's errors file, which the summary's ``errors`` counts."""
    try:
        from vaquill_pipeline import patch
    except Exception:
        return
    patch.record_error(stage, **fields)


def _patch_attr(name: str, default):
    try:
        from vaquill_pipeline import patch
        return getattr(patch, name)()
    except Exception:
        return default


def _run_dir() -> Path:
    d = _patch_attr("run_dir", None)
    if d is not None:
        return d
    from vaquill_pipeline.config import SETTINGS
    return SETTINGS.chunks_dir


def _sink(name: str):
    from vaquill_pipeline.jsonl_sink import JsonlSink
    with _STATS_LOCK:
        if name not in _SINKS:
            _SINKS[name] = JsonlSink(_run_dir() / name)
        return _SINKS[name]


def _count_by(items: list, key: str) -> dict:
    out: dict = {}
    for it in items:
        out[it[key]] = out.get(it[key], 0) + 1
    return out


def _add_stats(records: list, chapter: dict) -> None:
    with _STATS_LOCK:
        _STATS["sections"] += len(records)
        for r in records:
            _STATS["by_status"][r["status"]] = _STATS["by_status"].get(r["status"], 0) + 1
            if r["status_check"]:
                _STATS["status_checks"][r["status_check"]] = _STATS["status_checks"].get(r["status_check"], 0) + 1
            if r["version_count"] > 1 and r["version_index"] == 1:
                _STATS["multi_version_sections"] += 1
        _STATS["chapters"] += 1
        _TITLES["with_chapters"].add(chapter["title"])
        cs = chapter["status"]
        _STATS["chapters_by_status"][cs] = _STATS["chapters_by_status"].get(cs, 0) + 1
        if chapter["section_count"] == 0:
            _STATS["chapters_zero_sections"].append({
                "chapter": f"{chapter['title']}-{chapter['chapter']}",
                "status": cs,
                "status_text": chapter["status_text"],
                "source_url": chapter["source_url"],
            })


def _git_hash() -> dict:
    here = str(Path(__file__).resolve().parent)
    try:
        head = subprocess.run(["git", "-C", here, "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", here, "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return {"commit": head, "dirty": bool(dirty)}
    except Exception:
        return {"commit": "", "dirty": None}


def _write_run_summary(started: str) -> None:
    try:
        from vaquill_pipeline.http_client import request_counts
        requests_by_host = request_counts()
    except Exception:
        requests_by_host = {}
    with _STATS_LOCK:
        stats = json.loads(json.dumps(_STATS))
        without_chapters = sorted(_TITLES["expected"] - _TITLES["with_chapters"], key=int)
    summary = {
        "jurisdiction": JURISDICTION,
        "run_id": _patch_attr("run_id", ""),
        "started_at": started,
        "finished_at": _utcnow(),
        "chapter_filter": sorted(_chapter_filter()),
        "currency_statement": _CURRENCY,
        "titles_listed": len(_TITLES["listed"]),
        "titles_without_chapters": without_chapters,
        **stats,
        "requests_by_host": requests_by_host,
        "requests_total": sum(requests_by_host.values()),
        "errors": _patch_attr("error_count", 0),
        "fork_git": _git_hash(),
    }
    for sink in list(_SINKS.values()):
        sink.close()
    _SINKS.clear()
    path = _run_dir() / "run_summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[scrapeSC] sections={summary['sections']} chapters={summary['chapters']} "
          f"by_status={summary['by_status']} requests={requests_by_host} "
          f"errors={summary['errors']} summary={path}", flush=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _in_quotation(lines: list) -> bool:
    """True when a quotation opened in these note lines is still open after the last one.

    Quoted acts run over several lines, each opening with a quote mark and only the
    last one closing it, so a line that starts with a mark leaves the quotation open
    when its marks don't pair up. A note heading starts afresh.
    """
    is_open = False
    for line in lines:
        if _NOTE_HEADING_RE.match(line):
            is_open = False
            continue
        odd = len(re.findall(r'["\u201c\u201d]', line)) % 2 == 1
        if line[:1] in ('"', "\u201c"):
            is_open = odd
        elif odd:
            is_open = not is_open
    return is_open


def _is_bold(elem: Tag) -> bool:
    """Bold detection: explicit <strong>/<b>, CSS font-weight, or a "bold" class."""
    style = elem.get("style", "") or ""
    return (
        elem.name in ("strong", "b")
        or re.search(r"font-weight\s*:\s*bold", style, re.IGNORECASE) is not None
        or re.search(r"font-weight\s*:\s*[6-9]\d{2}", style) is not None
        or "bold" in " ".join(elem.get("class", [])).lower()
    )


def _table_rows(table: Tag) -> list:
    rows = []
    for tr in table.find_all("tr"):
        cells = [_clean_text(td.get_text(" ")) for td in tr.find_all(["th", "td"])]
        if any(cells):
            rows.append(cells)
    return rows


def _utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _check_reserved(text: str) -> Optional[str]:
    upper = text.upper()
    for kw in RESERVED_KEYWORDS:
        if kw in upper:
            return "reserved"
    return None


def _clean_text(raw: str) -> str:
    text = raw.replace("\xa0", " ").replace(" ", " ").replace(" ", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


if __name__ == "__main__":
    main()
