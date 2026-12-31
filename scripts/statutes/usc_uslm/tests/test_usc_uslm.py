"""Tests for the U.S. Code adapter and the run validator.

Run from the repository root:
    python scripts/statutes/usc_uslm/tests/test_usc_uslm.py

fixtures/uscNN.xml hold whole <section> elements copied from the OLRC XML at release
point 119-162not155 (downloaded 2026-12-30), under their own title, chapter and other
unit headings; everything else in the title is left out. U.S. Code text is a work of
the U.S. Government. download_page.html is the page as fetched that day. Nothing here
is synthetic, and no test makes a network request.
"""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parents[2])]  # scripts/statutes, scripts

import ingest_usc_uslm as ingest  # noqa: E402
import validate_run  # noqa: E402
from usc_uslm import fetch, parse, reconcile  # noqa: E402

FIXTURES = HERE / "fixtures"
COMMON = {"run_id": "test-run", "scraped_at": "2026-12-30T00:00:00Z", "currency_statement": "current through a test"}


def title(number: str) -> dict:
    return parse.parse_title(parse.load((FIXTURES / f"usc{number}.xml").read_bytes()), COMMON)


def one(number: str, section: str) -> dict:
    found = [r for r in title(number)["sections"] if r["section_number"] == section]
    assert len(found) == 1, (number, section, len(found))
    return found[0]


class Sections(unittest.TestCase):
    def test_normal_section(self):
        r = one("17", "107")
        self.assertEqual((r["title"], r["chapter"], r["status"]), ("17", "1", "current_as_published"))
        self.assertEqual(r["heading"], "Limitations on exclusive rights: Fair use")
        self.assertEqual(r["citation"], "17 U.S.C. § 107")
        lines = r["body"].split("\n")
        self.assertEqual(len(lines), 6)  # opening text, (1)-(4), closing sentence
        self.assertTrue(lines[1].startswith("(1) the purpose and character of the use"))
        self.assertTrue(r["history"].startswith("(Pub. L. 94–553, title I, § 101"))
        self.assertNotIn("Pub. L. 94–553", r["body"])
        self.assertIn("General Background of the Problem", r["editorial_notes"])

    def test_subsections_keep_their_lines_and_run_in_headings(self):
        r = title("10")["sections"][0]
        lines = r["body"].split("\n")
        self.assertTrue(lines[0].startswith("(a) Requirement.—The Secretary of Defense shall keep"))
        self.assertTrue(lines[1].startswith("(b) Notification.—In addition"))

    def test_quoted_sections_in_notes_are_not_records(self):
        source = (FIXTURES / "usc42.xml").read_text(encoding="utf-8")
        self.assertGreater(source.count("<section "), 6)
        parsed = title("42")
        self.assertEqual(len(parsed["sections"]), 6)
        r = one("42", "285e–2")
        self.assertIn("SEC", r["editorial_notes"].upper())
        self.assertEqual(r["status"], "current_as_published")

    def test_quoted_section_in_a_body_stays_in_that_body(self):
        parsed = title("25")
        self.assertEqual([r["section_number"] for r in parsed["sections"]], ["5329"])
        self.assertIn("“SECTION 1. AGREEMENT BETWEEN THE SECRETARY", parsed["sections"][0]["body"])

    def test_dashed_number(self):
        r = one("42", "2000e–11")
        self.assertEqual(r["section_number_ascii"], "2000e-11")
        self.assertEqual(r["source_identifier"], "/us/usc/t42/s2000e–11")
        self.assertEqual(r["source_url"], "https://uscode.house.gov/us/usc/t42/s2000e-11")

    def test_no_chapter(self):
        r = one("26", "9500")
        self.assertIsNone(r["chapter"])
        self.assertEqual([h["level"] for h in r["hierarchy"]], ["title", "subtitle"])

    def test_range_is_one_record(self):
        r = one("42", "247b–4b to 247b–4d")
        self.assertEqual((r["range_start"], r["range_end"]), ("247b–4b", "247b–4d"))
        self.assertEqual(r["citation"], "42 U.S.C. §§ 247b–4b to 247b–4d")

    def test_named_list_is_one_record_but_not_a_range(self):
        r = one("28", "575, 576")
        self.assertEqual(r["covers"], [["575", "575"], ["576", "576"]])
        self.assertIsNone(r["range_start"])

    def test_repeated_number_and_footnotes(self):
        rs = title("10")["sections"][:2]
        self.assertEqual([(r["section_number"], r["version_index"], r["version_count"]) for r in rs],
                         [("130g", 1, 2), ("130g", 2, 2)])
        self.assertNotEqual(rs[0]["body"], rs[1]["body"])
        self.assertIn("Footnotes\n1 Another section 130g is set out after this section.", rs[0]["editorial_notes"])
        self.assertNotIn("Another section", rs[0]["heading"] + rs[0]["body"])


