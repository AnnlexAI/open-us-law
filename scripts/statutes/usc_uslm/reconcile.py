#!/usr/bin/env python3
"""Reconcile a U.S. Code run against its own saved zip, without the adapter's parser.

    python scripts/statutes/usc_uslm/reconcile.py RUN_DIR [--out FILE.json]

Reads the XML with a streaming expat pass and checks, title by title:
1. sections: Code sections in the XML = records in the run;
2. contents: every section listed in the title's tables of contents has a record,
   alone or inside a range;
3. text: every character of a section's text is in its record, and body text is
   not mixed with notes (compared as character counts, whitespace ignored);
4. text_elsewhere: exactly the sections with that status, or left "unknown" for
   review, have no status and no text in the XML.
Exit code 0 when 1, 3 and 4 hold and 2 has no exceptions, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from multiprocessing import Pool
from pathlib import Path
from xml.parsers import expat

QUOTED = {"note", "notes", "quotedContent", "section"}


def sort_key(number: str) -> list:
    """Code order: 1, 1a, 1a-1, 1b ... 1z, 1aa; numbers and letter runs compared part by part."""
    return [(1, int(p), "") if p.isdigit() else (2, len(p), p)
            for p in re.findall(r"\d+|[A-Za-z]+", number)]


def _bag(text: str) -> Counter:
    return Counter("".join(text.split()))


class _Scan:
    def __init__(self):
        self.stack = []          # local names
        self.sections = []       # {"id", "status", "body", "all"}
        self.toc_items = []      # {"refs", "text", "role"}
        self.current = None
        self.depth = 0           # stack depth of the current section
        self.mute = None         # depth of a footnote marker being skipped
        self.toc_role = None
        self.item = None

    def start(self, tag, attrs):
        name = tag.rsplit(":", 1)[-1]
        if name == "section" and not QUOTED & set(self.stack):
            self.current = {"id": attrs.get("identifier", ""), "status": attrs.get("status"), "body": [], "all": []}
            self.sections.append(self.current)
            self.depth = len(self.stack) + 1
        elif name == "toc" and not QUOTED & set(self.stack):
            self.toc_role = attrs.get("role") or "none"
        elif name == "tocItem" and self.toc_role:
            self.item = {"refs": [], "text": [], "columns": [], "role": self.toc_role}
            self.toc_items.append(self.item)
        elif name == "column" and self.item is not None:
            self.item["columns"].append([])
        elif name == "ref" and self.item is not None and attrs.get("class") != "footnoteRef" and "note" not in self.stack:
            self.item["refs"].append(attrs.get("href", ""))
        if name == "ref" and attrs.get("class") == "footnoteRef" and self.mute is None:
            self.mute = len(self.stack)
        self.stack.append(name)

    def end(self, tag):
        name = self.stack.pop()
        if self.mute == len(self.stack):
            self.mute = None
        if self.current is not None and len(self.stack) < self.depth:
            self.current = None
        if name == "toc" and not QUOTED & set(self.stack):
            self.toc_role = None
        elif name == "tocItem":
            self.item = None

    def text(self, data):
        if self.item is not None and self.mute is None and "note" not in self.stack:
            self.item["text"].append(data)
            if self.item["columns"]:
                self.item["columns"][-1].append(data)
        if self.current is None or self.mute is not None:
            return
        inside = self.stack[self.depth:]
        if inside and inside[0] == "num" and "note" not in inside:
            return  # the section's own number is kept in section_number
        self.current["all"].append(data)
        if inside and inside[0] not in ("num", "heading", "sourceCredit", "notes", "note") and not (
                {"note", "notes"} & set(inside)):
            self.current["body"].append(data)


def scan(data: bytes) -> _Scan:
    s = _Scan()
    p = expat.ParserCreate()
    p.buffer_text = True
    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = s.start, s.end, s.text
    p.Parse(data, True)
    return s


NUMBER = r"\d+[A-Za-z]*(?:\u2013[0-9A-Za-z]+)*"


def _toc_numbers(item: dict, title: str) -> tuple:
    """([(first, last), ...], [broken links]) for one contents entry.

    Read from the links and from the printed number column (the first column, or
    the last one in a three-column table of chapters). Entries with no link to a
    section (chapters, parts, subtitles) give nothing.
    """
    linked, broken = [], []
    for href in item["refs"]:
        m = re.fullmatch(rf"/us/usc/t{title}/s(\d[^/]*)", href)
        if m:
            first, _, last = m.group(1).partition("...")
            good = all(re.fullmatch(NUMBER, n) for n in (first, last or first))
            (linked if good else broken).append((first, last or first))
    if not linked and not broken:
        return [], []
    column = "".join(item["columns"][-1 if item["role"] == "threeColumnTOC" else 0]) if item["columns"] else ""
    printed = [(m.group(1), m.group(2) or m.group(1))
               for m in re.finditer(rf"({NUMBER})(?:\s+to\s+({NUMBER}))?", column)]
    return sorted(set(linked + printed)), [b[0] for b in broken]


def reconcile_title(job: tuple) -> dict:
    zip_path, name, title, lines = job
    records = [json.loads(line) for line in lines]
    s = scan(zipfile.ZipFile(zip_path).read(name))
    out = {"title": title, "xml_sections": len(s.sections), "records": len(records),
           "ids_match": [x["id"] for x in s.sections] == [r["source_identifier"] for r in records],
           "text_mismatches": [], "no_text_mismatches": [], "no_text_for_review": [], "toc_exceptions": [], "toc_broken_links": [], "toc_no_link": []}

    # Characters the adapter adds: cell separators, the "Footnotes" line, image placeholders.
    allowed = set("|Footnotes[image]")
    for x, r in zip(s.sections, records):
        want, got = _bag("".join(x["all"])), _bag(r["heading"] + r["body"] + r["history"] + r["editorial_notes"])
        lost, added = want - got, {c for c in got - want if c not in allowed}
        body_want, body_got = _bag("".join(x["body"])), _bag(r["body"])
        no_text = x["status"] is None and not body_want
        if no_text and r["status"] == "unknown":
            out["no_text_for_review"].append(r["section_number"])
        elif no_text != (r["status"] == "text_elsewhere"):
            out["no_text_mismatches"].append(r["section_number"])
        moved = r["status_check"] == "status_with_content" and not r["body"]
        body_lost = {} if moved else body_want - body_got
        body_added = {c for c in body_got - body_want if c not in allowed}
        if lost or added or body_lost or body_added:
            out["text_mismatches"].append([r["section_number"], dict(lost), sorted(added), dict(body_lost), sorted(body_added)])

    exact, ranges = set(), []
    for r in records:
        for first, last in r["covers"]:
            exact |= {first, last}
            if first != last:
                ranges.append((sort_key(first), sort_key(last)))

    def has_record(number: str) -> bool:
        key = sort_key(number)
        return number in exact or any(a <= key <= b for a, b in ranges)

    listed, listed_ranges = set(), []
    for item in s.toc_items:
        text = " ".join("".join(item["text"]).split())
        if not item["refs"]:
            out["toc_no_link"].append(text)
        spans, broken = _toc_numbers(item, title)
        out["toc_broken_links"] += [[b, text] for b in broken]
        missing = set()
        for first, last in spans:
            listed |= {first, last}
            if first != last:
                listed_ranges.append((sort_key(first), sort_key(last)))
            missing |= {n for n in (first, last) if not has_record(n)}
        if missing:
            out["toc_exceptions"].append([sorted(missing), item["role"], text])
    out["toc_entries"] = len(s.toc_items)
    out["toc_section_numbers"] = len(listed)
    out["not_in_toc"] = [
        [r["section_number"], r["status"]] for r in records
        if not any(n in listed or any(a <= sort_key(n) <= b for a, b in listed_ranges)
                   for pair in r["covers"] for n in pair)]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--out", type=Path, help="write the full result as JSON (outside the run folder)")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    summary = json.loads((args.run_dir / "run_summary.json").read_text(encoding="utf-8"))
    lines = defaultdict(list)
    with (args.run_dir / "sections.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            lines[re.search(r'"title": "(\d+)"', line).group(1)].append(line)
    zip_path = args.run_dir / "raw" / "uslm_all_titles.zip"
    sizes = {i.filename: i.file_size for i in zipfile.ZipFile(zip_path).infolist()}
    files = {str(int(m.group(1))): n for n in sizes if (m := re.fullmatch(r"usc(\d\d)\.xml", n))}
    jobs = [(str(zip_path), n, t, lines[t]) for t, n in sorted(files.items(), key=lambda x: -sizes[x[1]])]
    with Pool(args.workers) as pool:
        results = sorted(pool.imap_unordered(reconcile_title, jobs, chunksize=1), key=lambda r: int(r["title"]))

    ok = True
    print("title  xml  records  toc_numbers  toc_exceptions  toc_no_link  not_in_toc  text_mismatches")
    for r in results:
        same = r["xml_sections"] == r["records"] == summary["titles"][r["title"]]["sections"] and r["ids_match"]
        ok &= same and not r["toc_exceptions"] and not r["text_mismatches"] and not r["no_text_mismatches"]
        print(f"{r['title']:>5} {r['xml_sections']:>5} {r['records']:>7} {r['toc_section_numbers']:>9} "
              f"{len(r['toc_exceptions']):>9} {len(r['toc_no_link']):>9} {len(r['not_in_toc']):>9} "
              f"{len(r['text_mismatches']):>9}{'' if same else '  COUNT MISMATCH'}")
    print(f"total xml={sum(r['xml_sections'] for r in results)} records={sum(r['records'] for r in results)}")
    for key in ("no_text_mismatches", "no_text_for_review"):
        print(f"{key}: {[(r['title'], n) for r in results for n in r[key]]}")
    if args.out:
        args.out.write_text(json.dumps(results, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print("reconcile: " + ("OK" if ok else "EXCEPTIONS"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
