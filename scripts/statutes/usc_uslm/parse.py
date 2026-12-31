"""Parse one OLRC USLM title file into section and chapter records.

Only sections of the Code itself become records: a <section> inside a note, a
quotation or another section is text of the section that holds it.

Status comes from the section's own ``status`` attribute, never from words in
its heading (STATUS_MAP). A value with no counterpart in the contract is
``unknown``, with the printed line in ``status_text``.
"""
from __future__ import annotations

import hashlib
import re
from typing import Iterator, List, Optional

from lxml import etree

JURISDICTION = "us"
CODE_NAME = "U.S.C."
SITE = "https://uscode.house.gov"

# USLM status attribute -> contract status. No attribute means the source prints
# the section as live. Values not listed here (the source also uses "unknown")
# become "unknown".
STATUS_MAP = {
    None: "current_as_published",
    "repealed": "repealed",
    "omitted": "omitted",
    "transferred": "transferred",
    "renumbered": "renumbered",
    "reserved": "reserved",
    "vacant": "reserved",
}

# A live section with no text is "text_elsewhere" only when the source's own first
# note says where the text is. Note heading -> what to tell a reader. Any other
# live section with no text is "unknown", so a parsing failure can't pass as this.
TEXT_ELSEWHERE = {
    "See Federal Rules of Criminal Procedure":
        "The U.S. Code does not print text for this section. "
        "It refers readers to the Federal Rules of Criminal Procedure.",
    "Publication of Harmonized Tariff Schedule":
        "The U.S. Code does not print the Harmonized Tariff Schedule of the United States. "
        "The U.S. International Trade Commission maintains and publishes the current version.",
}
VACANT_NOTE = "The U.S. Code lists this section number as vacant."

_NOT_CODE = {"note", "notes", "quotedContent", "section"}
_UNITS = {"title", "subtitle", "chapter", "subchapter", "part", "subpart",
          "division", "subdivision", "article", "level"}
# Elements that start on a new line of text. quotedContent stays inline; any
# block inside it still breaks.
_BLOCKS = _UNITS | {
    "section", "subsection", "paragraph", "subparagraph", "clause", "subclause", "item",
    "subitem", "subsubitem", "chapeau", "continuation", "content", "proviso",
    "note", "notes", "p", "table", "toc", "signature",
}
_ROWS = {"tr": {"td", "th"}, "tocItem": {"column"}, "header": {"column"}}


def local(e) -> str:
    return etree.QName(e).localname if isinstance(e.tag, str) else ""


def squash(text: str) -> str:
    return " ".join(text.split())


class _Text:
    """Collects text with one line per block; footnotes and notes met inside a
    section's body are set aside instead of being mixed into it."""

    def __init__(self, notes_in_place: bool):
        self.lines: List[str] = [""]
        self.glue = False  # the next block continues this line (after "(a)")
        self.notes_in_place = notes_in_place
        self.footnotes: List[str] = []
        self.notes: list = []
        self.images = 0

    def add(self, text: Optional[str]) -> None:
        if not text:
            return
        if self.glue and text.strip():
            if not text[0].isspace() and text[0] != "(" and not self.lines[-1].endswith("\u2014"):
                self.lines[-1] += " "
            self.glue = False
        self.lines[-1] += text

    def newline(self) -> None:
        if not self.glue and self.lines[-1].strip():
            self.lines.append("")

    def walk(self, e) -> None:
        name = local(e)
        if not name:  # comment or processing instruction
            return
        if name == "ref" and e.get("class") == "footnoteRef":
            return
        if name == "note" and e.get("type") == "footnote":
            self.footnotes.append(self._flat(e))
            return
        if name == "note" and not self.notes_in_place:
            self.notes.append(e)
            return
        if name == "img":
            self.images += 1
            self.add("[image]")
            return
        if name == "br":
            self.glue = False
            self.newline()
            return
        if name in _ROWS:
            self.glue = False
            self.newline()
            cells = [self._flat(c) for c in e if local(c) in _ROWS[name]]
            self.add(" | ".join(cells) if any(cells) else "")
            self.newline()
            return
        block = name in _BLOCKS
        if block:
            self.newline()
        self.add(e.text if not block or (e.text or "").strip() else None)
        for child in e:
            self.walk(child)
            # Whitespace between blocks is layout, not text.
            if child.tail and (child.tail.strip() or not block):
                self.add(child.tail)
        parent = local(e.getparent()) if e.getparent() is not None else ""
        if name == "num":
            self.glue = bool(self.lines[-1].strip())
        elif name == "heading" and parent in _BLOCKS:
            # Titles such as 10 print "(a) Requirement.—The Secretary ..." on one line.
            run_in = self.lines[-1].rstrip().endswith("\u2014")
            self.glue = False
            if run_in:
                self.glue = True
            else:
                self.newline()
        elif block:
            self.glue = False
            self.newline()

    def _flat(self, e) -> str:
        """An element's text on one line."""
        inner = _Text(self.notes_in_place)
        inner.add(e.text)
        for child in e:
            inner.walk(child)
            inner.add(child.tail)
        self.footnotes += inner.footnotes
        self.notes += inner.notes
        self.images += inner.images
        return squash(" ".join(inner.lines))

    def result(self) -> str:
        return "\n".join(line for line in (squash(x) for x in self.lines) if line)


