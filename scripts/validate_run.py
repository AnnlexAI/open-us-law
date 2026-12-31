#!/usr/bin/env python3
"""Check a run folder against the section record contract, for any source.

    python scripts/validate_run.py RUN_DIR

Reads sections.jsonl, chapters.jsonl and run_summary.json and checks: required
fields and their types, status words, unique (section, version) within a title,
versions numbered 1..version_count, no current section with an empty body, no
text_elsewhere section with a body or without a display_note for readers,
text_sha256 of the body, line and status counts equal to the summary, and no
title listed by the source without chapters (skipped, and said so, when the
summary has no titles_without_chapters).
Read only. Exit code 0 when everything passes, 1 otherwise.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

STATUSES = {"current_as_published", "repealed", "reserved", "renumbered", "transferred",
            "expired", "omitted", "text_elsewhere", "unknown"}
# field -> (allowed types, may be empty)
SECTION_FIELDS = {
    "jurisdiction": (str, False), "code": (str, False), "title": (str, False),
    "chapter": ((str, type(None)), False), "article": ((str, type(None)), False),
    "section_number": (str, False), "version_index": (int, False), "version_count": (int, False),
    "heading": (str, True), "body": (str, True), "history": (str, True), "editorial_notes": (str, True),
    "status": (str, False), "status_text": (str, True), "source_url": (str, False),
    "run_id": (str, False), "scraped_at": (str, False), "currency_statement": (str, False),
    "text_sha256": (str, False),
}
CHAPTER_FIELDS = {
    "jurisdiction": (str, False), "code": (str, False), "title": (str, False), "chapter": (str, False),
    "heading": (str, True), "status": (str, False), "status_text": (str, True), "notes": (str, True),
    "section_count": (int, False), "source_url": (str, False), "run_id": (str, False),
    "scraped_at": (str, False), "currency_statement": (str, False),
}
MAX_EXAMPLES = 10


class Failures:
    def __init__(self):
        self.count = Counter()
        self.examples = defaultdict(list)

    def add(self, check: str, detail: str) -> None:
        self.count[check] += 1
        if len(self.examples[check]) < MAX_EXAMPLES:
            self.examples[check].append(detail)


def _records(path: Path, fields: dict, fail: Failures):
    """Yield (line number, record), checking JSON and required fields."""
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            where = f"{path.name}:{n}"
            try:
                rec = json.loads(line)
            except ValueError as e:
                fail.add("valid JSON", f"{where} {e}")
                yield n, None
                continue
            bad = False
            for name, (types, may_be_empty) in fields.items():
                if name not in rec:
                    fail.add("required fields", f"{where} missing {name}")
                    bad = True
                elif not isinstance(rec[name], types) or isinstance(rec[name], bool):
                    fail.add("field types", f"{where} {name} is {type(rec[name]).__name__}")
                    bad = True
                elif rec[name] == "" and not may_be_empty:
                    fail.add("required fields", f"{where} empty {name}")
            yield n, None if bad else rec


def validate(run_dir: Path) -> tuple:
    """(Failures, counts) for one run folder."""
    fail = Failures()
    missing = [n for n in ("sections.jsonl", "chapters.jsonl", "run_summary.json") if not (run_dir / n).is_file()]
    if missing:
        fail.add("files present", ", ".join(missing))
        return fail, {}
    summary = json.loads((run_dir / "run_summary.json").read_text(encoding="utf-8"))

    lines, statuses, versions, per_chapter = 0, Counter(), defaultdict(list), Counter()
    for lines, rec in _records(run_dir / "sections.jsonl", SECTION_FIELDS, fail):
        if rec is None:
            continue
        cite = f"title {rec['title']} § {rec['section_number']}"
        statuses[rec["status"]] += 1
        versions[(rec["title"], rec["section_number"])].append((rec["version_index"], rec["version_count"]))
        per_chapter[(rec["title"], rec["chapter"])] += 1
        if rec["status"] not in STATUSES:
            fail.add("status words", f"{cite}: {rec['status']}")
        if rec["status"] == "current_as_published" and not rec["body"].strip():
            fail.add("current sections have a body", cite)
        if rec["status"] == "text_elsewhere" and rec["body"].strip():
            fail.add("text_elsewhere sections have no body", cite)
        if rec["status"] == "text_elsewhere" and not str(rec.get("display_note") or "").strip():
            fail.add("text_elsewhere says where the text is", cite)
        if rec["status"] == "unknown" and not rec["status_text"].strip():
            fail.add("unknown keeps the source text", cite)
        if hashlib.sha256(rec["body"].encode("utf-8")).hexdigest() != rec["text_sha256"]:
            fail.add("text_sha256 matches the body", cite)
        for name in ("jurisdiction", "run_id"):
            if rec[name] != summary.get(name):
                fail.add("records match the summary's run", f"{cite}: {name}={rec[name]}")
    for (title, number), seen in versions.items():
        indexes = sorted(i for i, _ in seen)
        if len(set(indexes)) != len(indexes):
            fail.add("unique (section, version)", f"title {title} § {number}: versions {indexes}")
        elif indexes != list(range(1, len(seen) + 1)) or {c for _, c in seen} != {len(seen)}:
            fail.add("versions run 1..version_count", f"title {title} § {number}: {sorted(seen)}")

    chapter_lines, chapter_statuses, chapters = 0, Counter(), Counter()
    for chapter_lines, rec in _records(run_dir / "chapters.jsonl", CHAPTER_FIELDS, fail):
        if rec is None:
            continue
        chapter_statuses[rec["status"]] += 1
        chapters[(rec["title"], rec["chapter"])] += rec["section_count"]
        if rec["status"] not in STATUSES:
            fail.add("status words", f"title {rec['title']} chapter {rec['chapter']}: {rec['status']}")
    for key, n in per_chapter.items():
        if key[1] is not None and chapters.get(key) != n:
            fail.add("chapter section_count", f"title {key[0]} chapter {key[1]}: {chapters.get(key)} listed, {n} records")

    for name, got in (("sections", lines), ("chapters", chapter_lines),
                      ("by_status", dict(statuses)), ("chapters_by_status", dict(chapter_statuses))):
        if summary.get(name) != got:
            fail.add("counts equal the summary", f"{name}: summary {summary.get(name)}, files {got}")
    if summary.get("complete") is False or summary.get("errors"):
        fail.add("run is complete", f"errors: {summary.get('errors')}")
    counts = {"sections": lines, "chapters": chapter_lines, "by_status": dict(statuses)}
    if "titles_without_chapters" not in summary:
        counts["skipped"] = "every title has chapters (no titles_without_chapters in run_summary.json)"
    else:
        for title in summary["titles_without_chapters"]:
            fail.add("every title has chapters", f"title {title}")
    return fail, counts


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    fail, counts = validate(Path(sys.argv[1]))
    skipped = counts.pop("skipped", None)
    print(f"{sys.argv[1]}: {counts}")
    if skipped:
        print(f"SKIPPED {skipped}")
    for check, n in fail.count.items():
        print(f"FAIL {check}: {n}")
        for example in fail.examples[check]:
            print(f"  {example}")
    print("validate_run: " + ("FAILED" if fail.count else "OK"))
    return 1 if fail.count else 0


if __name__ == "__main__":
    sys.exit(main())