class Status(unittest.TestCase):
    def check(self, number, section, status, source, text):
        r = one(number, section)
        self.assertEqual((r["status"], r["source_status"], r["body"]), (status, source, ""))
        self.assertIn(text, r["status_text"])
        return r

    def test_repealed(self):
        self.check("42", "114", "repealed", "repealed", "§ 114. Repealed.")

    def test_omitted(self):
        self.check("42", "305", "omitted", "omitted", "Omitted")

    def test_transferred(self):
        self.check("42", "1971", "transferred", "transferred", "Transferred")

    def test_renumbered(self):
        self.check("28", "575, 576", "renumbered", "renumbered", "Renumbered §§ 568, 569")

    def test_reserved(self):
        self.check("26", "1000", "reserved", "reserved", "Reserved")

    def test_vacant_is_reserved(self):
        r = self.check("38", "1136", "reserved", "vacant", "[§ 1136. Vacant]")
        self.assertEqual(r["display_note"], "The U.S. Code lists this section number as vacant.")

    def test_source_unknown_is_not_guessed_from_the_heading(self):
        self.check("10", "929a", "unknown", "unknown", "Omitted]")

    def test_live_section_whose_text_is_elsewhere(self):
        r = self.check("18", "3232", "text_elsewhere", None, "District of offense")
        self.assertEqual(r["status_check"], "no_body_no_status")
        self.assertIn("Rule 18", r["editorial_notes"])
        self.assertIn("Federal Rules of Criminal Procedure", r["display_note"])
        r = self.check("19", "1202", "text_elsewhere", None, "Harmonized Tariff Schedule")
        self.assertIn("International Trade Commission", r["display_note"])
        self.assertEqual(one("17", "107")["display_note"], "")

    def test_live_section_without_text_or_pointer_stays_unknown(self):
        root = parse.load((FIXTURES / "usc17.xml").read_bytes())
        section = root.find(".//{*}section")
        for child in list(section):
            if parse.local(child) not in ("num", "heading", "sourceCredit", "notes"):
                section.remove(child)
        r = parse.parse_title(root, COMMON)["sections"][0]
        self.assertEqual((r["status"], r["status_check"], r["display_note"]), ("unknown", "no_body_no_status", ""))

    def test_leftover_content_of_a_noncurrent_section_goes_to_notes(self):
        r = self.check("15", "81 to 134", "repealed", "repealed", "Repealed.")
        self.assertEqual(r["status_check"], "status_with_content")
        self.assertIn("82 | 1051, 1061.", r["editorial_notes"])
        self.check("10", "3651", "reserved", "reserved", "[Reserved]")

    def test_status_word_in_a_heading_does_not_change_a_live_section(self):
        root = parse.load((FIXTURES / "usc17.xml").read_bytes())
        root.find(".//{*}section/{*}heading").text = "Repealed or transferred assets"
        r = parse.parse_title(root, COMMON)["sections"][0]
        self.assertEqual(r["status"], "current_as_published")


class Fetch(unittest.TestCase):
    def test_download_page(self):
        info = fetch.read_download_page((FIXTURES / "download_page.html").read_text(encoding="utf-8"))
        self.assertEqual(info["release"], "119-162not155")
        self.assertEqual(info["currency_statement"], "current through Public Law 119-162 (December 17, 2026), "
                                                     "except for Public Law 119-155")
        self.assertEqual(len(info["titles"]), 54)
        self.assertEqual(sum(t["positive_law"] for t in info["titles"].values()), 27)


