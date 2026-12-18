#!/usr/bin/env python3
"""Ingest New Jersey Rules of Court into statutes_us.

corpus_type='state_rules', document_type='court_rule', act_id prefix
'SRULES_NJ_'. Same record shape as the other court-rules ingests; reconcile
stays act_id-scoped and never touches NJ statutes/constitution (state='nj').

Source, and why this fork does not fetch it
-------------------------------------------
The NJ Judiciary (njcourts.gov) publishes each Rule chapter as a text-layered
PDF at a stable path:

    https://www.njcourts.gov/sites/default/files/r{part}-{chapter}.pdf
    (fallback root) https://www.njcourts.gov/attorneys/assets/rules/r{part}-{chapter}.pdf

The whole site sits behind an Imperva/Incapsula WAF with a JavaScript
challenge, so a plain fetch gets a ~940-byte 403 block page, not the PDF.
Upstream tried to get past it with TLS impersonation, a challenge-clearing
headless browser and paid scraping/crawling services. This fork removes those
paths, so NJ court rules are not supported here and main() exits with a
message. The PDF parse and record-shape helpers below are kept for when NJ is
decided separately.

Structure: 8 Parts (I General, II Appellate, III Criminal, IV Civil, V Family,
VI Tax, VII Municipal, VIII Special Civil). Each chapter PDF holds multiple
numbered sections. Citation form: R. {part}:{chapter}-{section} (e.g. R. 4:5-1 =
Part IV, chapter 5, section 1). The PDF filename encodes only part+chapter.

The NJ Rules of Evidence (N.J.R.E.) are a distinct body (cited N.J.R.E. 401),
not part of R. Parts I-VIII; ingest them separately if wanted, not here.

Dependencies for the parse helpers: pymupdf/fitz.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]

# Part number -> name.
PART_NAMES = {
    "1": "Rules of General Application",
    "2": "Rules Governing Appellate Practice",
    "3": "Rules Governing Criminal Practice",
    "4": "Rules Governing Civil Practice in the Superior Court, Tax Court and Surrogate's Courts",
    "5": "Rules Governing Practice in the Chancery Division, Family Part",
    "6": "Rules Governing Practice in the Tax Court",
    "7": "Rules Governing Practice in the Municipal Courts",
    "8": "Rules Governing Practice in the Special Civil Part",
}


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _point_id(act_id: str, chunk_idx: int, text: str) -> str:
    seed = f"{act_id}::{chunk_idx}::{_sha1(text)[:12]}"
    return str(UUID(hashlib.md5(seed.encode()).hexdigest()))


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


# ---------------------------------------------------------------------------
# PDF parse -> sections (split on {part}:{chapter}-{section} headers)
# ---------------------------------------------------------------------------
@dataclass
class Rule:
    part: str
    chapter: str
    section: str        # e.g. "1", "5", "1A"
    part_name: str
    section_title: str
    raw_text: str
    source_url: str


def _pdf_text(pdf_bytes: bytes) -> str:
    import fitz  # PyMuPDF (leak-free; pdfplumber leaks across recurring refreshes)

    parts: list[str] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            t = page.get_text("text") or ""
            if t.strip():
                parts.append(t)
    return re.sub(r"[ \t]+", " ", "\n".join(parts))


def _parse_text(part: str, chapter: str, text: str, source_url: str) -> list[Rule]:
    # Section headers within a chapter file: "4:5-1." possibly with a trailing
    # title, e.g. "4:5-1. General Requirements for Pleadings".
    hdr = re.compile(
        rf"(?m)^\s*{re.escape(part)}:{re.escape(chapter)}-(\d+[A-Za-z]?)\.?\s*(.*?)\s*$"
    )
    matches = list(hdr.finditer(text))
    if not matches:
        return []
    rules: list[Rule] = []
    for i, m in enumerate(matches):
        sec = m.group(1)
        title = m.group(2).strip().rstrip(".")
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if len(body) < 60:
            continue
        rules.append(Rule(
            part=part, chapter=chapter, section=sec,
            part_name=PART_NAMES.get(part, f"Part {part}"),
            section_title=title or f"Rule {part}:{chapter}-{sec}",
            raw_text=(f"Rule {part}:{chapter}-{sec}. {title}\n\n{body}" if title else body),
            source_url=source_url,
        ))
    # dedupe by section keeping longest body (drops any ToC echo)
    best: dict[str, Rule] = {}
    for r in rules:
        cur = best.get(r.section)
        if cur is None or len(r.raw_text) > len(cur.raw_text):
            best[r.section] = r
    return list(best.values())


def parse_chapter_pdf(part: str, chapter: str, pdf_bytes: bytes, source_url: str) -> list[Rule]:
    return _parse_text(part, chapter, _pdf_text(pdf_bytes), source_url)


# ---------------------------------------------------------------------------
# Record shape (mirrors the other court-rules ingests)
# ---------------------------------------------------------------------------
def _to_chunk_record(rule: Rule) -> dict:
    act_id = f"SRULES_NJ_P{rule.part}_C{_safe(rule.chapter)}_S{_safe(rule.section)}"
    title_label = "New Jersey Rules of Court"
    citation = f"R. {rule.part}:{rule.chapter}-{rule.section}"
    text_for_embedding = (
        f"{title_label} | {rule.part_name} | {citation}\n"
        f"{rule.section_title}\n\n{rule.raw_text}"
    )
    md = {
        "act_id": act_id,
        "corpus_type": "state_rules",
        "category": "state_rules",
        "document_type": "court_rule",
        "jurisdiction": "US",
        "country_code": "US",
        "state": "nj",
        "title_name": title_label,
        "title": title_label,
        "title_code": "nj_court_rules",
        "top_level_title": "rules-nj",
        "level_classifier": "rule",
        "chapter": f"{rule.part}:{rule.chapter}",
        "chapter_name": f"Part {rule.part}. {rule.part_name}",
        "subchapter": None,
        "subchapter_name": rule.part_name,
        "section_number": f"{rule.part}:{rule.chapter}-{rule.section}",
        "section_title": f"{citation} {rule.section_title}",
        "citation": citation,
        "citation_short": citation,
        "display_label": citation,
        "display_title": rule.section_title,
        "display_path": f"{title_label} / Part {rule.part} / {citation}",
        "breadcrumb": [title_label, f"Part {rule.part}. {rule.part_name}", citation],
        "sort_key": act_id,
        "act_status": "in_force",
        "renumbered_to": "",
        "transferred_to": "",
        "year": None,
        "word_count": len(rule.raw_text.split()),
        "subsection_count": 0,
        "subsection_letters": [],
        "numbered_paragraph_count": 0,
        "amendments_count": 0,
        "amendment_years": [],
        "last_amended_year": None,
        "cross_references_count": 0,
        "cross_references_usc": [],
        "cross_references_cfr": [],
        "public_laws_count": 0,
        "public_laws_referenced": [],
        "source_url": rule.source_url,
        "parent_id": None,
        "raw_node_id": act_id,
        "full_text_sha1": _sha1(rule.raw_text),
    }
    return {
        "point_id": _point_id(act_id, 0, rule.raw_text),
        "text_for_embedding": text_for_embedding,
        "raw_text": rule.raw_text,
        "metadata": md,
    }


def _write_jsonl(path: Path, rules: list[Rule]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    records: dict[str, dict] = {}
    for r in rules:
        rec = _to_chunk_record(r)
        records[rec["metadata"]["act_id"]] = rec
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records.values():
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return len(records)


def main() -> int:
    print(
        "NJ court rules are not supported in this fork: njcourts.gov serves the rule "
        "PDFs only past an Incapsula challenge, and this fork does not use "
        "impersonation, challenge-solving browsers or paid scraping services.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
