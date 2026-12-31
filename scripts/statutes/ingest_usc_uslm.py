#!/usr/bin/env python3
"""U.S. Code, Titles 1-54, from the Law Revision Counsel's USLM XML.

    export ANNLEX_USER_AGENT='...'
    python scripts/statutes/ingest_usc_uslm.py fetch --raw-root DIR
    python scripts/statutes/ingest_usc_uslm.py parse --raw DIR/<release> --run-dir RUN

``fetch`` makes two requests to uscode.house.gov and saves the download page and
the all-titles zip under DIR/<release>/. ``parse`` makes none: it copies those
files into RUN/raw/, then writes RUN/sections.jsonl, chapters.jsonl and
run_summary.json. RUN must not exist, so a parser fix means a parse into a new
folder. Title appendices are skipped and listed in the summary.

A title that fails to parse is recorded under ``errors``, the summary says
``complete: false``, and the exit code is 1.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from usc_uslm import fetch as usc_fetch  # noqa: E402
from usc_uslm import parse as usc_parse  # noqa: E402

TITLES = [str(n) for n in range(1, 55)]


def _git_hash() -> dict:
    here = str(Path(__file__).resolve().parent)

    def git(*args):
        return subprocess.run(["git", "-C", here, *args], capture_output=True, text=True, timeout=10).stdout.strip()

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def _parse_one(job: tuple) -> dict:
    zip_path, name, common = job
    try:
        data = zipfile.ZipFile(zip_path).read(name)
        parsed = usc_parse.parse_title(usc_parse.load(data), common)
    except Exception as e:  # noqa: BLE001 - one bad title must not hide the others
        return {"file": name, "error": f"{type(e).__name__}: {e}"}
    return {"file": name, "raw_bytes": len(data), "raw_chars": len(data.decode("utf-8")), **parsed}


def _title_stats(result: dict) -> dict:
    recs = result["sections"]
    multi = [r for r in recs if r["covers"][0][0] != r["covers"][-1][1]]
    chars = {f: sum(len(r[f]) for r in recs) for f in ("heading", "body", "history", "editorial_notes")}
    return {
        "file": result["file"],
        "positive_law": result["positive_law"],
        "sections": len(recs),
        "by_status": dict(Counter(r["status"] for r in recs)),
        "range_records": sum(1 for r in multi if r["range_start"]),
        "list_records": sum(1 for r in multi if not r["range_start"]),
        "repeated_numbers": sorted({r["section_number"] for r in recs if r["version_count"] > 1}),
        "sections_without_chapter": [r["section_number"] for r in recs if r["chapter"] is None],
        "chapters": len(result["chapters"]),
        "chars": {"raw_xml": result["raw_chars"], **chars, "parsed_total": sum(chars.values())},
    }


def parse_run(raw: Path, run_dir: Path, workers: int) -> int:
    started = usc_fetch.utcnow()
    meta = json.loads((raw / "fetch.json").read_text(encoding="utf-8"))
    run_dir.mkdir(parents=True)  # refuses an existing run folder
    saved = run_dir / "raw"
    saved.mkdir()
    for name in (usc_fetch.ZIP_NAME, usc_fetch.PAGE_NAME, "fetch.json"):
        shutil.copy2(raw / name, saved / name)
    zip_path = saved / usc_fetch.ZIP_NAME
    if hashlib.sha256(zip_path.read_bytes()).hexdigest() != meta["zip_sha256"]:
        raise SystemExit("the saved zip does not match the sha256 recorded when it was fetched")

    names = zipfile.ZipFile(zip_path).namelist()
    title_files, appendices, other = {}, [], []
    for name in names:
        m = re.fullmatch(r"usc(\d\d)([aA]?)\.xml", name)
        if not m:
            other.append(name)
        elif m.group(2):
            appendices.append(name)
        else:
            title_files[str(int(m.group(1)))] = name

    common = {"run_id": started.replace("-", "").replace(":", "").rstrip("Z") + "-us-" + os.urandom(3).hex(),
              "scraped_at": meta["fetched_at"], "currency_statement": meta["currency_statement"]}
    # Largest first, so the pool finishes together.
    sizes = {i.filename: i.file_size for i in zipfile.ZipFile(zip_path).infolist()}
    jobs = [(str(zip_path), n, common) for n in sorted(title_files.values(), key=lambda n: -sizes[n])]
    with Pool(workers) as pool:
        results = {r["file"]: r for r in pool.imap_unordered(_parse_one, jobs, chunksize=1)}

    titles, errors, statuses, checks = {}, [], Counter(), Counter()
    zero_chapters, chapter_statuses = [], Counter()
    with (run_dir / "sections.jsonl").open("w", encoding="utf-8") as sec_out, \
            (run_dir / "chapters.jsonl").open("w", encoding="utf-8") as chap_out:
        for title in TITLES:
            result = results.get(title_files.get(title, ""))
            if result is None:
                continue
            if "error" in result:
                errors.append({"title": title, "file": result["file"], "error": result["error"]})
                continue
            for rec in result["sections"]:
                sec_out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                statuses[rec["status"]] += 1
                if rec["status_check"]:
                    checks[rec["status_check"]] += 1
            for rec in result["chapters"]:
                chap_out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                chapter_statuses[rec["status"]] += 1
                if not rec["section_count"]:
                    zero_chapters.append({k: rec[k] for k in ("title", "chapter", "status", "status_text", "source_url")})
            titles[title] = _title_stats(result)

    no_file = {}
    for t in TITLES:
        if t not in title_files:
            no_file[t] = meta["titles"].get(t, {}).get("name", "")
            if "reserved" not in no_file[t].lower():
                errors.append({"title": t, "file": None, "error": "no file in the zip, and not listed as reserved"})
    page_positive = sorted((t for t, v in meta["titles"].items() if v["positive_law"]), key=int)
    summary = {
        "jurisdiction": usc_parse.JURISDICTION,
        "code": usc_parse.CODE_NAME,
        "run_id": common["run_id"],
        "started_at": started,
        "finished_at": usc_fetch.utcnow(),
        "complete": not errors,
        "release_point": meta["release"],
        "currency_statement": meta["currency_statement"],
        "source_zip": {"url": meta["zip_url"], "sha256": meta["zip_sha256"], "bytes": meta["zip_bytes"],
                       "fetched_at": meta["fetched_at"]},
        "sections": sum(t["sections"] for t in titles.values()),
        "by_status": dict(statuses),
        "status_checks": dict(checks),
        "multi_version_sections": sum(len(t["repeated_numbers"]) for t in titles.values()),
        "range_records": sum(t["range_records"] for t in titles.values()),
        "list_records": sum(t["list_records"] for t in titles.values()),
        "chapters": sum(t["chapters"] for t in titles.values()),
        "chapters_by_status": dict(chapter_statuses),
        "chapters_zero_sections": zero_chapters,
        "positive_law_titles": page_positive,
        "positive_law_mismatches": [t for t, v in titles.items() if v["positive_law"] != (t in page_positive)],
        "titles_without_file": no_file,
        "appendices_skipped": sorted(appendices),
        "other_files_skipped": sorted(other),
        "chars": {k: sum(t["chars"][k] for t in titles.values()) for k in
                  ("raw_xml", "heading", "body", "history", "editorial_notes", "parsed_total")},
        "titles": titles,
        "requests_by_host": meta["requests_by_host"],
        "requests_total": sum(meta["requests_by_host"].values()),
        "errors": errors,
        "fork_git": _git_hash(),
    }
    (run_dir / "run_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"sections={summary['sections']} chapters={summary['chapters']} by_status={summary['by_status']} "
          f"errors={len(errors)} run_dir={run_dir}")
    return 1 if errors else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="download the current release point (two requests)")
    f.add_argument("--raw-root", type=Path, required=True)
    p = sub.add_parser("parse", help="write a run from a fetched release (no requests)")
    p.add_argument("--raw", type=Path, required=True)
    p.add_argument("--run-dir", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    if args.command == "fetch":
        print(usc_fetch.fetch(args.raw_root))
        return 0
    return parse_run(args.raw, args.run_dir, args.workers)


if __name__ == "__main__":
    sys.exit(main())
