#!/usr/bin/env python3
"""Offline tests for build_site.py: a small family, built both in full and clean."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_site  # noqa: E402

OUTPUTS = [
    "tree.html", "genealogy.md", "associates.md", "human-handoff.md",
    "exports/tree.json", "exports/ancestors.csv",
]
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)
LIVING_STRINGS = [
    "Quincy", "Rowan", "Maribel", "Isolde", "Oakes",  # names
    "MAR 1990", "1990", "JUN 1960", "1961", "1993", "Springfield", "Portland",  # dates and places
]
PRIVATE_FILES = [
    "1985-obituary-names-children.png", "1950-census-unknown.png", "family-letter.png",
    "wedding-with-son.png", "rowan-testerman-baptism.png", "no-flag.png",
]


def event(kind, date=None, year=None, place=None, **more):
    return {
        "id": "E-0001", "type": kind, "subtype": None, "date": date, "year": year, "month": None, "place": place,
        "description": None, "source_ids": [], "claim_ids": [], "conflicts": [], "notes": None, **more,
    }


def person(number, given, surname, sex, status="partial", events=(), parents=(), spouses=(), living=False, **more):
    return {
        "id": f"P-{number:04d}", "legacy_ids": [f"@I{number}@"], "ahnentafel": None, "merged_into": None,
        "name": {"full": f"{given} {surname}", "given": given, "surname": surname, "maiden": None,
                 "nicknames": [], "variants": []},
        "sex": sex, "living": living, "status": status, "confidence": "medium", "events": list(events),
        "parent_families": [
            {"family_id": f, "pedigree": p, "confidence": c, "decision_id": d} for f, p, c, d in parents],
        "spouse_families": list(spouses), "source_ids": [], "warm_with": None, "profile_path": None,
        "legacy_summary": None, "notes": [], **more,
    }


def family(number, partners, children=(), events=()):
    return {
        "id": f"F-{number:04d}", "legacy_ids": [],
        "partners": [{"person_id": p, "role": r} for p, r in partners],
        "children": [{"person_id": p, "pedigree": k, "confidence": c} for p, k, c in children],
        "events": list(events), "source_ids": [], "notes": [],
    }


def source(number, title, mentions_living, files=(), **more):
    return {
        "id": f"S-{number:04d}", "legacy_ids": [], "title": title, "source_class": "original",
        "info_class": "primary", "read_method": "image", "repository": "National Archives", "url": None,
        "citation": title, "census_year": None, "year": None, "mentions_living": mentions_living,
        "files": list(files), "notes": [], **more,
    }


CLEARED = "---\nmentions_living: false\n---\n"
PROFILE = """# Harold Testerman (1918–1985)

Machinist and *amateur* photographer.

## Photographs

![Harold at his bench](../sources/testerman/1944-harold-portrait.png)

*Harold at his lathe, 1944 [1].*

![Funeral party](../sources/testerman/1985-obituary-names-children.png)

*Caption of the withheld funeral photograph.*

## Summary

| | |
|---|---|
| Born | 2 February 1918 [1] |
| Work | **Machinist**, see [portrait](../sources/testerman/1944-harold-portrait.png) |

> "He was a fair man."

1. First point
2. Second point

<script>alert("no")</script> and [a trap](javascript:alert(1)).

## Sources