class Run(unittest.TestCase):
    """A whole run over the fixtures: parse, validate, reconcile, and failure reporting."""

    def make_raw(self, root: Path, extra=()) -> Path:
        raw = root / "raw"
        raw.mkdir()
        with zipfile.ZipFile(raw / fetch.ZIP_NAME, "w") as z:
            for f in sorted(FIXTURES.glob("usc*.xml")):
                z.write(f, f.name)
            for name, data in extra:
                z.writestr(name, data)
        (raw / fetch.PAGE_NAME).write_bytes((FIXTURES / "download_page.html").read_bytes())
        info = fetch.read_download_page((FIXTURES / "download_page.html").read_text(encoding="utf-8"))
        # Only the fixture titles are in this zip; the others are declared reserved for the test.
        have = {str(int(f.stem[3:])) for f in FIXTURES.glob("usc*.xml")} | {str(int(n[3:5])) for n, _ in extra}
        for t, v in info["titles"].items():
            if t not in have:
                v["name"] = "[Reserved]"
        data = (raw / fetch.ZIP_NAME).read_bytes()
        (raw / "fetch.json").write_text(json.dumps({
            **info, "fetched_at": "2026-12-30T00:00:00Z", "zip_bytes": len(data),
            "zip_sha256": hashlib.sha256(data).hexdigest(), "requests_by_host": {}}))
        return raw

    def test_run_validates_and_reconciles(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, run = self.make_raw(Path(tmp)), Path(tmp) / "run"
            self.assertEqual(ingest.parse_run(raw, run, 2), 0)
            fail, counts = validate_run.validate(run)
            self.assertEqual(dict(fail.examples), {})
            self.assertEqual(counts["sections"], 19)
            for name in ("usc10.xml", "usc18.xml", "usc19.xml", "usc25.xml", "usc42.xml"):
                t = str(int(name[3:5]))
                lines = [x for x in (run / "sections.jsonl").read_text().splitlines() if json.loads(x)["title"] == t]
                r = reconcile.reconcile_title((str(run / "raw" / fetch.ZIP_NAME), name, t, lines))
                self.assertEqual((r["xml_sections"], r["ids_match"], r["text_mismatches"]), (len(lines), True, []))
                self.assertEqual((r["no_text_mismatches"], r["no_text_for_review"]), ([], []))
            with self.assertRaises(FileExistsError):
                ingest.parse_run(raw, run, 1)

    def test_a_title_that_fails_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, run = self.make_raw(Path(tmp), [("usc01.xml", "<broken")]), Path(tmp) / "run"
            self.assertEqual(ingest.parse_run(raw, run, 2), 1)
            summary = json.loads((run / "run_summary.json").read_text())
            self.assertFalse(summary["complete"])
            self.assertEqual(summary["errors"][0]["title"], "1")
            self.assertEqual(summary["sections"], 19)
            self.assertIn("run is complete", validate_run.validate(run)[0].count)

    def test_validator_catches_contract_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, run = self.make_raw(Path(tmp)), Path(tmp) / "run"
            ingest.parse_run(raw, run, 2)
            path = run / "sections.jsonl"
            good = [json.loads(x) for x in path.read_text().splitlines()]
            live = next(i for i, r in enumerate(good) if r["status"] == "current_as_published")
            away = next(i for i, r in enumerate(good) if r["status"] == "text_elsewhere")

            def broken(change):
                recs = copy.deepcopy(good)
                change(recs)
                path.write_text("".join(json.dumps(r) + "\n" for r in recs))
                return set(validate_run.validate(run)[0].count)

            self.assertIn("current sections have a body", broken(lambda r: r[live].update(body="")))
            self.assertIn("text_elsewhere sections have no body", broken(lambda r: r[away].update(body="text")))
            self.assertIn("text_elsewhere says where the text is", broken(lambda r: r[away].update(display_note="")))
            self.assertIn("status words", broken(lambda r: r[live].update(status="in_force")))
            self.assertIn("required fields", broken(lambda r: r[live].pop("history")))
            self.assertIn("unique (section, version)", broken(lambda r: r.append(copy.deepcopy(r[live]))))
            self.assertIn("counts equal the summary", broken(lambda r: r.pop()))
            self.assertIn("text_sha256 matches the body", broken(lambda r: r[live].update(body="changed")))


class Reconcile(unittest.TestCase):
    def test_code_order(self):
        order = ["1", "1a", "1a–1", "1b", "1z", "1aa", "2", "10"]
        self.assertEqual(sorted(reversed(order), key=reconcile.sort_key), order)

    def test_contents_numbers(self):
        item = {"refs": ["/us/usc/t43/s315o–"], "role": "twoColumnTOC", "columns": [["315o–1."], ["Board"]]}
        self.assertEqual(reconcile._toc_numbers(item, "43"), ([("315o–1", "315o–1")], ["315o–"]))
        unit = {"refs": ["/us/usc/t10/stA"], "role": "threeColumnTOC", "columns": [["A."], ["General"], ["101"]]}
        self.assertEqual(reconcile._toc_numbers(unit, "10"), ([], []))


if __name__ == "__main__":
    unittest.main()
