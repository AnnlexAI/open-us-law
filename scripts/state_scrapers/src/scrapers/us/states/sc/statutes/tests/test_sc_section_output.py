"""Tests for the SC scraper's section and chapter records, on saved pages.

Run from scripts/state_scrapers:
    python src/scrapers/us/states/sc/statutes/tests/test_sc_section_output.py

Fixtures are excerpts of scstatehouse.gov pages fetched 2026-12-19, Title 62's on
2026-12-31 (SC Code text may be copied per the site's disclaimer), except synthetic_transferred_stub.html,
which is marked synthetic in its header. No test makes a network request.
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[6]))  # scripts/state_scrapers
sys.path.insert(1, str(HERE.parents[7]))  # scripts, for validate_run
os.environ.setdefault("ANNLEX_USER_AGENT", "annlex-sc-tests (no network)")

from bs4 import BeautifulSoup  # noqa: E402

from src.scrapers.us.states.sc.statutes import scrapeSC as sc  # noqa: E402
import validate_run  # noqa: E402
from vaquill_pipeline import patch  # noqa: E402
from vaquill_pipeline.node_to_payload import node_to_chunks  # noqa: E402
from src.utils.pydanticModels import Node  # noqa: E402

FIXTURES = HERE / "fixtures"


def load(name: str):
    return BeautifulSoup((FIXTURES / name).read_text(encoding="utf-8"), "html.parser")


def chapter(name: str, title: str, chapter_number: str, listed_name: str = ""):
    content = load(name).find(id="contentsection")
    parsed = sc.parse_chapter(content, title, chapter_number)
    entries = sc.chapter_entries(parsed)
    url = f"https://www.scstatehouse.gov/code/{name.replace('.html', '.php')}"
    records = [sc.section_record(e, title, chapter_number, url, "test-run", "2026-12-19T00:00:00Z",
                                 "current through the 2026 Session of the General Assembly")
               for e in entries]
    chap = sc.chapter_record(parsed, entries, title, chapter_number, listed_name, url,
                             "test-run", "2026-12-19T00:00:00Z", "current through the 2026 Session")
    return records, chap, entries


def by_number(records, number):
    return [r for r in records if r["section_number"] == number]


class TitleOneChapterOne(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records, cls.chapter, cls.entries = chapter("t01c001.html", "1", "1")

    def test_1_1_1210_has_two_versions_with_text(self):
        versions = by_number(self.records, "1-1-1210")
        self.assertEqual([v["version_index"] for v in versions], [1, 2])
        self.assertEqual({v["version_count"] for v in versions}, {2})
        for v in versions:
            self.assertEqual(v["status"], "current_as_published")
            self.assertTrue(v["body"])
            self.assertTrue(v["history"].startswith("HISTORY:"))
        self.assertIn("effective until", versions[0]["body"])
        self.assertIn("effective upon", versions[1]["body"])

    def test_body_keeps_line_break_before_subsection_b(self):
        body = by_number(self.records, "1-1-1520")[0]["body"]
        self.assertIn("\n(B) At the time of appointment", body)
        self.assertIn("\n(1) a United States citizen", body)

    def test_table_inside_body_is_kept(self):
        body = by_number(self.records, "1-1-1210")[0]["body"]
        self.assertIn("Governor | $98,000", body)

    def test_plain_text_section_headers_are_sections(self):
        # 1-1-1515 onward (2026 Act No. 247) have plain-text headers on a bold-header page.
        for number in ("1-1-1515", "1-1-1520"):
            self.assertEqual(len(by_number(self.records, number)), 1, number)
        self.assertEqual(by_number(self.records, "1-1-1515")[0]["heading"], "Definitions")
        notes_1510 = by_number(self.records, "1-1-1510")[0]["editorial_notes"]
        self.assertNotIn("SECTION 1-1-1515", notes_1510)
        self.assertEqual(by_number(self.records, "1-1-1515")[0]["article"],
                         "ARTICLE 23 - Calls for Constitutional Amending Convention")

    def test_each_entry_once_per_version(self):
        keys = [(r["section_number"], r["version_index"]) for r in self.records]
        self.assertEqual(len(keys), len(set(keys)))

    def test_record_fields(self):
        r = by_number(self.records, "1-1-1520")[0]
        for field in ("jurisdiction", "code", "title", "chapter", "article", "section_number",
                      "version_index", "version_count", "heading", "body", "history",
                      "editorial_notes", "status", "status_text", "source_url", "run_id",
                      "scraped_at", "currency_statement", "text_sha256"):
            self.assertIn(field, r)
        self.assertEqual(r["code"], "S.C. Code Ann.")
        self.assertEqual(r["jurisdiction"], "sc")

    def test_chunk_records_still_built(self):
        parent = Node(id="us/sc/statutes/title=1/chapter=1", link="https://www.scstatehouse.gov/code/t01c001.php",
                      top_level_title="1", node_type="structure", level_classifier="chapter", number="1",
                      parent="us/sc/statutes/title=1")
        v2 = [e for e in self.entries if e["number"] == "1-1-1210"][1]
        chunks = node_to_chunks(sc._section_node(v2, parent), "sc", 2026)
        self.assertTrue(chunks)
        self.assertTrue(chunks[0]["metadata"]["act_id"].endswith("_V2"))
        self.assertIn("\n(B)", chunks[0]["raw_text"])


class RepealedStubs(unittest.TestCase):
    def test_repealed_section_on_plain_header_page(self):
        records, chap, _ = chapter("t36c002A.html", "36", "2A")
        r = by_number(records, "36-2A-207")[0]
        self.assertEqual(r["status"], "repealed")
        self.assertEqual(r["body"], "")
        self.assertEqual(r["status_text"], "Repealed by 2014 Act No. 213, SECTION 46, eff October 1, 2014.")
        self.assertIn("Former SECTION 36-2A-207 was titled", r["editorial_notes"])
        # Neighbours on the same page come out as live sections, under their Part.
        for number in ("36-2A-205", "36-2A-206", "36-2A-208"):
            self.assertEqual(by_number(records, number)[0]["status"], "current_as_published")
        self.assertEqual(by_number(records, "36-2A-208")[0]["article"],
                         "Part 2 - Formation and Construction of Lease Contract")

    def test_range_stub_gives_one_record_per_former_section(self):
        records, _, _ = chapter("t11c009.html", "11", "9")
        numbers = ["11-9-230", "11-9-240", "11-9-250", "11-9-260", "11-9-270"]
        for number in numbers:
            r = by_number(records, number)
            self.assertEqual(len(r), 1, number)
            self.assertEqual(r[0]["status"], "repealed")
            self.assertEqual(r[0]["status_text"], "SECTIONS 11-9-230 to 11-9-270. Repealed.")
            self.assertTrue(r[0]["history"].startswith(f"HISTORY: Former {number},"))
        self.assertNotIn("SECTIONS 11-9-230", by_number(records, "11-9-220")[0]["editorial_notes"])

    def test_transferred_stub(self):
        records, _, _ = chapter("synthetic_transferred_stub.html", "99", "1")
        r = by_number(records, "99-1-20")[0]
        self.assertEqual(r["status"], "transferred")
        self.assertEqual(r["body"], "")
        self.assertTrue(r["status_text"].startswith("Transferred to Section 99-1-30"))
        self.assertIn("\n(B) Second subsection.", by_number(records, "99-1-10")[0]["body"])


class Status(unittest.TestCase):
    def test_heading_keyword_with_body_stays_current(self):
        self.assertEqual(sc.section_status("Effect of repeal of legislative enactment.", "text"),
                         ("current_as_published", "", None))
        self.assertEqual(sc.section_status("Repealed provisions saved.", "Some body text."),
                         ("current_as_published", "", "heading_keyword_with_body"))

    def test_status_words(self):
        cases = {
            "Repealed by 2014 Act No. 213, SECTION 46, eff October 1, 2014.": "repealed",
            "[Reserved]": "reserved",
            "Reserved.": "reserved",
            "Renumbered as Section 1-1-20.": "renumbered",
            "Recodified as Section 1-1-20 by 2001 Act No. 1.": "renumbered",
            "Transferred to Section 1-1-20.": "transferred",
            "Expired.": "expired",
            "Some heading [Repealed]": "repealed",
            "Some heading with no body": "unknown",
        }
        for heading, status in cases.items():
            self.assertEqual(sc.section_status(heading, "")[0], status, heading)


class Chapters(unittest.TestCase):
    def test_conversion_table_rows(self):
        _, chap, _ = chapter("t11c009.html", "11", "9")
        self.assertEqual(chap["status"], "current_as_published")
        self.assertEqual(len(chap["conversion_tables"]), 1)
        table = chap["conversion_tables"][0]
        self.assertIn("Showing where the sections in Articles 9 and 11", table["caption"])
        self.assertEqual(table["article"], "ARTICLE 9 - Revenue and Fiscal Affairs")
        self.assertIn({"former_section": "11-9-820", "new_section": "11-9-1110"}, table["rows"])
        self.assertNotIn({"former_section": "FormerSection", "new_section": "NewSection"}, table["rows"])

    def test_repealed_chapter(self):
        records, chap, _ = chapter("t20c007.html", "20", "7")
        self.assertEqual(records, [])
        self.assertEqual(chap["status"], "repealed")
        self.assertEqual(chap["heading"], "Children's Code [Repealed]")
        self.assertIn("2008 Act No. 361 enacted Title 63", chap["notes"])

    def test_reserved_empty_chapter(self):
        records, chap, _ = chapter("t37c008.html", "37", "8")
        self.assertEqual(records, [])
        self.assertEqual(chap["status"], "reserved")
        self.assertEqual(chap["status_text"], "(Reserved for Future Use)")

    def test_currency_statement(self):
        self.assertEqual(sc.read_currency_statement(load("statmast.html")),
                         "current through the 2026 Session of the General Assembly")


class FollowUps(unittest.TestCase):
    """Cases found in the 2026-12-19 full run."""

    def test_repeated_header_is_one_section(self):
        records, _, _ = chapter("t12c035.html", "12", "35")
        r = by_number(records, "12-35-40")
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["version_count"], 1)
        self.assertEqual(r[0]["heading"], "Multistate discussions; delegates.")
        self.assertEqual(r[0]["status"], "current_as_published")
        self.assertTrue(r[0]["body"].startswith("For the purposes of reviewing or amending"))
        self.assertTrue(r[0]["history"].startswith("HISTORY: 2002 Act No. 334"))

    def test_range_members_from_editors_note(self):
        records, _, _ = chapter("t50c013.html", "50", "13")
        for number in ("50-13-100", "50-13-110", "50-13-120"):
            r = by_number(records, number)
            self.assertEqual(len(r), 1, number)
            self.assertEqual(r[0]["status"], "omitted")
            self.assertTrue(r[0]["status_text"].startswith("SECTIONS 50-13-100 to 50-13-120. Omitted by 2012"))
        self.assertEqual(by_number(records, "50-13-90")[0]["status"], "repealed")
        self.assertFalse([r for r in records if " to " in r["section_number"]])

    def test_page_footer_is_not_a_body(self):
        records, chap, _ = chapter("t36c006.html", "36", "6")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["section_number"], "36-6-101 to 36-6-111")
        self.assertEqual(records[0]["status"], "repealed")
        self.assertEqual(records[0]["body"], "")
        self.assertEqual(chap["status"], "repealed")

    def test_reserved_chapter_in_label_and_listed_name(self):
        records, chap, _ = chapter("t40c021R.html", "40", "21", "CHAPTER 21 - RESERVED")
        self.assertEqual(records, [])
        self.assertEqual(chap["status"], "reserved")
        _, chap2, _ = chapter("t40c021R.html", "40", "21", "")
        self.assertEqual(chap2["status"], "reserved")
        self.assertEqual(chap2["status_text"], "CHAPTER 21 [RESERVED]")
        self.assertEqual(sc.chapter_status("Zoning", [], [], ("CHAPTER 9 - RESERVED",))[0], "reserved")

    def test_omitted(self):
        self.assertEqual(sc.section_status("Omitted.", "")[0], "omitted")
        self.assertEqual(sc.section_status("Omitted by 2014 Act No. 213, SECTION 1.", "")[0], "omitted")
        self.assertEqual(sc.section_status("Deleted.", "")[0], "unknown")


def parse_html(inner: str, title: str, chapter_number: str) -> dict:
    content = BeautifulSoup(f'<div id="contentsection">{inner}</div>', "html.parser").div
    parsed = sc.parse_chapter(content, title, chapter_number)
    parsed["by_number"] = {e["number"]: e for e in sc.chapter_entries(parsed)}
    return parsed


def section_html(number: str, *lines: str) -> str:
    return (f'<span style="font-weight: bold;"> SECTION {number}.</span> Heading.<br /><br />'
            + "".join(f"{line}<br /><br />" for line in lines))


class TitleSixtyTwo(unittest.TestCase):
    """Title 62 calls its chapters ARTICLE 1 to ARTICLE 8 and divides them into Parts."""

    @classmethod
    def setUpClass(cls):
        cls.records, cls.chapter, cls.entries = chapter("t62c001.html", "62", "1")

    def test_title_page_gives_eight_chapters(self):
        chapters, unreadable = sc.title_chapters(load("title62.html").find(id="contentsection"))
        self.assertEqual([c[0] for c in chapters], ["1", "2", "3", "4", "5", "6", "7", "8"])
        self.assertEqual(chapters[0][2], "/code/t62c001.php")
        self.assertEqual(unreadable, [])

    def test_part_heading_ends_the_section_before_it(self):
        r = by_number(self.records, "62-1-112")[0]
        self.assertNotIn("Part 2", r["editorial_notes"])
        self.assertTrue(r["editorial_notes"].endswith('repealed or suspended."'))

    def test_part_is_the_article(self):
        self.assertEqual(by_number(self.records, "62-1-100")[0]["article"],
                         "Part 1 - Short Title, Construction, General Provisions")
        self.assertEqual(by_number(self.records, "62-1-201")[0]["article"], "Part 2 - Definitions")

    def test_page_header_is_the_chapter(self):
        self.assertEqual(self.chapter["heading"],
                         "General Provisions, Definitions, and Probate Jurisdiction of Court")
        self.assertEqual(self.chapter["status"], "current_as_published")
        self.assertNotIn("Part 1", self.chapter["notes"])

    def test_part_with_its_own_notes(self):
        records, chap, _ = chapter("t62c002.html", "62", "2")
        self.assertEqual(by_number(records, "62-2-901")[0]["editorial_notes"],
                         "Effect of Amendment\nThe 2013 amendment rewrote the section.")
        self.assertEqual(by_number(records, "62-2-1010")[0]["article"],
                         "Part 10 - Uniform Fiduciary Access to Digital Assets")
        self.assertIn("2016 Act No. 260, SECTION 1", chap["notes"])


class PartHeadings(unittest.TestCase):
    CHAPTER = '<div>CHAPTER 9</div><div>Secured Transactions</div>'

    def test_other_titles_keep_article_and_move_heading_to_chapter_notes(self):
        p = parse_html(self.CHAPTER + section_html("36-9-111", "Text.", "HISTORY: 2001 Act No. 67.")
                       + "Part 2<br />Effectiveness<br />Subpart 1<br />Attachment<br />"
                       + section_html("36-9-201", "Text.", "HISTORY: 2001 Act No. 67.")
                       + "Part IX<br />Miscellaneous<br />"
                       + section_html("36-9-301", "Text."), "36", "9")
        for number in ("36-9-111", "36-9-201", "36-9-301"):
            self.assertEqual(p["by_number"][number]["notes"], "")
            self.assertIsNone(p["by_number"][number]["article"])
        self.assertEqual(p["notes"], ["Part 2", "Effectiveness", "Subpart 1", "Attachment",
                                      "Part IX", "Miscellaneous"])

    def test_part_quoted_in_a_note_stays(self):
        note = ["Editor's Note", "2013 Act No. 100, SECTION 4, provides as follows:",
                '"SECTION 4. The following is added:', "Part 2", 'Definitions"']
        p = parse_html(self.CHAPTER + section_html("36-9-111", "Text.", "HISTORY: 2001 Act No. 67.", *note)
                       + section_html("36-9-112", "Text."), "36", "9")
        self.assertEqual(p["by_number"]["36-9-111"]["notes"], "\n".join(note))

    def test_part_in_a_note_or_body_without_a_heading_after_it_stays(self):
        p = parse_html(self.CHAPTER
                       + section_html("36-9-111", "The form reads:", "Part 2", "Definitions")
                       + section_html("36-9-112", "Text.", "HISTORY: 2001 Act No. 67.", "Editor's Note",
                                      "Part 2", "Definitions", "was amended in 2013.")
                       + section_html("36-9-113", "Text."), "36", "9")
        self.assertEqual(p["by_number"]["36-9-111"]["body"], "The form reads:\nPart 2\nDefinitions")
        self.assertEqual(p["by_number"]["36-9-112"]["notes"],
                         "Editor's Note\nPart 2\nDefinitions\nwas amended in 2013.")


class MissingTitles(unittest.TestCase):
    """Whole runs with every fetch answered from here."""

    MASTER = ("<div>The Code is now current through the 2026 Session of the General Assembly.</div>"
              '<a href="/code/title62.php">Title 62</a><a href="/code/title64.php">Title 64</a>'
              '<a href="/code/title65.php">Title 65</a>')
    GOOD = '<tr><td>ARTICLE 1 - GENERAL</td><td><a href="/code/t62c001.php">HTML</a></td></tr>'

    def run_scraper(self, title_64_rows: str, chapters: str = ""):
        """(summary, titles marked done, validator failures and counts, run folder's errors)."""
        def page(name, rows):
            return (f'<h2 class="barheader">South Carolina Code of Laws<br />{name}</h2>'
                    f'<div id="contentsection"><table>{rows}</table></div>')
        pages = {
            "statmast": self.MASTER,
            "title62": page("Title 62 - PROBATE", self.GOOD),
            "title64": page("Title 64 - OTHER", title_64_rows),
            "title65": page("Title 65 - [RESERVED]", ""),
            "t62c001": (FIXTURES / "t62c001.html").read_text(encoding="utf-8"),
            "t64c001": '<div id="contentsection"><div>CHAPTER 1</div><div>Other</div>'
                       + section_html("64-1-10", "Text.") + "</div>",
        }
        fresh = {"_STATS": {**copy.deepcopy(sc._STATS), "sections": 0, "by_status": {}, "status_checks": {},
                            "multi_version_sections": 0, "chapters": 0, "chapters_by_status": {},
                            "chapters_zero_sections": []},
                 "_TITLES": {"listed": set(), "expected": set(), "with_chapters": set()}, "_SINKS": {}}
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            done = run / "done.txt"
            env = {"VAQUILL_CHUNKS_DIR": tmp, "ANNLEX_SC_CHAPTERS": chapters}
            with mock.patch.dict(os.environ, env), mock.patch.multiple(sc, **fresh), \
                    mock.patch.object(sc, "_titles_done_path", lambda: done), \
                    mock.patch.object(sc, "get_url_as_soup", lambda url: BeautifulSoup(
                        pages[url.rsplit("/", 1)[1][:-4]], "html.parser")):
                patch.install("sc", output_path=run / "chunks.jsonl")
                try:
                    sc.main()
                finally:
                    patch.shutdown()
            path = run / "run_summary.json"
            summary = json.loads(path.read_text())
            fail, _ = validate_run.validate(run)
            old = {k: v for k, v in summary.items() if k not in ("titles_listed", "titles_without_chapters")}
            path.write_text(json.dumps(old))
            old_fail, old_counts = validate_run.validate(run)
            errors = [json.loads(x) for x in (run / "state_sc_errors.jsonl").read_text().splitlines()]
            return {"summary": summary, "done": done.read_text().split() if done.exists() else [],
                    "fail": fail, "old_fail": old_fail, "old_counts": old_counts, "errors": errors}

    def test_title_without_chapters_fails(self):
        r = self.run_scraper("<tr><td>Nothing here</td><td>-</td></tr>")
        self.assertEqual(r["summary"]["titles_listed"], 3)
        self.assertEqual(r["summary"]["titles_without_chapters"], ["64"])  # 65 is marked reserved
        self.assertEqual(r["summary"]["errors"], 1)
        self.assertEqual(r["errors"][0]["node_id"], "us/sc/statutes/title=64")
        self.assertEqual(r["done"], ["62"])
        self.assertEqual(r["fail"].examples["every title has chapters"], ["title 64"])

    def test_chapter_link_without_a_number_is_an_error(self):
        good = '<tr><td>CHAPTER 1 - OTHER</td><td><a href="/code/t64c001.php">HTML</a></td></tr>'
        bad = '<tr><td>DIVISION A</td><td><a href="/code/t64c002.php">HTML</a></td></tr>'
        r = self.run_scraper(bad)
        self.assertEqual(r["summary"]["titles_without_chapters"], ["64"])
        self.assertIn("/code/t64c002.php", r["errors"][0]["exc_msg"])
        # With a readable row beside it, that chapter is kept and the title still fails.
        r = self.run_scraper(bad + good)
        self.assertEqual(r["summary"]["titles_without_chapters"], [])
        self.assertEqual((r["summary"]["chapters"], r["summary"]["errors"]), (2, 1))
        self.assertEqual(r["done"], ["62"])

    def test_limited_run_checks_only_its_titles(self):
        r = self.run_scraper("", chapters="62-1")
        self.assertEqual(r["summary"]["titles_without_chapters"], [])
        self.assertEqual(r["summary"]["errors"], 0)
        self.assertEqual(dict(r["fail"].examples), {})

    def test_validator_skips_the_check_without_the_field(self):
        r = self.run_scraper("", chapters="62-1")
        self.assertEqual(dict(r["old_fail"].examples), {})
        self.assertIn("titles_without_chapters", r["old_counts"]["skipped"])


if __name__ == "__main__":
    unittest.main()