1. **Portrait**, 1944. <https://example.org/portrait>.
"""


def make_project(root):
    """Living proband and parents; grandparents who divorced; a probable link three generations up."""
    people = [
        person(1, "Quincy", "Testerman", "M", "living", [event("BIRT", "3 MAR 1990", 1990, "Springfield, Illinois, USA")],
               [("F-0001", "birth", "confirmed", None)], living=True, notes=["Quincy's private note"],
               legacy_summary="Quincy was born in 1990."),
        # Flagged as not living, but born inside the 110-year window with no death record.
        person(2, "Rowan", "Testerman", "M", "partial", [event("BIRT", "9 JUN 1960", 1960, "Portland, Oregon, USA")],
               [("F-0002", "birth", "confirmed", None), ("F-0003", "step", "confirmed", None)], ["F-0001"],
               warm_with="Ask Rowan for the 1960 certificate", source_ids=["S-0002"]),
        person(3, "Maribel", "Oakes", "F", "living", [event("BIRT", None, 1961)], spouses=["F-0001"], living=True),
        person(4, "Harold", "Testerman", "M", "complete", [
            event("BIRT", "2 FEB 1918", 1918, "Dayton, Montgomery, Ohio, USA", source_ids=["S-0001"],
                  claim_ids=["C-0001"], conflicts=["C-0002"]),
            event("DEAT", "8 NOV 1985", 1985, "Dayton, Montgomery, Ohio, USA", source_ids=["S-0002"]),
        ], [("F-0004", "birth", "probable", "D-0001")], ["F-0002"], source_ids=["S-0001", "S-0003"],
               profile_path="profiles/harold-testerman.md", confidence="high",
               legacy_summary="Machinist. Draft notes in /Users/example/private work/notes/w3-harold.md and notes/w12-x.md."),
        person(5, "Edith", "Lindqvist", "F", "partial", [
            event("BIRT", "1920", 1920, "Malmö, Sweden"), event("DEAT", "2001", 2001, "Dayton, Ohio, USA"),
        ], spouses=["F-0002", "F-0003"], warm_with="Swedish parish book for Malmö, 1920"),
        person(6, "Victor", "Crane", "M", "partial", [event("BIRT", "ABT 1915", 1915), event("DEAT", None, 1990 - 8)],
               spouses=["F-0003"]),
        person(7, "George", "Testerman", "M", "partial", [event("BIRT", "1890", 1890), event("DEAT", "1950", 1950)],
               [("F-0005", "birth", "confirmed", None)], ["F-0004"], warm_with="Ohio death certificate, 1950"),
        person(8, "Ada", "Brandt", "F", "cold", [event("DEAT", "1919", 1919)], spouses=["F-0004"]),
        person(9, "Amos", "Testerman", "M", "low_confidence", [event("CHR", "1860", 1860, "Kent, England")],
               [("F-0006", "birth", "candidate", None)], ["F-0005"], warm_with="Kent parish register, 1860"),
        person(10, "Dora", "Crane", "F", "partial", [event("BIRT", "1950", 1950), event("DEAT", "1999", 1999)],
               [("F-0003", "birth", "confirmed", None)]),
        person(11, "Isolde", "Testerman", "F", "living", [event("BIRT", "1993", 1993)],
               [("F-0001", "birth", "confirmed", None)], living=True),
        person(12, "Silas", "Testerman", "M", "cold", [], spouses=["F-0006"]),
        person(13, "Harry", "Testerman", "M", merged_into="P-0004"),
    ]
    people[3]["name"].update(nicknames=["Hal"], variants=["Harald Testermann"])
    families = [
        family(1, [("P-0002", "husband"), ("P-0003", "wife")],
               [("P-0001", "birth", "confirmed"), ("P-0011", "birth", "confirmed")],
               [event("MARR", "12 MAY 1988", 1988, "Portland, Oregon, USA")]),
        family(2, [("P-0013", "husband"), ("P-0005", "wife")], [("P-0002", "birth", "confirmed")],
               [event("DIV", "1955", 1955, "Dayton, Ohio, USA"), event("MARR", "4 JUL 1941", 1941, "Dayton, Ohio, USA")]),
        family(3, [("P-0006", "husband"), ("P-0005", "wife")],
               [("P-0010", "birth", "confirmed"), ("P-0002", "step", "confirmed")],
               [event("MARR", "1956", 1956, "Toledo, Ohio, USA")]),
        family(4, [("P-0007", "husband"), ("P-0008", "wife")], [("P-0004", "birth", "confirmed")]),
        family(5, [("P-0009", "husband")], [("P-0007", "birth", "confirmed")]),
        family(6, [("P-0012", "husband")], [("P-0009", "birth", "candidate")]),
    ]
    folder = "sources/testerman/"
    sources = [
        source(1, "Works portrait, 1944", False, [
            {"path": folder + "1944-harold-portrait.png", "kind": "original", "caption": "Harold at his lathe",
             "mentions_living": False, "person_ids": ["P-0004"]},
            {"path": folder + "family-letter.png", "kind": "original", "caption": "Letter", "mentions_living": "unknown",
             "person_ids": ["P-0004"]},
            # Flagged public, but it shows the living son, or carries his name.
            {"path": folder + "wedding-with-son.png", "kind": "crop", "caption": "Wedding", "mentions_living": False,
             "person_ids": ["P-0005", "P-0002"]},
            {"path": folder + "rowan-testerman-baptism.png", "kind": "crop", "caption": "Baptism", "mentions_living": False,
             "person_ids": ["P-0004"]},
            {"path": folder + "1944 plant #2.png", "kind": "original", "caption": "The plant", "mentions_living": False,
             "person_ids": ["P-0004"]},
            {"path": folder + "no-flag.png", "kind": "original", "caption": "Never reviewed", "person_ids": ["P-0004"]},
        ], url="https://catalog.example.org/1944", year=1944),
        source(2, "Obituary naming Rowan Testerman", True, [
            {"path": folder + "1985-obituary-names-children.png", "kind": "crop", "caption": "Obituary, 1985",
             "mentions_living": True, "person_ids": ["P-0004"]}], read_method="ocr", year=1985),
        source(3, "1950 census, Dayton", "unknown", [
            {"path": folder + "1950-census-unknown.png", "kind": "crop", "caption": "1950 census"}], year=1950),
        source(4, "Dayton city directory, 1940", False, read_method="index", url="https://example.org/directory"),
    ]
    claims = [
        {"id": "C-0001", "source_id": "S-0001", "persona_name": "Harold Testerman", "person_id": "P-0004",
         "field": "birth", "value": "2 FEB 1918", "quote": "born 1918", "read_method": "image"},
        {"id": "C-0002", "source_id": "S-0003", "persona_name": "Harald Testermann", "person_id": "P-0013",
         "field": "birth", "value": "1916", "quote": "34", "read_method": "ocr"},
        {"id": "C-0003", "source_id": "S-0004", "persona_name": "George Testerman", "person_id": "P-0007",
         "field": "birth_year", "value": "1890", "quote": "", "read_method": "index"},
        {"id": "C-0004", "source_id": "S-0004", "persona_name": "George Testerman", "person_id": "P-0007",
         "field": "birth_date", "value": "ABT 1893", "quote": "", "read_method": "index"},
    ]
    decisions = [
        {"id": "D-0001", "target": "edge:P-0004->F-0004", "ruling": "tentative", "confidence": "probable",
         "supporting_claims": [], "conflicting_claims": [], "supersedes": None,
         "rationale": "Same street in 1940 | no certificate yet", "decided_by": "lead", "decided_at": "2026-12-23"},
    ]
    search = lambda n, targets, outcome, **more: {
        "id": f"Q-{n:04d}", "target_ids": targets, "repository": "FamilySearch", "host": "familysearch.org",
        "collection": "Ohio Deaths", "query": "George Testerman 1950", "method": "browser", "model_version": None,
        "coverage": "Montgomery County", "outcome": outcome, "resume_cursor": None, "reopen_if": None,
        "notes": None, "recorded_at": "2026-12-23", **more}
    searches = [
        search(1, ["P-0007"], "blocked", notes="Login wall; screenshot at /private/tmp/wall.png"),
        search(2, ["P-0009"], "incomplete", host="archive.org", repository="Kent Archives", collection="Kent registers",
               query="Testerman baptism 1860", coverage="leaves 1 to 40", resume_cursor="leaf-n41", notes="Stopped at time limit"),
        search(3, ["P-0008"], "human_only", collection="Closed file", query="Ada Brandt"),
        search(4, ["P-0008"], "found", collection="Closed file", query="Ada Brandt"),
        search(5, ["P-0002"], "blocked", collection="Birth index", query="Rowan Testerman 9 JUN 1960"),
        search(6, ["P-0005"], "none", collection="Never listed", query="negative result"),
    ]
    associate = lambda n, name, category, living, people, **more: {
        "id": f"AS-{n:04d}", "associate_name": name, "category": category, "event_context": "1940 directory",
        "location": "Dayton, Ohio", "person_ids": people, "branch": "Testerman", "relationship_status": "Unproven",
        "source_ids": ["S-0004"], "mentions_living": living, **more}
    associates = [
        associate(1, "Otto Kramer", "neighbor", False, ["P-0004"]),
        associate(2, "Wilhelmina Stroud", "informant", True, ["P-0004", "P-0001"]),
        associate(3, "Percival Undecided", "burial_lot", "unknown", ["P-0008"]),
    ]
    meta = {
        "schema_version": 1, "project": "fixture", "title": "Testerman Family History", "proband_id": "P-0001",
        "submitter": "Quincy Testerman", "created_at": "2026-12-23T00:00:00Z", "updated_at": "2026-12-23T00:00:00Z",
        "human_handoff_notes": ["Order certificate 12345", "Ask Rowan about the letters"],
    }
    data = root / "data"
    for name, rows in (("people", people), ("families", families), ("sources", sources)):
        (data / name).mkdir(parents=True)
        for row in rows:
            (data / name / f"{row['id']}.json").write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
    for name, rows in (("claims", claims), ("decisions", decisions), ("searches", searches), ("associates", associates)):
        (data / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (data / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (root / folder).mkdir(parents=True)
    for row in sources:
        for file in row["files"]:
            (root / file["path"]).write_bytes(PNG)
    (root / "profiles").mkdir()
    (root / "profiles/harold-testerman.md").write_text(CLEARED + PROFILE, encoding="utf-8")


def append(root, ledger, **row):
    with (root / "data" / f"{ledger}.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(row) + "\n")


def edit(root, path, change):
    """Load one data file, let ``change`` alter it, and save it back."""
    target = root / "data" / path
    record = json.loads(target.read_text(encoding="utf-8"))
    change(record)
    target.write_text(json.dumps(record), encoding="utf-8")


class Page(HTMLParser):
    """Checks nesting and collects what the page would load."""

    VOID = {"area", "br", "col", "hr", "img", "input", "link", "meta", "source", "wbr"}

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.stack, self.errors, self.loads, self.tags, self.ids = [], [], [], [], []
        self.data, self._keep = "", False
        self.feed(text)
        self.close()
        self.errors += [f"unclosed {t}" for t in self.stack]

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag in ("script", "link", "img", "iframe", "source") and (attrs.get("src") or attrs.get("href")):
            self.loads.append((tag, attrs.get("src") or attrs.get("href")))
        self._keep = attrs.get("id") == "data"
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"stray </{tag}> at {self.getpos()}")
        self._keep = False

    def handle_data(self, data):
        if self._keep:
            self.data += data


class BuildCase(unittest.TestCase):
    clean = False

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        year = mock.patch.object(build_site, "CURRENT_YEAR", 2026)
        year.start()
        cls.addClassCleanup(year.stop)
        cls.root = Path(cls._tmp.name).resolve() / "project"
        make_project(cls.root)
        cls.out = cls.root / ("exports/clean" if cls.clean else ".")
        cls.summary = build_site.build_all(cls.root, clean=cls.clean)
        cls.text = {name: (cls.out / name).read_text(encoding="utf-8") for name in OUTPUTS}
        cls.page = Page(cls.text["tree.html"])
        cls.tree = json.loads(cls.text["exports/tree.json"])
        cls.people = {p["id"]: p for p in cls.tree["people"]}
        cls.rows = list(csv.DictReader(io.StringIO(cls.text["exports/ancestors.csv"])))

    def scratch(self):
        """A throwaway copy of the fixture to alter."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve() / "project"
        make_project(root)
        return root

    def build(self, root, clean=True, **more):
        """Build and read back: (summary, text by output name, tree.json)."""
        summary = build_site.build_all(root, clean=clean, **more)
        texts = {name: (Path(summary["out"]) / name).read_text(encoding="utf-8") for name in OUTPUTS}
        return summary, texts, json.loads(texts["exports/tree.json"])