def is_code_unit(e) -> bool:
    """True when no ancestor makes this element quoted or note material."""
    return not any(local(a) in _NOT_CODE for a in e.iterancestors())


def _printed(e, out: _Text) -> tuple:
    """(num, heading) as printed, each on one line, without footnotes."""
    num = heading = ""
    for child in e:
        if local(child) == "num" and not num:
            num = out._flat(child)
        elif local(child) == "heading" and not heading:
            heading = out._flat(child)
    return num, heading


def covered(identifier: str) -> list:
    """[[first, last], ...] section numbers an identifier stands for.

    ``/us/usc/t42/s1...1j`` is a range; ``/us/usc/t42/s3 /us/usc/t42/s4`` names two sections.
    """
    out = []
    for part in identifier.split():
        first, _, last = part.rsplit("/s", 1)[1].partition("...")
        out.append([first, last or first])
    return out


def _hierarchy(section) -> list:
    out = []
    for a in reversed(list(section.iterancestors())):
        if local(a) in _UNITS:
            num, heading = _printed(a, _Text(False))
            n = a.find("{*}num")
            out.append({"level": local(a), "number": (n.get("value") if n is not None else None),
                        "label": num, "heading": heading})
    return out


def _chapter_number(chapter) -> str:
    """The chapter's number; a reserved group ("CHAPTERS 313 THROUGH 399—") has no value attribute."""
    value = chapter.find("{*}num").get("value")
    if value:
        return value
    label = _printed(chapter, _Text(False))[0]
    return re.sub(r"^\[?CHAPTERS?\s+|\s*\u2014$", "", label, flags=re.IGNORECASE)


def section_url(title: str, number: str) -> str:
    return f"{SITE}/us/usc/t{title}/s{number.replace(chr(0x2013), '-')}"