class SharedChecks:
    def test_every_output_exists(self):
        self.assertEqual(sorted(OUTPUTS), self.summary["files"])
        for name in OUTPUTS:
            self.assertGreater((self.out / name).stat().st_size, 40, name)

    def test_page_is_well_formed_and_offline(self):
        self.assertEqual([], self.page.errors)
        self.assertEqual([], [i for i in set(self.page.ids) if self.page.ids.count(i) > 1])
        self.assertEqual([], [t for t, _ in self.page.tags if t == "link"])
        self.assertEqual([], [u for _, u in self.page.loads if re.match(r"(https?:)?//", u)])
        self.assertNotIn("@import", self.text["tree.html"])
        self.assertIn("[hidden]{display:none!important}", self.text["tree.html"])
        self.assertEqual(self.tree, json.loads(self.page.data))

    def test_build_is_deterministic(self):
        build_site.build_all(self.root, self.out, clean=self.clean)
        for name in OUTPUTS:
            self.assertEqual(self.text[name], (self.out / name).read_text(encoding="utf-8"), name)

    def test_csv_columns_and_order(self):
        self.assertEqual(
            "id,ahnentafel,generation,name,sex,status,confidence,effective_confidence,birth_date,birth_place,"
            "death_date,death_place,parents,warm_with", self.text["exports/ancestors.csv"].splitlines()[0])
        self.assertEqual(["1", "2", "3", "4", "5", "8", "9", "16", "32"], [r["ahnentafel"] for r in self.rows])
        self.assertEqual("P-0004; P-0005", self.rows[1]["parents"])


class FullBuildTests(SharedChecks, BuildCase):
    def test_weakest_link_reaches_every_generation_above_it(self):
        self.assertFalse(self.people["P-0004"]["via_tentative_link"])
        expected = {"P-0007": "probable", "P-0008": "probable", "P-0009": "probable", "P-0012": "candidate"}
        for pid, confidence in expected.items():
            self.assertTrue(self.people[pid]["via_tentative_link"], pid)
            self.assertEqual(confidence, self.people[pid]["effective_confidence"], pid)
        # The two people named are the ends of the doubtful link, even two generations further up.
        for pid in ("P-0007", "P-0009"):
            self.assertIn("George Testerman (P-0007)", self.people[pid]["weakest_link_reason"])
            self.assertIn("Harold Testerman (P-0004)", self.people[pid]["weakest_link_reason"])
        self.assertIn("Silas Testerman (P-0012)", self.people["P-0012"]["weakest_link_reason"])

    def test_tentative_links_show_in_the_page(self):
        page = self.text["tree.html"]
        nodes = {a["data-id"]: a for t, a in self.page.tags if t == "li" and "data-id" in a}
        self.assertEqual("probable", nodes["P-0007"]["data-link"])
        self.assertEqual("confirmed", nodes["P-0009"]["data-link"])
        self.assertIn("tentative", nodes["P-0009"]["class"].split())
        self.assertIn('<span class="tag">tentative link</span>', page)
        self.assertIn('<span class="tag">via tentative link</span>', page)
        self.assertRegex(page, r"\[data-link=probable\]>\.elbow[^}]*border-style:dashed")

    def test_relatives_beside_the_direct_line(self):
        rowan, edith = self.people["P-0002"], self.people["P-0005"]
        self.assertEqual(
            [("P-0004", "father", "birth"), ("P-0005", "mother", "birth"), ("P-0006", None, "step")],
            [(p["person_id"], p["slot"], p["pedigree"]) for p in rowan["parents"]])
        self.assertEqual("step-parent of father", self.people["P-0006"]["relation"])
        self.assertEqual([("P-0004", "Divorced"), ("P-0006", None)],
                         [(m["partner_ids"][0], m["ended"]) for m in edith["marriages"]])
        self.assertEqual(["Married", "Divorced"], [e["label"] for e in edith["marriages"][0]["events"]])
        self.assertEqual([{"person_id": "P-0010", "kind": "half"}], rowan["siblings"])
        self.assertEqual("sibling of proband", self.people["P-0011"]["relation"])
        self.assertNotIn("P-0013", self.people)

    def test_missing_confidence_is_not_read_as_confirmed(self):
        root = self.scratch()
        edit(root, "people/P-0002.json", lambda p: p["parent_families"][0].pop("confidence"))
        build_site.build_all(root)
        people = {p["id"]: p for p in json.loads((root / "exports/tree.json").read_text())["people"]}
        self.assertEqual("candidate", people["P-0004"]["effective_confidence"])

    def test_second_route_can_be_more_certain(self):
        """Someone reached by two lines is as certain as the better one."""
        root = self.scratch()
        edit(root, "people/P-0003.json", lambda p: p["parent_families"].append(
            {"family_id": "F-0005", "pedigree": "birth", "confidence": "confirmed", "decision_id": None}))
        build_site.build_all(root)
        tree = json.loads((root / "exports/tree.json").read_text())
        amos = next(p for p in tree["people"] if p["id"] == "P-0009")
        self.assertEqual([6, 16], amos["ahnentafels"])
        self.assertFalse(amos["via_tentative_link"])
        self.assertTrue(next(s for s in tree["slots"] if s["n"] == 16)["via_tentative_link"])

    def test_ancestor_loop_does_not_hang(self):
        root = self.scratch()
        edit(root, "families/F-0006.json", lambda f: f["partners"].append({"person_id": "P-0004", "role": "wife"}))
        self.assertIn("own ancestor", " ".join(build_site.build_all(root)["warnings"]))

    def test_conflicts(self):
        found = {(c["person_id"], c["field"]): " ".join(c["values"]) for c in self.tree["conflicts"]}
        self.assertIn("1916 (S-0003, ocr)", found[("P-0004", "Born")])
        self.assertIn("1890", found[("P-0007", "birth year")])
        self.assertIn("ABT 1893", found[("P-0007", "birth year")])
        self.assertEqual(2, len(found))

    def test_media_and_profile(self):
        flags = {m["path"].rsplit("/", 1)[-1]: m["private"] for m in self.tree["media"]}
        self.assertEqual(
            {"1944-harold-portrait.png": False, "family-letter.png": True, "wedding-with-son.png": False,
             "rowan-testerman-baptism.png": False, "1944 plant #2.png": False, "no-flag.png": True,
             "1985-obituary-names-children.png": True, "1950-census-unknown.png": True}, flags)
        page = self.text["tree.html"]
        self.assertIn('data-view="profiles">Profiles', page)
        self.assertIn('id="profile-harold-testerman"', page)
        self.assertIn('data-src="./sources/testerman/1944-harold-portrait.png"', page)
        self.assertRegex(page, r"<figure>.*?</button><figcaption>Harold at his lathe, 1944")
        self.assertIn('<th scope="row">Born</th>', page)
        self.assertIn("<strong>Machinist</strong>", page)
        self.assertIn("<blockquote><p>", page)
        self.assertIn('href="#harold-testerman-source-1">[1]</a>', page)
        self.assertNotIn('<script>alert("no")', page)
        self.assertNotIn('href="javascript:', page)

    def test_genealogy_summary(self):
        text = self.text["genealogy.md"]
        self.assertIn("| 4 | Great-grandparents | 2 | 8 | 25% | 0 | 2 |", text)
        self.assertRegex(text, r"\[Harold Testerman\]\(tree\.html#P-0004\) \| \[George Testerman\].*F-0004 \| probable \| 2 \| direct \| D-0001 \| Same street in 1940 \\\| no")
        queue = text.split("## Warming queue")[1]
        self.assertLess(queue.index("Edith Lindqvist"), queue.index("George Testerman"))
        self.assertLess(queue.index("George Testerman"), queue.index("Amos Testerman"))
        self.assertIn("~~ 8. George Testerman", text)
        self.assertIn("-- 4. Harold Testerman", text)

    def test_handoff_queue(self):
        text = self.text["human-handoff.md"]
        self.assertIn("### archive.org / Kent Archives", text)
        self.assertIn("### familysearch.org / FamilySearch", text)
        self.assertIn("Resume at: `leaf-n41`", text)
        self.assertIn("Query: `George Testerman 1950`", text)
        self.assertIn("Coverage so far: leaves 1 to 40", text)
        self.assertIn("Reason: Login wall", text)
        self.assertNotIn("Closed file", text)  # answered by a later row
        self.assertNotIn("Never listed", text)
        self.assertIn("Swedish parish book", text)
        self.assertIn("Order certificate 12345", text)

    def test_associates_grouped_with_links(self):
        text = self.text["associates.md"]
        self.assertLess(text.index("## Neighbors"), text.index("## Informants"))
        self.assertIn("Wilhelmina Stroud (private)", text)
        self.assertIn("[Dayton city directory, 1940](https://example.org/directory)", text)

    def test_text_cannot_break_out_of_the_page(self):
        root = self.scratch()
        attack = '</script><img src=x onerror=alert(1)> %%JS%% "\' &amp;'
        edit(root, "people/P-0004.json", lambda p: p.update(legacy_summary=attack, name=dict(p["name"], full=attack)))
        edit(root, "meta.json", lambda m: m.update(title=attack))
        build_site.build_all(root)
        page = Page((root / "tree.html").read_text(encoding="utf-8"))
        self.assertEqual([], page.errors)
        self.assertNotIn("onerror", {k for _, attrs in page.tags for k in attrs})
        harold = next(p for p in json.loads(page.data)["people"] if p["id"] == "P-0004")
        self.assertEqual((attack, attack), (harold["name"], harold["legacy_summary"]))

    def test_empty_project_and_no_profiles(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "data").mkdir()
            build_site.build_all(root, clean=True)
            page = (root / "exports/clean/tree.html").read_text(encoding="utf-8")
            self.assertEqual([], Page(page).errors)
            self.assertIn('data-view="profiles" hidden>', page)
            self.assertIn("No proband is set yet", page)

    def test_unreadable_data_names_the_file(self):
        root = self.scratch()
        (root / "data/claims.jsonl").write_text('{"id": "C-1"}\n{oops\n', encoding="utf-8")
        with self.assertRaisesRegex(build_site.BuildError, r"claims\.jsonl line 2"):
            build_site.build_all(root)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(2, build_site.main(["--root", str(root)]))
        self.assertIn("claims.jsonl", errors.getvalue())


class CleanBuildTests(SharedChecks, BuildCase):
    clean = True

    def assertAbsent(self, needles, texts=None):
        for name, text in (texts or self.text).items():
            for needle in needles:
                self.assertFalse(needle in text, f"{needle!r} leaked into {name}")

    def test_no_living_person_survives(self):
        self.assertAbsent(LIVING_STRINGS)
        for pid in ("P-0001", "P-0002", "P-0003", "P-0011"):
            record = self.people[pid]
            self.assertEqual("Living", record["name"])
            for key in ("events", "birth", "death", "notes", "legacy_summary", "source_ids", "media", "sex",
                        "warm_with", "lifespan", "legacy_ids", "variants", "confidence"):
                self.assertNotIn(key, record, pid)
            self.assertEqual([], [e for m in record["marriages"] for e in m["events"]])
        self.assertEqual("father", self.people["P-0002"]["relation"])
        self.assertEqual(["P-0002", "2", "2", "Living", "", "living"], list(self.rows[1].values())[:6])
        self.assertEqual({""}, {self.rows[1][k] for k in ("birth_date", "birth_place", "warm_with", "confidence")})

    def test_no_private_media_survives(self):
        self.assertAbsent(PRIVATE_FILES + ["Caption of the withheld funeral photograph", "Funeral party"])
        self.assertEqual(
            ["./tree-media/sources/testerman/1944-harold-portrait.png", "./tree-media/sources/testerman/1944 plant #2.png"],
            [m["path"] for m in self.tree["media"]])
        self.assertAbsent(["Obituary naming"])
        self.assertEqual(["S-0001", "S-0004"], [s["id"] for s in self.tree["sources"]])
        death = next(e for e in self.people["P-0004"]["events"] if e["type"] == "DEAT")
        self.assertEqual(([], 1), (death["source_ids"], death["sources_withheld"]))

    def test_no_private_associate_survives(self):
        self.assertAbsent(["Stroud", "Percival", "Undecided"])
        self.assertIn("Otto Kramer", self.text["associates.md"])

    def test_no_local_path_survives(self):
        self.assertAbsent(["/Users/", "/private/", "notes/w", "w3-harold", "private work", str(self.root)])
        root = self.scratch()
        edit(root, "people/P-0004.json", lambda p: p["events"][0].update(description="Notes in /Users/example/x/notes/w3-a.md"))
        _, texts, _ = self.build(root)
        self.assertIn("Notes in [local file]", texts["tree.html"])

    def test_profile_is_kept_with_public_images_only(self):
        page = self.text["tree.html"]
        self.assertIn('data-src="./tree-media/sources/testerman/1944-harold-portrait.png"', page)
        self.assertIn("Harold at his lathe, 1944", page)
        self.assertEqual([], self.summary["profiles_withheld"])

    def test_profile_with_a_living_marker_is_left_out(self):
        cases = {
            "names": CLEARED + PROFILE + "\nGrandfather of Quincy Testerman.\n",
            "first name only": CLEARED + PROFILE + "\nHe taught Rowan to fish.\n",
            "private note": CLEARED + PROFILE + "\nPrivate: two images show relatives.\n",
            "front matter": "---\nmentions_living: true\n---\n" + PROFILE,
            "private associate": CLEARED + PROFILE + "\nInformant: Wilhelmina Stroud.\n",
        }
        root = self.scratch()
        for label, text in cases.items():
            with self.subTest(label):
                (root / "profiles/harold-testerman.md").write_text(text, encoding="utf-8")
                summary, texts, _ = self.build(root)
                self.assertEqual(["P-0004"], [p["person_id"] for p in summary["profiles_withheld"]])
                page = texts["tree.html"]
                self.assertNotIn("He was a fair man", page)
                self.assertIn('data-view="profiles" hidden>', page)

    def test_text_that_names_the_living_is_withheld_whole(self):
        root = self.scratch()
        edit(root, "people/P-0005.json", lambda p: p.update(
            legacy_summary="Mother of ROWAN  J. TESTERMAN, born 9 June 1960.", warm_with="Ask Testerman, Rowan",
            events=[*p["events"], event("RESI", "1955", 1955, description="With ROWAN  J. TESTERMAN")]))
        edit(root, "meta.json", lambda m: m.update(title="Genealogy of Quincy Testerman"))
        _, texts, _ = self.build(root)
        self.assertAbsent(["9 June 1960", "ROWAN"], texts)
        self.assertIn(build_site.WITHHELD, texts["tree.html"])
        self.assertIn("<h1>Family History Archive</h1>", texts["tree.html"])

    def test_indirect_routes_to_the_living(self):
        """A name kept on a merged record, a private source's address, and a living couple's family."""
        root = self.scratch()
        edit(root, "people/P-0013.json", lambda p: p.update(merged_into="P-0001", name={"full": "Quillon Vandermeer"}))
        edit(root, "families/F-0002.json", lambda f: f["partners"][0].update(person_id="P-0004"))
        edit(root, "people/P-0005.json", lambda p: p.update(legacy_summary="See Quillon Vandermeer's scrapbook."))
        edit(root, "sources/S-0002.json", lambda s: s.update(url="https://news.example.org/obit/77"))
        (root / "profiles/harold-testerman.md").write_text(
            CLEARED + PROFILE + "\nHis [obituary](https://news.example.org/obit/77).\n", encoding="utf-8")
        append(root, "searches", id="Q-0099", target_ids=["F-0001"], host="example.org", collection="licence 5521",
               outcome="blocked")
        _, texts, _ = self.build(root)
        self.assertAbsent(["Quillon", "Vandermeer", "obit/77", "licence 5521"], texts)
        self.assertIn("He was a fair man", texts["tree.html"])

    def test_family_surnames_are_not_mistaken_for_the_living(self):
        """A living person's middle name is often a family surname, and so is the title."""
        root = self.scratch()
        edit(root, "people/P-0001.json", lambda p: p["name"].update(
            given="Quincy Brandt", full="Quincy Brandt Testerman"))
        edit(root, "meta.json", lambda m: m.update(title="Testerman-Brandt Family Archive"))
        self.assertIn("<h1>Testerman-Brandt Family Archive</h1>", self.build(root)[1]["tree.html"])

    def test_handoff_drops_searches_about_the_living(self):
        text = self.text["human-handoff.md"]
        self.assertNotIn("Birth index", text)
        self.assertNotIn("about the letters", text)
        self.assertIn("leaf-n41", text)

    def test_output_outside_the_project_carries_its_own_public_media(self):
        root = self.scratch()
        out = root.parent / "elsewhere"
        build_site.build_all(root, out, clean=True)
        copied = sorted(p.name for p in out.rglob("*.png"))
        self.assertEqual(["1944 plant #2.png", "1944-harold-portrait.png"], copied)
        tree = json.loads((out / "exports/tree.json").read_text())
        for item in tree["media"]:
            self.assertTrue((out / item["path"]).is_file(), item["path"])
        # A file that later becomes private leaves the shared folder; the user's own files stay.
        (out / "keep.png").write_bytes(PNG)
        edit(root, "sources/S-0001.json", lambda s: s["files"][0].update(mentions_living=True))
        build_site.build_all(root, out, clean=True)
        self.assertEqual(["1944 plant #2.png", "keep.png"], sorted(p.name for p in out.rglob("*.png")))

    def test_final_check_stops_a_leak_before_writing(self):
        root = self.scratch()
        with mock.patch.object(build_site, "render_handoff", return_value="Rowan Testerman\n"):
            with self.assertRaises(build_site.PrivacyError) as caught:
                build_site.build_all(root, clean=True)
        self.assertNotIn("Rowan", str(caught.exception))
        self.assertFalse((root / "exports/clean").exists())
        self.assertEqual([], list((root / "exports").iterdir()))  # no staging folder is left behind