def section_record(section, title: str, common: dict) -> dict:
    out = _Text(notes_in_place=False)
    num, heading = _printed(section, out)
    printed = squash(f"{num} {heading}")
    note_elems, history = [], ""
    for child in section:
        name = local(child)
        if name in ("num", "heading"):
            continue
        if name == "sourceCredit":
            history = squash(f"{history} {out._flat(child)}")
        elif name in ("notes", "note") and child.get("type") != "footnote":
            note_elems.append(child)
        else:
            out.walk(child)
    body = out.result()

    source_status = section.get("status")
    status = STATUS_MAP.get(source_status, "unknown")
    status_text = "" if status == "current_as_published" else printed
    check, leftover = None, ""
    no_text = status == "current_as_published" and not body
    if no_text:
        status, status_text, check = "unknown", printed, "no_body_no_status"
    elif status != "current_as_published" and body:
        # The source marks the section itself non-current; what is left is a table or a stub.
        check, leftover, body = "status_with_content", body, ""

    notes = _Text(notes_in_place=True)
    for n in out.notes + note_elems:
        notes.walk(n)
    display_note = VACANT_NOTE if source_status == "vacant" else ""
    pointer = notes.result().split("\n")[0]
    if no_text and pointer in TEXT_ELSEWHERE:
        status, display_note = "text_elsewhere", TEXT_ELSEWHERE[pointer]
    footnotes = out.footnotes + notes.footnotes
    editorial = "\n".join(x for x in (
        leftover, notes.result(), "\n".join(["Footnotes"] + footnotes) if footnotes else "") if x)

    identifier = section.get("identifier")
    covers = covered(identifier)
    single = len(covers) == 1 and covers[0][0] == covers[0][1]
    # The value attribute is the printed number without "§", brackets and footnotes.
    number = section.find("{*}num").get("value")
    hierarchy = _hierarchy(section)
    chapter = next((a for a in section.iterancestors() if local(a) == "chapter"), None)
    return {
        "jurisdiction": JURISDICTION,
        "code": CODE_NAME,
        "title": title,
        "chapter": _chapter_number(chapter) if chapter is not None else None,
        "article": None,
        "section_number": number,
        "section_number_ascii": number.replace("\u2013", "-"),
        "source_identifier": identifier,
        "citation": f"{title} {CODE_NAME} {'§' if single else '§§'} {number}",
        "range_start": covers[0][0] if len(covers) == 1 and not single else None,
        "range_end": covers[0][1] if len(covers) == 1 and not single else None,
        "covers": covers,
        "version_index": 1,
        "version_count": 1,
        "heading": heading,
        "body": body,
        "history": history,
        "editorial_notes": editorial,
        "status": status,
        "status_text": status_text,
        "status_check": check,
        "source_status": source_status,
        "display_note": display_note,
        "image_count": out.images + notes.images,
        "hierarchy": hierarchy,
        "source_url": section_url(title, covers[0][0]),
        **common,
        "text_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }


def chapter_record(chapter, title: str, sections: list, common: dict) -> dict:
    out = _Text(notes_in_place=False)
    label, heading = _printed(chapter, out)
    notes = _Text(notes_in_place=True)
    for child in chapter:
        if local(child) in ("note", "notes"):
            notes.walk(child)
    footnotes = out.footnotes + notes.footnotes
    source_status = chapter.get("status")
    status, check = STATUS_MAP.get(source_status, "unknown"), None
    if source_status is None and not sections:
        if heading.lower() == "[reserved]":
            status, check = "reserved", "status_from_heading"
        else:
            status, check = "unknown", "no_sections"
    by_status: dict = {}
    for s in sections:
        by_status[s["status"]] = by_status.get(s["status"], 0) + 1
    listed = squash(f"{label} {heading}")
    return {
        "jurisdiction": JURISDICTION,
        "code": CODE_NAME,
        "title": title,
        "chapter": _chapter_number(chapter),
        "source_identifier": chapter.get("identifier"),
        "heading": heading,
        "listed_name": listed,
        "status": status,
        "status_text": "" if status == "current_as_published" else listed,
        "status_check": check,
        "source_status": source_status,
        "notes": "\n".join(x for x in (
            notes.result(), "\n".join(["Footnotes"] + footnotes) if footnotes else "") if x),
        "conversion_tables": [],
        "hierarchy": _hierarchy(chapter),
        "section_count": len(sections),
        "sections_by_status": by_status,
        "source_url": f"{SITE}{chapter.get('identifier')}" if chapter.get("identifier") else f"{SITE}/browse.html",
        **common,
    }


def code_sections(root) -> Iterator:
    for section in root.iter("{*}section"):
        if is_code_unit(section):
            yield section


def parse_title(root, common: dict) -> dict:
    """{"title", "positive_law", "sections", "chapters"} for one title's uscDoc root."""
    title = root.findtext(".//{*}docNumber").strip()
    positive = root.xpath("string(//*[local-name()='property'][@role='is-positive-law'])").strip()
    records, by_chapter = [], {}
    for section in code_sections(root):
        rec = section_record(section, title, common)
        records.append(rec)
        chapter = next((a for a in section.iterancestors() if local(a) == "chapter"), None)
        by_chapter.setdefault(chapter, []).append(rec)
    versions: dict = {}
    for rec in records:
        versions.setdefault(rec["section_number"], []).append(rec)
    for same in versions.values():
        for i, rec in enumerate(same, 1):
            rec["version_index"], rec["version_count"] = i, len(same)
    chapters = [chapter_record(c, title, by_chapter.get(c, []), common)
                for c in root.iter("{*}chapter") if is_code_unit(c)]
    return {"title": title, "positive_law": positive == "yes", "sections": records, "chapters": chapters}


def load(data: bytes):
    return etree.fromstring(data, etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True))