class ReviewTests(BuildCase):
    """Targeted regression tests for clean-build redaction and edge cases."""

    assertAbsent = CleanBuildTests.assertAbsent

    @classmethod
    def setUpClass(cls):
        year = mock.patch.object(build_site, "CURRENT_YEAR", 2026)
        year.start()
        cls.addClassCleanup(year.stop)

    def person(self, tree, pid):
        return next(p for p in tree["people"] if p["id"] == pid)

    def add_living_wife(self, root):
        """George (dead) marries Zelda (living): F-0007, with one dead child."""
        records = {
            "people/P-0014": person(14, "Zelda", "Quist", "F", "living", [event("BIRT", "1931", 1931)],
                                    spouses=["F-0007"], living=True),
            "people/P-0015": person(15, "Otis", "Testerman", "M", "cold", [event("DEAT", "1970", 1970)],
                                    [("F-0007", "birth", "candidate", None)]),
            "families/F-0007": family(7, [("P-0007", "husband"), ("P-0014", "wife")], [("P-0015", "birth", "candidate")],
                                      [event("MARR", "1949", 1949, "Reno, Nevada")]),
        }
        for name, record in records.items():
            (root / f"data/{name}.json").write_text(json.dumps(record), encoding="utf-8")
        edit(root, "people/P-0007.json", lambda p: p["spouse_families"].append("F-0007"))

    # 1. file privacy

    def test_file_privacy_matrix(self):
        portrait = "1944-harold-portrait.png"
        for shown, source_flag, file in [
            (False, False, {"mentions_living": None}), (False, False, {"mentions_living": "unknown"}),
            (False, "unknown", {"mentions_living": False, "kind": "scan"}),
            (False, True, {"mentions_living": False, "kind": "scan"}),
            (True, True, {"mentions_living": False, "kind": "crop"}),
            (False, True, {"mentions_living": False, "kind": "crop", "person_ids": ["P-0004", "P-0001"]}),
            (True, False, {"mentions_living": False, "kind": "scan"}),
        ]:
            with self.subTest(source=source_flag, file=file):
                root = self.scratch()
                def change(record):
                    record["mentions_living"] = source_flag
                    record["files"][0].update(file)
                    if file["mentions_living"] is None:
                        del record["files"][0]["mentions_living"]
                edit(root, "sources/S-0001.json", change)
                summary, texts, _ = self.build(root)
                self.assertIs(shown, portrait in texts["tree.html"])
                self.assertIs(shown, bool(list(Path(summary["out"]).rglob(portrait))))

    def test_one_private_reference_locks_the_file_everywhere(self):
        folder = "sources/testerman/"
        real = "1944-harold-portrait.png"
        def symlink(root):
            (root / folder / "alias.png").symlink_to(real)
            return folder + "alias.png"
        def hardlink(root):
            os.link(root / folder / real, root / folder / "alias.png")
            return folder + "alias.png"
        for label, path in {
            "same path": lambda root: folder + real, "other spelling": lambda root: f"./{folder}/{real}",
            "absolute": lambda root: str(root / folder / real), "symlink": symlink, "hard link": hardlink,
        }.items():
            with self.subTest(label):
                root = self.scratch()
                entry = {"path": path(root), "kind": "scan", "mentions_living": True}
                edit(root, "sources/S-0002.json", lambda s: s["files"].append(entry))
                summary, texts, _ = self.build(root)
                self.assertNotIn(real, texts["tree.html"])
                self.assertEqual(["1944 plant #2.png"], [p.name for p in Path(summary["out"]).rglob("*.png")])

    # 2. partnerships of the living

    def test_no_partnership_of_a_living_person(self):
        root = self.scratch()
        self.add_living_wife(root)
        _, texts, tree = self.build(root)
        self.assertEqual([["P-0008"]], [m["partner_ids"] for m in self.person(tree, "P-0007")["marriages"]])
        living = {p["id"] for p in tree["people"] if p["living"]}
        self.assertIn("P-0014", living)
        for record in tree["people"]:
            if record["living"]:
                self.assertEqual([], record["marriages"])
            for marriage in record["marriages"]:
                self.assertFalse(living & set(marriage["partner_ids"]))
            self.assertNotRegex(record["relation"], r"^(spouse|step)" if record["living"] else r"^spouse")
        self.assertEqual("other relative", self.person(tree, "P-0014")["relation"])
        self.assertAbsent(["F-0007", "F-0001", "Reno", "1949", "Quist"], texts)
        # Ancestry stays: a dead child still has both parents, one of them redacted.
        self.assertEqual({"P-0007", "P-0014"}, {p["person_id"] for p in self.person(tree, "P-0015")["parents"] if not p["inferred"]})
        self.assertEqual(["P-0002", "P-0003"], [p["person_id"] for p in self.person(tree, "P-0001")["parents"]])
        row = next(r for r in texts["genealogy.md"].splitlines() if r.startswith("| [Otis"))
        self.assertNotIn("Living", row)
        _, _, full = self.build(root, clean=False)
        self.assertEqual({"P-0008", "P-0014"}, {i for m in self.person(full, "P-0007")["marriages"] for i in m["partner_ids"]})

    def test_living_step_parent_and_one_sided_spouse_link(self):
        root = self.scratch()
        self.add_living_wife(root)
        link = {"family_id": "F-0007", "pedigree": "step", "confidence": "confirmed", "decision_id": None}
        edit(root, "people/P-0004.json", lambda p: p["parent_families"].append(link))
        edit(root, "people/P-0003.json", lambda p: p["spouse_families"].append("F-0002"))  # F-0002 does not list her
        _, _, tree = self.build(root)
        self.assertEqual({"P-0007", "P-0008"}, {p["person_id"] for p in self.person(tree, "P-0004")["parents"]})
        self.assertEqual([], self.person(tree, "P-0003")["marriages"])

    # 3. free text, profile markers, title

    def test_unreviewed_text_is_withheld(self):
        root = self.scratch()
        for name in ("people/P-0004.json", "people/P-0009.json"):
            edit(root, name, lambda p: p.update(
                warm_with="zq-warm daughter b. 4 Oct 1988", legacy_summary="zq-legacy", notes=["zq-person"]))
        edit(root, "people/P-0004.json", lambda p: p["events"][0].update(notes="zq-event"))
        edit(root, "families/F-0004.json", lambda f: f.update(notes=["zq-family"]))
        edit(root, "meta.json", lambda m: m.update(human_handoff_notes=["zq-meta"]))
        append(root, "searches", id="Q-0050", target_ids=["P-0008"], host="zhost.org", outcome="blocked",
               query="zq-query", coverage="zq-coverage", notes="zq-reason", reopen_if="zq-reopen")
        append(root, "decisions", id="D-0002", target="edge:P-0009->F-0006", ruling="tentative",
               confidence="candidate", rationale="zq-rationale")
        _, texts, _ = self.build(root)
        self.assertAbsent(["zq-", "1988", "Same street in 1940"], texts)
        self.assertIn("zhost.org", texts["human-handoff.md"])
        self.assertNotIn("No next step is recorded", texts["genealogy.md"])
        full = "".join(self.build(root, clean=False)[1].values())
        for word in ("warm", "legacy", "person", "event", "family", "meta", "query", "coverage", "reason", "reopen", "rationale"):
            self.assertIn(f"zq-{word}", full)

    def test_profile_needs_an_affirmative_marker(self):
        front = lambda *lines: "---\n" + "\n".join(lines) + "\n---\n" + PROFILE
        kept = {
            "bare": front("mentions_living: false"), "double": front('mentions_living: "false"'),
            "single": front("title: x", "mentions_living: 'false'  # checked"), "case": front("Mentions_Living: False"),
            "header": PROFILE.replace("\n\n", "\n\n**mentions_living:** false\n\n", 1),
            "comment": "<!-- mentions_living: false -->\n" + PROFILE,
        }
        withheld = {
            "none": PROFILE, "other keys": front("title: x"), "unknown": front('mentions_living: "unknown"'),
            "true": front('mentions_living: "true"'), "single unknown": front("mentions_living: 'unknown'"),
            "bare true": front("mentions_living: true"), "empty": front("mentions_living:"),
            "both": front("mentions_living: false", "mentions_living: 'true'"),
            "quoted private": front("mentions_living: false", 'private: "yes"'),
            "later": front("mentions_living: false") + '\nmentions_living: "unknown"\n',
            "too late": PROFILE + "\nmentions_living: false\n",
            "nested": front("images:", "  - mentions_living: false"),
            "names": front("mentions_living: false") + "\nGrandfather of Quincy Testerman.\n",
        }
        root = self.scratch()
        for texts, expected in ((kept, []), (withheld, ["P-0004"])):
            for label, text in texts.items():
                with self.subTest(label):
                    (root / "profiles/harold-testerman.md").write_text(text, encoding="utf-8")
                    summary, built, _ = self.build(root)
                    self.assertEqual(expected, [p["person_id"] for p in summary["profiles_withheld"]])
                    self.assertIs(not expected, "He was a fair man" in built["tree.html"])

    def test_clean_title(self):
        for meta, expected in [
            ({"title": "Quincy Testerman's line", "clean_title": "Testerman Archive"}, "Testerman Archive"),
            ({"title": "Quincy Testerman's line", "clean_title": "For Rowan"}, "Family History Archive"),
            ({"title": "Quincy Testerman's line"}, "Family History Archive"),
            ({"title": "Testerman Family", "clean_title": "Other"}, "Testerman Family"),
        ]:
            with self.subTest(meta):
                root = self.scratch()
                edit(root, "meta.json", lambda m: m.update(meta))
                _, texts, tree = self.build(root)
                self.assertEqual(expected, tree["title"])
                self.assertAbsent(["Quincy", "Rowan"], texts)

    # 4. conflicts

    def test_conflicts_drop_claims_that_are_not_cleared(self):
        root = self.scratch()
        edit(root, "people/P-0013.json", lambda p: p.update(merged_into="P-0002"))
        edit(root, "families/F-0002.json", lambda f: f["partners"][0].update(person_id="P-0004"))
        claim = lambda n, sid, pid, value, **more: append(
            root, "claims", id=f"C-{n:04d}", source_id=sid, person_id=pid, persona_name="someone", field="birth",
            value=value, read_method="index", **more)
        claim(20, "S-0004", "P-0004", "zq-public 1919")
        claim(21, "S-0004", "P-0013", "zq-merged into a living man")
        claim(22, "S-0003", "P-0004", "zq-unknown source")
        claim(23, "S-0004", None, "zq-no subject")
        claim(24, "S-0777", "P-0004", "zq-no source")
        claim(25, "S-0004", "P-0001", "zq-living")
        claim(26, "S-0002", "P-0007", "zq-private 1801")
        items = ["C-0020", "C-0021", {"claim_id": "C-0022", "value": "zq-object"}, "C-0023", "C-0024", "C-0025",
                 "C-0999", "zq-free text", {"value": "zq-loose"}, {"claim_ids": ["C-0020", "C-0025"]}]
        edit(root, "people/P-0004.json", lambda p: p["events"][0].update(conflicts=items))
        edit(root, "people/P-0005.json", lambda p: p["events"][0].update(conflicts=["C-0025"]))
        _, texts, tree = self.build(root)
        self.assertEqual({"zq-public"}, set(re.findall(r"zq-\w+", "".join(texts.values()))))
        self.assertAbsent(["C-0999"], texts)
        self.assertEqual(["zq-public 1919 (S-0004, index)"], self.person(tree, "P-0004")["events"][0]["conflicts"])
        self.assertNotIn("P-0005", [c["person_id"] for c in tree["conflicts"]])

    # 5. associates and searches

    def test_associates_and_searches_check_everyone_involved(self):
        root = self.scratch()
        row = lambda n, name, people: append(
            root, "associates", id=f"AS-{n:04d}", associate_name=name, category="neighbor", event_context="",
            person_ids=people, source_ids=[], mentions_living=False)
        edit(root, "people/P-0012.json", lambda p: p.update(merged_into="P-0011"))
        row(10, "Zq Mixed", ["P-0004", "P-0001"])
        row(11, "Zq Merged", ["P-0012"])
        row(12, "Zq Dangling", ["P-0777"])
        row(13, "Zq Fine", ["P-0004"])
        for number, targets in enumerate([["F-0002"], [], None, ["X-1"], ["P-0004", "F-0001"], ["F-0003"], ["F-0005"]], 60):
            append(root, "searches", id=f"Q-{number:04d}", target_ids=targets, host="h.org", outcome="blocked",
                   collection=f"zq-{number}")
        _, texts, tree = self.build(root)
        self.assertEqual(["Otto Kramer", "Zq Fine"], [a["name"] for a in tree["associates"]])
        self.assertAbsent(["Zq Mixed", "Zq Merged", "Zq Dangling"], texts)
        # F-0002 has dead partners and a living child; F-0003 a living stepchild; F-0005 nobody living.
        self.assertEqual(["zq-66"], re.findall(r"zq-\d+", texts["human-handoff.md"]))

    # 6. merges

    def test_a_living_record_makes_its_whole_merge_chain_living(self):
        root = self.scratch()
        for number, name, living, target in [
            (20, "Zebulon Quartz", False, "P-0021"), (21, "Xanthe Quill", True, "P-0009"),
            (30, "Yorick Umber", True, "P-0031"), (31, "Ulric Vane", False, "P-0030"),
        ]:
            given, surname = name.split()
            record = person(number, given, surname, "M", living=living, merged_into=target)
            (root / f"data/people/P-{number:04d}.json").write_text(json.dumps(record), encoding="utf-8")
        edit(root, "people/P-0005.json", lambda p: p["events"].extend(
            event("RESI", "1950", 1950, description=f"With {who}")
            for who in ("Zebulon Quartz", "Xanthe Quill", "Yorick Umber", "Ulric Vane")))
        summary, texts, tree = self.build(root)
        amos = self.person(tree, "P-0009")
        self.assertEqual(("Living", True), (amos["name"], amos["living"]))
        self.assertAbsent(["Amos", "Zebulon", "Quartz", "Xanthe", "Yorick", "Ulric"], texts)
        self.assertIn("merged in a loop", " ".join(summary["warnings"]))

    # 7. paths

    def test_unsafe_media_paths_are_refused(self):
        root = self.scratch()
        outside = root.parent / "outside"
        outside.mkdir()
        (outside / "secret.png").write_bytes(PNG)
        (root / "secret.png").write_bytes(PNG)
        (root / "sources/escape.png").symlink_to(outside / "secret.png")
        (root / "sources/linked").symlink_to(outside)
        (root / "sources/inside.png").symlink_to(root / "sources/testerman/1944-harold-portrait.png")
        paths = [
            str(root / "sources/testerman/1944-harold-portrait.png"), "sources/../secret.png", "../outside/secret.png",
            "secret.png", "data/meta.json", "javascript:alert(1)//x.png", "https://example.org/x.png", "file:sources/x.png",
            " data:image/png,x.png", "sources/testerman", "sources/testerman/", "sources/escape.png",
            "sources/linked/secret.png", "sources\\..\\secret.png", "sources/a\nb.png", "//example.org/x.png", ".",
        ]
        store = build_site.Store(root)
        for path in paths:
            self.assertIsNone(store.local_file(path)[0], path)
        for path in ("sources/inside.png", "./sources/testerman/1944 plant #2.png", "sources/not-there-yet.png"):
            self.assertIsNotNone(store.local_file(path)[0], path)
        edit(root, "sources/S-0004.json", lambda s: s.update(
            files=[{"path": p, "kind": "scan", "mentions_living": False} for p in paths]))
        edit(root, "people/P-0005.json", lambda p: p.update(profile_path="sources/linked/secret.png"))
        edit(root, "people/P-0007.json", lambda p: p.update(profile_path="data/meta.json"))
        for clean in (False, True):
            summary, _, tree = self.build(root, clean=clean)
            self.assertEqual([], [m["path"] for m in tree["media"] if m["source_id"] == "S-0004"])
            self.assertEqual(["P-0004"], [p["person_id"] for p in tree["profiles"]])
            self.assertIn("has a URI scheme", " ".join(summary["warnings"]))

    def test_links_in_a_profile_stay_inside_the_media_folders(self):
        root = self.scratch()
        (root / "profiles/harold-testerman.md").write_text(
            CLEARED + "# H\n\n[zq](../data/meta.json) [zq](../../x.png) [zq](/etc/hosts) [zq](%6aavascript:alert(1)) "
            "[ok](../sources/testerman/1944-harold-portrait.png)\n", encoding="utf-8")
        page = self.build(root, clean=False)[1]["tree.html"]
        article = page[page.index('<article class="prose"'):page.index("</article>")]
        self.assertEqual(["./sources/testerman/1944-harold-portrait.png"], re.findall(r'href="([^"]*)"', article))

    def test_media_urls_are_encoded_by_segment(self):
        self.assertEqual("./sources/a%3Ab%20%232%3F.png", build_site._encoded("./sources/a:b #2?.png"))
        for path in ("javascript:alert(1)", "data:x", "/etc/hosts", "//example.org"):
            self.assertEqual("", build_site._encoded(path))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_viewer_urls_and_click_targets(self):
        """Runs the page's own url() and its first click line, with a stand-in for the DOM."""
        encode = re.search(r"const url = p => \{.*?\n\};", build_site._JS, re.S).group(0)
        target = re.search(r"const t = (e\.target\.closest.*?);\n", build_site._JS).group(1)
        script = encode + """
const cases = ['./sources/a:b #2?.png', 'sources/x.png', '../s/x.png', 'javascript:alert(1)', ' data:x', '//h/x', ''].map(url);
const node = (kinds, parent) => ({kinds, parent, closest(s) { const want = s.split(', ');
  for (let n = this; n; n = n.parent) if (n.kinds.some(k => want.includes(k))) return n; return null; }});
const button = node(['button', '[data-src]']), image = node(['img'], button), plain = node(['img']);
const pick = e => """ + target + """;
console.log(JSON.stringify([cases, pick({target: image}) === button, pick({target: plain}) === plain]));"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertEqual(
            [["./sources/a%3Ab%20%232%3F.png", "./sources/x.png", "../s/x.png", "", "", "", ""], True, True], json.loads(out))

    # 8. entity files

    def test_duplicate_ids_and_misnamed_files_stop_the_build(self):
        for folder, name in (("people", "P-0004"), ("families", "F-0002"), ("sources", "S-0001")):
            with self.subTest(folder):
                root = self.scratch()
                data = root / "data" / folder
                copy = data / f"{name[:2]}0099.json"
                copy.write_text((data / f"{name}.json").read_text(encoding="utf-8"), encoding="utf-8")
                with self.assertRaises(build_site.BuildError) as caught:
                    build_site.build_all(root)
                self.assertIn(f"{name}.json", str(caught.exception))
                self.assertIn(copy.name, str(caught.exception))
                (data / f"{name}.json").unlink()  # now only the name is wrong
                with self.assertRaisesRegex(build_site.BuildError, rf"0099\.json holds ID '{name}'"):
                    build_site.build_all(root)
        root = self.scratch()
        edit(root, "people/P-0004.json", lambda p: p.pop("id"))
        with self.assertRaisesRegex(build_site.BuildError, r"P-0004\.json holds ID None"):
            build_site.build_all(root)

    # 9. lineage

    def test_edge_confidence_and_rejection(self):
        rule = lambda n, ruling, confidence, target="edge:P-0002->F-0002", **more: {
            "id": f"D-{n:04d}", "target": target, "ruling": ruling, "confidence": confidence, "rationale": "x", **more}
        for label, expected, person_side, family_side, decisions in [
            ("both confirmed", "confirmed", "confirmed", "confirmed", []),
            ("weaker child entry", "probable", "confirmed", "probable", []),
            ("silent child entry", "candidate", "confirmed", None, []),
            ("silent person entry", "candidate", None, "confirmed", []),
            ("tentative", "candidate", "confirmed", "confirmed", [rule(10, "tentative", "candidate")]),
            ("superseded", "confirmed", "confirmed", "confirmed",
             [rule(10, "tentative", "candidate"), rule(11, "accept", "confirmed", supersedes="D-0010")]),
            ("latest wins", "confirmed", "confirmed", "confirmed", [rule(10, "reject", "confirmed"), rule(11, "accept", "confirmed")]),
            ("rejected", None, "confirmed", "confirmed", [rule(10, "accept", "confirmed"), rule(11, "reject", "confirmed")]),
            ("latest by date", None, "confirmed", "confirmed",
             [rule(10, "reject", "confirmed", decided_at="2026-02-01"), rule(11, "accept", "confirmed", decided_at="2026-01-01")]),
            ("rejection reversed", "confirmed", "confirmed", "confirmed",
             [rule(10, "reject", "confirmed"), rule(11, "accept", "confirmed", supersedes="D-0010")]),
        ]:
            with self.subTest(label):
                root = self.scratch()
                edit(root, "people/P-0002.json", lambda p: p["parent_families"][0].update(confidence=person_side))
                edit(root, "families/F-0002.json", lambda f: f["children"][0].update(confidence=family_side))
                for decision in decisions:
                    append(root, "decisions", **decision)
                _, _, tree = self.build(root, clean=False)
                slots = {s["n"]: s["link"] for s in tree["slots"]}
                self.assertEqual(expected, slots.get(4))

    def test_only_the_surest_birth_family_fills_the_line(self):
        root = self.scratch()
        rival = {"family_id": "F-0003", "pedigree": "birth", "confidence": "probable", "decision_id": None}
        edit(root, "people/P-0002.json", lambda p: p.update(parent_families=[rival, p["parent_families"][0]]))
        edit(root, "families/F-0002.json", lambda f: f["partners"].pop())  # leaves the mother's slot open
        summary, _, tree = self.build(root, clean=False)
        slots = {s["n"]: s["person_id"] for s in tree["slots"]}
        self.assertEqual("P-0004", slots[4])
        self.assertNotIn(5, slots)  # not filled from the rival family
        self.assertIn("P-0002 has 2 accepted birth families; the tree follows F-0002, not F-0003", summary["warnings"])
        append(root, "decisions", id="D-0020", target="edge:P-0002->F-0003", ruling="reject", confidence="confirmed", rationale="x")
        self.assertNotIn("accepted birth families", " ".join(self.build(root, clean=False)[0]["warnings"]))

    def test_link_only_the_family_lists_is_not_followed(self):
        root = self.scratch()
        edit(root, "people/P-0002.json", lambda p: p["parent_families"].pop(0))
        summary, _, tree = self.build(root, clean=False)
        self.assertEqual([1, 2, 3], [s["n"] for s in tree["slots"]])
        self.assertIn("P-0004", [p["person_id"] for p in self.person(tree, "P-0002")["parents"]])
        self.assertIn("F-0002 lists P-0002 as a child", " ".join(summary["warnings"]))

    def test_parent_shared_with_an_unfollowed_family_keeps_the_slot(self):
        root = self.scratch()
        # F-0002 is only listed by the family, sorts first, and shares Edith with F-0003.
        edit(root, "people/P-0002.json", lambda p: p.update(parent_families=[
            {"family_id": "F-0003", "pedigree": "birth", "confidence": "candidate", "decision_id": None}]))
        _, _, tree = self.build(root, clean=False)
        self.assertEqual({4: "P-0006", 5: "P-0005"}, {s["n"]: s["person_id"] for s in tree["slots"] if s["n"] in (4, 5)})

    def test_adoptive_parents_are_shown_but_not_numbered(self):
        root = self.scratch()
        edit(root, "people/P-0007.json", lambda p: p["parent_families"][0].update(pedigree="adopted"))
        _, _, tree = self.build(root, clean=False)
        self.assertEqual([1, 2, 3, 4, 5, 8, 9], [s["n"] for s in tree["slots"]])
        self.assertEqual("father", self.person(tree, "P-0007")["parents"][0]["slot"])
        self.assertIn("adoptive parent", self.person(tree, "P-0009")["relation"])

    def test_merge_loop_on_the_proband_does_not_hang(self):
        root = self.scratch()
        edit(root, "people/P-0001.json", lambda p: p.update(merged_into="P-0013"))
        edit(root, "people/P-0013.json", lambda p: p.update(merged_into="P-0001"))
        summary, _, tree = self.build(root, clean=False)
        self.assertEqual([], tree["slots"])
        self.assertIn("merged in a loop", " ".join(summary["warnings"]))

    # 10. staged publication

    def test_clean_build_has_its_own_folder(self):
        root = self.scratch()
        build_site.build_all(root)
        before = (root / "tree.html").read_bytes()
        summary = build_site.build_all(root, clean=True)
        self.assertEqual(str(root / "exports/clean"), summary["out"])
        self.assertEqual(before, (root / "tree.html").read_bytes())
        self.assertEqual(["ancestors.csv", "clean", "tree.json"], sorted(p.name for p in (root / "exports").iterdir()))

    def test_failed_clean_build_leaves_the_last_one_alone(self):
        root = self.scratch()
        out = Path(build_site.build_all(root, clean=True)["out"])
        snapshot = lambda: {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
        before, replace, calls = snapshot(), os.replace, []
        edit(root, "sources/S-0001.json", lambda s: s["files"][0].update(mentions_living=True))

        def failing(old, new):
            if Path(new) == out / "associates.md" and not calls:
                calls.append(new)
                raise OSError("disk full")
            replace(old, new)

        real_stage = build_site.Media.stage
        def stray(media, folder):
            real_stage(media, folder)
            (folder / "tree-media/extra.png").write_bytes(PNG)

        for label, patch, error in [
            ("leak", mock.patch.object(build_site, "render_handoff", return_value="Rowan Testerman\n"), build_site.PrivacyError),
            ("stray file", mock.patch.object(build_site.Media, "stage", stray), build_site.PrivacyError),
            ("failed move", mock.patch.object(build_site.os, "replace", failing), OSError),
        ]:
            with self.subTest(label), patch, self.assertRaises(error):
                build_site.build_all(root, clean=True)
            self.assertEqual(before, snapshot(), label)
            self.assertEqual(["clean"], [p.name for p in (root / "exports").iterdir()], label)
        build_site.build_all(root, clean=True)
        self.assertNotIn("1944-harold-portrait.png", [p.name for p in out.rglob("*")])

    def test_media_folder_someone_else_made_is_not_replaced(self):
        root = self.scratch()
        own = root / "exports/clean/tree-media/mine.png"
        own.parent.mkdir(parents=True)
        own.write_bytes(PNG)
        with self.assertRaisesRegex(build_site.BuildError, "not made by this script"):
            build_site.build_all(root, clean=True)
        self.assertTrue(own.exists())

    # 11. lightbox

    def test_click_handler_looks_for_data_src_first(self):
        self.assertRegex(build_site._JS, r"const t = e\.target\.closest\('\[data-src\]'\) \|\| e\.target\.closest\('button, a, img")

    def test_handoff_drops_superseded_searches(self):
        root = self.scratch()
        append(root, "searches", id="Q-0200", target_ids=["P-0004"], host="archive.org",
               collection="Reel 100", query="ED 1", outcome="incomplete", resume_cursor="leaf n10")
        append(root, "searches", id="Q-0201", target_ids=["P-0004"], host="archive.org",
               collection="Reel 100", query="ED 1 resumed", outcome="found", supersedes=["Q-0200"])
        append(root, "searches", id="Q-0202", target_ids=["P-0004"], host="archive.org",
               collection="Reel 200", query="ED 2", outcome="incomplete", resume_cursor="leaf n20")
        append(root, "searches", id="Q-0203", target_ids=["P-0004"], host="archive.org",
               collection="Reel 200 follow-up", query="ED 2", outcome="found", notes="Closed Q-0202.")
        _, texts, _ = self.build(root, clean=False)
        handoff = texts["human-handoff.md"]
        self.assertNotIn("Q-0200", handoff)
        self.assertNotIn("Q-0202", handoff)


class RuleTests(unittest.TestCase):
    def test_living_rule(self):
        born = lambda year, *more: {"living": False, "status": "partial", "events": [event("BIRT", None, year), *more]}
        for expected, record in [
            (True, born(1917)), (False, born(1916)), (False, born(1960, event("BURI"))),
            (True, {"living": True, "events": [event("DEAT", None, 1900)]}), (True, {"status": "living"}),
            (False, {"living": False, "events": []}), (True, born(1950, event("CHR", None, 1951))),
            (True, {"events": [event("BAPM", "BEF 12 MAY 1950")]}),
        ]:
            self.assertIs(expected, build_site.is_living(record, 2026), record)

    def test_media_rule_fails_closed(self):
        for expected, file, record in [
            (True, {}, False), (True, {"mentions_living": None}, False), (True, {"mentions_living": "unknown"}, False),
            (True, {"mentions_living": True}, False), (True, {"mentions_living": "unknown", "kind": "crop"}, False),
            (True, {"kind": "crop"}, False), (True, {"mentions_living": 0}, False),
            (True, {"mentions_living": False, "kind": "scan"}, "unknown"), (True, {"mentions_living": False}, True),
            (True, {"mentions_living": False}, None), (False, {"mentions_living": False}, False),
            (False, {"mentions_living": False, "kind": "crop"}, True),
            (False, {"mentions_living": False, "kind": "crop"}, "unknown"),
        ]:
            self.assertIs(expected, build_site.is_media_private(file, {"mentions_living": record}), (file, record))

    def test_relation_labels(self):
        expected = {1: "proband", 2: "father", 3: "mother", 5: "paternal grandmother", 6: "maternal grandfather",
                    15: "maternal great-grandmother", 16: "paternal 2× great-grandfather"}
        self.assertEqual(expected, {n: build_site.relation_label(n) for n in expected})


if __name__ == "__main__":
    unittest.main()
