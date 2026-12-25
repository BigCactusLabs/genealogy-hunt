#!/usr/bin/env python3
"""Build the generated views of a genealogy project from its canonical ``data/`` store.

Reads ``<root>/data/`` (see ``references/schema.md``) and writes, deterministically:

    <out>/tree.html                 offline single-file viewer
    <out>/genealogy.md              master summary
    <out>/associates.md             FAN-club index
    <out>/human-handoff.md          queue of work only a human can do
    <out>/exports/tree.json         structured payload behind the viewer
    <out>/exports/ancestors.csv     one row per direct-line ancestor

Standard library only, and no imports from sibling modules. ``gen.py`` calls::

    build_all(root, out_dir=None, clean=False, title=None) -> dict

``clean=True`` produces a shareable copy, by default in ``<root>/exports/clean/``. It fails
closed: living people keep only their pedigree slot and no partner, media that may show a living
person is left out, research notes nobody has cleared are dropped, any other text that names a
living person is withheld whole, and the finished folder is scanned before it is published.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import html
import io
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote

CURRENT_YEAR = _dt.date.today().year
LIVING_WINDOW = 110
MAX_GENERATION = 48  # keeps Ahnentafel numbers inside JavaScript's exact integer range
HANDOFF_GENERATION = 5
OPEN_GENERATIONS = 4  # how much of the pedigree is unfolded when the page opens

LINK_RANK = {"confirmed": 0, "probable": 1, "candidate": 2}
PEDIGREE_RANK = {"birth": 0, "adopted": 1, "foster": 2, "step": 3}
STATUSES = ("complete", "partial", "low_confidence", "cold", "living")
LINKS = ("confirmed", "probable", "candidate")
CATEGORIES = ("neighbor", "witness", "informant", "burial_lot", "military", "community", "other")
CATEGORY_LABELS = {
    "neighbor": "Neighbors", "witness": "Witnesses", "informant": "Informants",
    "burial_lot": "Shared burial lots", "military": "Military comrades",
    "community": "Community", "other": "Other",
}
HANDOFF_OUTCOMES = {"blocked": "Blocked", "human_only": "Human only", "incomplete": "Incomplete"}
BIRTH_TYPES = ("BIRT", "CHR", "BAPM")
DEATH_TYPES = ("DEAT", "BURI")
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".svg"}
CSV_COLUMNS = (
    "id", "ahnentafel", "generation", "name", "sex", "status", "confidence",
    "effective_confidence", "birth_date", "birth_place", "death_date", "death_place",
    "parents", "warm_with",
)
WITHHELD = "[Withheld: mentions a living person]"
NOTES_LEFT_OUT = "Research notes are left out of this shared copy."
MEDIA_COPY_DIR = "tree-media"
MEDIA_ROOTS = ("sources", "evidence", "profiles", "reports/profiles")
CLEAN_TITLE = "Family History Archive"
_SCHEME = re.compile(r"\s*[a-zA-Z][a-zA-Z0-9+.\-]*:")


class BuildError(Exception):
    """The data store cannot be read well enough to build from."""


class PrivacyError(BuildError):
    """A clean build would have published something private. Nothing was written."""


# --------------------------------------------------------------------------- loading


def _as_list(value):
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise BuildError(f"cannot read {path}: {exc}") from exc


def _read_jsonl(path):
    if not path.is_file():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise BuildError(f"cannot read {path} line {number}: {exc}") from exc
        if not isinstance(row, dict):
            raise BuildError(f"cannot read {path} line {number}: expected an object")
        rows.append(row)
    return rows


def _id_key(value):
    """Sort P-2 before P-10, and stay total for unexpected IDs."""
    text = str(value or "")
    match = re.search(r"(\d+)\s*$", text)
    return (text[: match.start()] if match else text, int(match.group(1)) if match else -1, text)


class Store:
    """Everything under ``data/``, with merged people folded into their survivors."""

    def __init__(self, root):
        self.root = Path(os.path.realpath(root))
        self.warnings = []
        data = self.root / "data"
        if not data.is_dir():
            raise BuildError(f"no data/ directory in {self.root}")
        meta_path = data / "meta.json"
        self.meta = _read_json(meta_path) if meta_path.is_file() else {}
        if not isinstance(self.meta, dict):
            raise BuildError(f"cannot read {meta_path}: expected an object")
        everyone = self._entities(data / "people", "P")
        self.families = self._entities(data / "families", "F")
        self.sources = self._entities(data / "sources", "S")
        self.claims = {c["id"]: c for c in _read_jsonl(data / "claims.jsonl") if c.get("id")}
        self.decisions = _read_jsonl(data / "decisions.jsonl")
        self.searches = _read_jsonl(data / "searches.jsonl")
        self.associates = _read_jsonl(data / "associates.jsonl")
        self.records = everyone  # merged stubs included
        self._merged = {p: r["merged_into"] for p, r in everyone.items() if r.get("merged_into")}
        self.people = {p: r for p, r in everyone.items() if p not in self._merged}
        self._chains = {}  # person ID -> every ID merged with it, in either direction
        for pid, target in self._merged.items():
            joined = self.chain(pid) | self.chain(target)
            self._chains.update(dict.fromkeys(joined, joined))
            if self.resolve(pid) is None:
                self.warn(f"{pid} is merged in a loop or into a missing record, so it is left out")
        superseded = {s for d in self.decisions for s in _as_list(d.get("supersedes"))}
        self.active_decisions = [d for d in self.decisions if d.get("id") not in superseded]

    def _entities(self, folder, prefix):
        """Records by ID. Each file must be named for the one entity it holds."""
        found, origin, misnamed = {}, {}, []
        paths = [p for p in folder.glob("*.json") if not p.name.startswith(".")] if folder.is_dir() else []
        for path in sorted(paths, key=lambda p: _id_key(p.stem)):
            record = _read_json(path)
            if not isinstance(record, dict):
                raise BuildError(f"cannot read {path}: expected an object")
            key = str(record.get("id"))
            if key in origin:
                raise BuildError(f"duplicate ID {key} in {origin[key]} and {path}")
            origin[key], found[key] = path, record
            if record.get("id") != path.stem or not key.startswith(f"{prefix}-"):
                misnamed.append(f"{path} holds ID {record.get('id')!r}; the two must match and start with {prefix}-")
        if misnamed:
            raise BuildError("; ".join(misnamed))
        return found

    def warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)

    def resolve(self, pid):
        """Follow ``merged_into`` to the surviving person, or None if there is none."""
        seen = set()
        while pid in self._merged and pid not in seen:
            seen.add(pid)
            pid = self._merged[pid]
        return pid if pid in self.people else None

    def chain(self, pid):
        """``pid`` and every record merged with it, directly or through others."""
        return self._chains.get(pid, frozenset([pid]))

    def events(self, pid):
        return [e for e in _as_list(self.people[pid].get("events")) if isinstance(e, dict)]

    def source_files(self, source):
        return [f for f in _as_list(source.get("files")) if isinstance(f, dict) and f.get("path")]

    def local_file(self, raw):
        """Check a stored path: (POSIX path under the root, None), or (None, why it is refused).

        Only a plain relative path that stays inside ``MEDIA_ROOTS``, symlinks followed, is
        accepted. A file that does not exist yet passes; a directory or device does not.
        """
        raw = str(raw)
        if not raw.strip() or re.search(r"[\x00-\x1f]", raw):
            return None, "is not a usable path"
        if _SCHEME.match(raw):
            return None, "has a URI scheme"
        if raw.startswith(("/", "\\", "~")):
            return None, "is absolute"
        if ".." in re.split(r"[\\/]", raw):
            return None, "climbs out of its folder"
        rel = posixpath.normpath(raw)
        folders = "/, ".join(MEDIA_ROOTS) + "/"
        if not rel.startswith(tuple(f"{r}/" for r in MEDIA_ROOTS)):
            return None, f"is outside {folders}"
        full = os.path.join(self.root, rel)
        if not os.path.realpath(full).startswith(tuple(os.path.join(self.root, r) + os.sep for r in MEDIA_ROOTS)):
            return None, f"is a link leading outside {folders}"
        if os.path.exists(full) and not os.path.isfile(full):
            return None, "is not a regular file"
        return rel, None

    def physical(self, raw):
        """What a path is on disk, so that links and other spellings of it compare equal."""
        full = os.path.join(self.root, str(raw))
        try:
            info = os.stat(full)
            return info.st_dev, info.st_ino
        except (OSError, ValueError):
            return os.path.normpath(full).casefold()


# --------------------------------------------------------------------------- dates


def event_year(event):
    year = event.get("year")
    if isinstance(year, int) and not isinstance(year, bool):
        return year
    match = re.search(r"\b(1\d{3}|20\d{2})\b", f"{year or ''} {event.get('date') or ''}")
    return int(match.group(1)) if match else None


_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def _event_sort_key(event):
    date = str(event.get("date") or "").upper()
    month = event.get("month")
    if not isinstance(month, int):
        month = next((_MONTHS[w[:3]] for w in re.findall(r"[A-Z]{3,}", date) if w[:3] in _MONTHS), 0)
    day = re.match(r"\s*(\d{1,2})\s+[A-Z]", date)
    order = {"BIRT": 0, "CHR": 1, "BAPM": 1, "DEAT": 8, "BURI": 9}.get(event.get("type"), 5)
    year = event_year(event)
    if year is None:  # undated: births lead, deaths close, the rest sit just before death
        year = {0: 0, 1: 0}.get(order, 9998 if order < 8 else 9999)
    return (year, month, int(day.group(1)) if day else 0, order)


def _first_event(events, types):
    return next((e for t in types for e in events if e.get("type") == t), None)


def _year_text(event):
    year = event_year(event) if event else None
    if year is None:
        return ""
    qualifier = str(event.get("date") or "").upper()
    if re.match(r"\s*(ABT|EST|CAL|CIRCA|C\.|ABOUT|BET|FROM)", qualifier):
        return f"c. {year}"
    if re.match(r"\s*(BEF|BEFORE)", qualifier):
        return f"before {year}"
    if re.match(r"\s*(AFT|AFTER)", qualifier):
        return f"after {year}"
    return str(year)


def lifespan(events, living=False):
    birth = _year_text(_first_event(events, BIRTH_TYPES))
    death = _year_text(_first_event(events, DEATH_TYPES))
    if birth and death:
        return f"{birth}–{death}"
    if birth:
        return f"b. {birth}"
    if death:
        return f"d. {death}"
    return "" if living else "Dates unknown"


# --------------------------------------------------------------------------- privacy


def is_living(person, current_year=None):
    """Living flag, living status, or no death record and born within the last 110 years."""
    current_year = CURRENT_YEAR if current_year is None else current_year
    if person.get("living") is True or person.get("status") == "living":
        return True
    events = [e for e in _as_list(person.get("events")) if isinstance(e, dict)]
    if any(e.get("type") in DEATH_TYPES for e in events):
        return False
    births = [y for e in events if e.get("type") in BIRTH_TYPES for y in [event_year(e)] if y]
    return bool(births) and min(births) > current_year - LIVING_WINDOW


def is_media_private(file, source):
    """True unless the file itself says no living person appears, and its source agrees.

    Only an explicit ``false`` on the file counts; silence and ``"unknown"`` are private. A crop
    can clear itself where its source cannot, because it shows only part of the record.
    """
    if file.get("mentions_living") is not False:
        return True
    return source.get("mentions_living") is not False and file.get("kind") != "crop"


_ALWAYS_LOCAL = r"(?:Users|private/tmp|private/var|var/folders)"
_LOCAL_PATH = re.compile(
    r"(?:file:/{0,2})?(?:[A-Za-z]:)?(?:/" + _ALWAYS_LOCAL + r"|(?<![\w.\-/])(?:/(?:home|tmp|private|Volumes)|~))/"
    r"[^\s\"'`<>()\[\]|]*(?:\\? [^\s\"'`<>()\[\]|/]*/[^\s\"'`<>()\[\]|]*)*"
    r"|[A-Za-z]:\\[^\s\"'`<>()\[\]|]*"
    r"|(?:[\w.\-]+/)*\bnotes/w[\w.\-]*\.md\b"
)
_LOCAL_MARKER = re.compile(r"/" + _ALWAYS_LOCAL + r"/|\bnotes/w[\w.\-]*\.md\b")

_NOT_A_NAME = {"living", "unknown", "private", "unnamed", "infant", "baby", "child", "mr", "mrs", "miss", "dr"}
# Given names that are also ordinary capitalised words, so cannot be matched on their own.
_AMBIGUOUS = set(
    "january february march april may june july august will mark grant bill page art "
    "virginia georgia carolina dakota washington montana florence chester lincoln".split()
)


def _tokens(text):
    return [t for t in re.findall(r"[^\W\d_][\w'’\-]*", str(text or "")) if t]


def _name_forms(person):
    """(full names, given names, nicknames, surnames) under which a person might be mentioned."""
    name = person.get("name") if isinstance(person.get("name"), dict) else {"full": person.get("name")}
    fulls = [str(v).strip() for v in [name.get("full"), *_as_list(name.get("variants"))] if v]
    parts = _tokens(name.get("full"))
    given = _tokens(name.get("given")) or parts[:-1] or parts
    last = [name.get("surname") or (parts[-1] if len(parts) > 1 else None), name.get("maiden")]
    nicknames = [t for n in _as_list(name.get("nicknames")) for t in _tokens(n)[:1]]

    def usable(token):
        return len(token) > 1 and token.lower() not in _NOT_A_NAME

    return (
        [f for f in fulls if any(usable(t) for t in _tokens(f))],
        [t for t in given if usable(t)], [t for t in nicknames if usable(t)],
        [str(s).strip() for s in last if s and str(s).strip().lower() not in _NOT_A_NAME],
    )


def _phrase(text):
    return r"[\s_\-+.]+".join(re.escape(t) for t in re.split(r"[\s_\-+.]+", text.strip()) if t)


class Privacy:
    """Decides what a build may show, and scrubs text in clean builds."""

    def __init__(self, store, clean):
        self.store, self.clean = store, clean
        # One living record makes everything it was merged with living too, aliases included.
        self.living = {pid for pid, p in store.records.items() if is_living(p)}
        if clean:
            self.living |= self._undetermined()
        self.living = {member for pid in self.living for member in store.chain(pid)}
        self._members = self._family_members()
        self.private_paths, self.public_paths = set(), set()
        self.private_urls = {
            str(s["url"]).strip() for s in store.sources.values() if s.get("url") and s.get("mentions_living") is not False}
        locked = set()  # files on disk that some source keeps private, whatever path it used
        for source in store.sources.values():
            for file in store.source_files(source):
                raw = str(file["path"])
                rel, _ = store.local_file(raw)
                private = is_media_private(file, source) or any(
                    self.is_person_private(p) for p in _as_list(file.get("person_ids")))
                if private:
                    locked.add(store.physical(raw))
                if rel:
                    (self.private_paths if private else self.public_paths).add(rel)
                elif private and re.search(r"\w\.\w+$", raw) and not (store.root / raw).is_dir():
                    self.private_paths.add(raw)
        self._compile()
        self.private_paths |= {p for p in self.public_paths if self._names.search(_spaced(p))}
        locked |= {store.physical(p) for p in self.private_paths}
        self.private_paths |= {p for p in self.public_paths if store.physical(p) in locked}
        self.public_paths -= self.private_paths
        public_names = {p.rsplit("/", 1)[-1] for p in self.public_paths}
        self.private_names = sorted(
            {p.rsplit("/", 1)[-1] for p in self.private_paths} - public_names, key=lambda n: (-len(n), n))
        self._private_file = re.compile(
            r"[^\s\"'`<>()\[\]|]*(?:" + "|".join(map(re.escape, self.private_names)) + ")"
        ) if self.private_names else None

    def _undetermined(self):
        """People whose ``living`` flag is absent and whose dates settle nothing.

        The schema requires the flag, so this only catches incomplete records. They count as
        living unless a descendant is old enough to rule it out.
        """
        store, children = self.store, {}
        for family in store.families.values():
            for partner in _as_list(family.get("partners")):
                children.setdefault(store.resolve(partner.get("person_id")), set()).update(
                    store.resolve(c.get("person_id")) for c in _as_list(family.get("children")))
        found = set()
        for pid, person in store.people.items():
            events = store.events(pid)
            if person.get("living") is not None or _first_event(events, DEATH_TYPES):
                continue
            if any(event_year(e) for e in events):
                continue
            queue, seen, old = [pid], {pid, None}, False
            while queue and not old:
                for child in children.get(queue.pop(), ()):
                    if child not in seen:
                        seen.add(child)
                        queue.append(child)
                        birth = _first_event(store.events(child), BIRTH_TYPES)
                        year = event_year(birth) if birth else None
                        old = old or bool(year and year <= CURRENT_YEAR - LIVING_WINDOW + 15)
            if not old:
                found.add(pid)
        return found

    def _family_members(self):
        """Family -> every person ID recorded in it, from either side of the link."""
        members = {
            fid: {e.get("person_id") for key in ("partners", "children") for e in _as_list(family.get(key))}
            for fid, family in self.store.families.items()}
        for pid, person in self.store.records.items():
            links = [l.get("family_id") for l in _as_list(person.get("parent_families"))]
            for fid in links + _as_list(person.get("spouse_families")):
                if fid in members:
                    members[fid].add(pid)
        return members

    def is_person_private(self, pid):
        """Living, or an ID that leads to nobody and so cannot be cleared."""
        pid = self.store.resolve(pid)
        return pid is None or pid in self.living

    def is_target_private(self, target):
        """A search target: a person, or a family with all its partners and children."""
        if target in self._members:
            members = self._members[target]
            return not members or any(self.is_person_private(p) for p in members)
        return self.is_person_private(target)

    def is_associate_private(self, row):
        return row.get("mentions_living") is not False or any(
            self.is_person_private(p) for p in _as_list(row.get("person_ids")))

    def is_claim_private(self, claim):
        """Private unless its subject is known and not living, and its source is cleared."""
        source = self.store.sources.get(claim.get("source_id"))
        return (self.is_person_private(claim.get("person_id")) or source is None or self.is_source_private(source)
                or self.names_living(f"{claim.get('persona_name')} {claim.get('value')}"))

    def is_source_private(self, source):
        if source.get("mentions_living") is not False:
            return True
        return bool(self._names.search(_spaced(f"{source.get('title')} {source.get('citation')}")))

    def _compile(self):
        store = self.store
        dead_full, dead_pairs, dead_tokens, dead_surnames = set(), set(), set(), set()
        for pid, person in store.people.items():
            if pid in self.living:
                continue
            fulls, given, nick, last = _name_forms(person)
            dead_full.update(f.casefold() for f in fulls)
            dead_pairs.update((g.casefold(), s.casefold()) for g in given + nick for s in last)
            dead_surnames.update(s.casefold() for s in last)
            dead_tokens.update(t.casefold() for f in fulls for t in _tokens(f))
            dead_tokens.update(t.casefold() for t in given + nick + last)
            dead_tokens.update(
                t.casefold() for e in store.events(pid) for t in _tokens(e.get("place")))
        partners = {}
        for family in store.families.values():
            ids = [store.resolve(p.get("person_id")) for p in _as_list(family.get("partners"))]
            for pid in ids:
                partners.setdefault(pid, set()).update(i for i in ids if i and i != pid)

        fulls, patterns, bare = set(), set(), set()
        records = [(store.resolve(pid), store.records[pid]) for pid in self.living if pid in store.records]
        for pid, record in records:
            names, given, nick, last = _name_forms(record)
            fulls.update(n for n in names if n.casefold() not in dead_full and len(_tokens(n)) > 1)
            married = [s for other in partners.get(pid, ()) for s in _name_forms(store.people[other])[3]]
            # A middle name that is also a family surname would match the family, not the person.
            middle = [g for g in given[1:] if g.casefold() not in dead_surnames]
            for first in given[:1] + nick + middle:
                for surname in {*last, *married}:
                    if (first.casefold(), surname.casefold()) in dead_pairs:
                        continue
                    a, b = _phrase(first), _phrase(surname)
                    patterns.add(rf"{a}(?:[\s_\-+.]+[\w'’]+){{0,3}}?[\s_\-+.]+{b}")
                    if first not in middle:
                        patterns.add(rf"{b}[\s,_\-+.]+{a}")
            for first in given[:1] + nick:
                if len(first) > 2 and first.casefold() not in dead_tokens | _AMBIGUOUS:
                    bare.add(first)
        for row in store.associates:
            name = str(row.get("associate_name") or "").strip()
            if row.get("mentions_living") is not False and name and name.casefold() not in dead_full:
                if len(_tokens(name)) > 1:
                    fulls.add(name)
        self.full_names = sorted(fulls)
        patterns.update(_phrase(n) for n in fulls)
        joined = [f"(?i:{p})" for p in sorted(patterns)] + [re.escape(b) for b in sorted(bare)]
        self._names = re.compile(r"(?<![\w])(?:" + "|".join(joined) + r")(?![\w])" if joined else r"(?!)")

    def names_living(self, text):
        return bool(self._names.search(str(text or "")) or self._names.search(_spaced(text)))

    def strip_paths(self, text):
        text = _LOCAL_PATH.sub("[local file]", text)
        return self._private_file.sub("[withheld file]", text) if self._private_file else text

    def text(self, value, withheld=WITHHELD):
        """Free text as it may be shown. Clean builds withhold the whole field, not one word."""
        if value is None:
            return ""
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list)) else str(value)
        if not self.clean:
            return value
        return withheld if self.names_living(value) else self.strip_paths(value)

    def url(self, value):
        value = str(value or "").strip()
        if not re.match(r"https?://", value, re.I):
            return ""
        if self.clean and (value in self.private_urls or self.names_living(unquote(value)) or self.strip_paths(value) != value):
            return ""
        return value

    def unreviewed(self, value):
        """Research notes. Nobody has cleared them for sharing, so clean builds drop them."""
        return "" if self.clean else self.text(value)

    def verify(self, outputs):
        """Last check on a clean build, against the finished text of every output."""
        problems = []
        dead = " | ".join(
            f for pid, p in self.store.people.items() if pid not in self.living
            for f in _name_forms(p)[0]).casefold()
        names = [n for n in self.full_names if n.casefold() not in dead]
        paths = [p for p in self.private_paths if "/" in p]
        for label, content in outputs.items():
            text = html.unescape(content)
            folded = text.casefold()
            if _LOCAL_MARKER.search(text):
                problems.append(f"{label}: local machine path")
            if any(n.casefold() in folded for n in names):
                problems.append(f"{label}: living person's name")
            if any(n in text or quote(n) in text for n in [*self.private_names, *paths]):
                problems.append(f"{label}: private media file")
        if problems:
            raise PrivacyError("clean build stopped, nothing written: " + "; ".join(sorted(problems)))


    def verify_staged(self, folder, outputs, media):
        """Read back everything about to be published: the text, and which files are there."""
        texts = {*outputs, f"{MEDIA_COPY_DIR}/manifest.json"}
        expected = texts | {f"{MEDIA_COPY_DIR}/{rel}" for rel in media}
        found = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*") if p.is_symlink() or not p.is_dir()}
        self.verify({name: path.read_text(encoding="utf-8") for name, path in found.items() if name in texts})
        if any(name not in expected or path.is_symlink() for name, path in found.items()) or media - self.public_paths:
            raise PrivacyError("clean build stopped, nothing written: a file was staged that is not public")


def _spaced(text):
    return re.sub(r"[_\-+/.%]+", " ", unquote(str(text or "")))


# --------------------------------------------------------------------------- relationships


def relation_label(n, sex=None):
    """Relation of Ahnentafel number ``n`` to the proband."""
    if n == 1:
        return "proband"
    generation = n.bit_length()
    male = {"M": True, "F": False}.get(sex, n % 2 == 0)
    if generation == 2:
        return "father" if male else "mother"
    base = "grandfather" if male else "grandmother"
    greats = generation - 3
    prefix = "" if greats == 0 else "great-" if greats == 1 else f"{greats}× great-"
    return f"{'maternal' if (n >> (generation - 2)) & 1 else 'paternal'} {prefix}{base}"


def generation_label(generation):
    if generation <= 3:
        return ("Proband", "Parents", "Grandparents")[generation - 1]
    greats = generation - 3
    return "Great-grandparents" if greats == 1 else f"{greats}× great-grandparents"


def _weakest(*values):
    known = [v if v in LINK_RANK else "candidate" for v in values if v]
    return max(known, key=LINK_RANK.get) if known else "candidate"


class Graph:
    """Parent links, the direct line, and everyone beside it."""

    def __init__(self, store, hidden=None):
        """``hidden`` holds the living in a clean build. Their partnerships are not followed."""
        self.store = store
        self.edges = {}       # child -> [edge]
        self.partner_in = {}  # person -> [family id]
        self.private_families = set() if hidden is None else self._partnerships_of(hidden)
        self._link_people()
        # As partner_in, without the families a clean build must not present as a partnership.
        self.spouse_of = {
            pid: [f for f in fids if f not in self.private_families] for pid, fids in self.partner_in.items()}
        self.slots = {}       # Ahnentafel number -> slot
        self.numbers = {}     # person -> [Ahnentafel numbers]
        self._walk()
        self.relations = self._relate()

    def _partnerships_of(self, hidden):
        """Families where a partner, recorded on either side of the link, is hidden or unknown."""
        store = self.store
        pairs = [(fid, p.get("person_id")) for fid, f in store.families.items() for p in _as_list(f.get("partners"))]
        pairs += [(fid, pid) for pid, p in store.records.items() for fid in _as_list(p.get("spouse_families"))]
        return {fid for fid, pid in pairs if store.resolve(pid) is None or store.resolve(pid) in hidden}

    def partners(self, fid):
        out = []
        for partner in _as_list(self.store.families[fid].get("partners")):
            pid = self.store.resolve(partner.get("person_id"))
            if pid and pid not in [p for p, _ in out]:
                out.append((pid, partner.get("role")))
        return out

    def children(self, fid):
        """Children recorded on either side of the link, in family order."""
        ids = [self.store.resolve(c.get("person_id")) for c in _as_list(self.store.families[fid].get("children"))]
        ids += [c for c, edges in self.edges.items() if any(e["family_id"] == fid for e in edges)]
        linked = lambda c: any(e["family_id"] == fid for e in self.edges.get(c, ()))
        return [c for c in dict.fromkeys(ids) if c and linked(c)]

    def edge(self, child, fid):
        return next((e for e in self.edges.get(child, ()) if e["family_id"] == fid), None)

    def _link_people(self):
        store, seen = self.store, {}
        rulings = {}
        for decision in sorted(store.active_decisions, key=lambda d: str(d.get("decided_at") or "")):
            match = re.fullmatch(r"edge:\s*(\S+?)\s*->\s*(\S+)", str(decision.get("target") or ""))
            if match and decision.get("ruling") in ("accept", "reject", "tentative"):
                rulings[(store.resolve(match.group(1)), match.group(2))] = decision  # the latest wins
        for pid, person in store.people.items():
            for link in _as_list(person.get("parent_families")):
                seen.setdefault((pid, link.get("family_id")), []).append(link)
            for fid in _as_list(person.get("spouse_families")):
                if fid in store.families:
                    self.partner_in.setdefault(pid, []).append(fid)
                else:
                    store.warn(f"{pid} lists missing family {fid}")
        for fid, family in store.families.items():
            for link in _as_list(family.get("children")):
                child = store.resolve(link.get("person_id"))
                if child:
                    seen.setdefault((child, fid), []).append(link)
                else:
                    store.warn(f"{fid} lists missing child {link.get('person_id')}")
            for pid, _ in self.partners(fid):
                if fid not in self.partner_in.setdefault(pid, []):
                    self.partner_in[pid].append(fid)
        for (child, fid), links in seen.items():
            if fid not in store.families:
                store.warn(f"{child} lists missing parent family {fid}")
                continue
            ruling = rulings.get((child, fid), {})
            if ruling.get("ruling") == "reject":
                store.warn(f"{child} -> {fid} is rejected by {ruling.get('id')} but still linked; left out")
                continue
            confidence = [l.get("confidence") or "candidate" for l in links]
            if ruling.get("ruling") == "tentative":
                confidence.append(ruling.get("confidence") or "candidate")
            pedigree = next((l["pedigree"] for l in links if l.get("pedigree")), "birth")
            # The person's own record makes a link lineal. One only the family lists is shown, not followed.
            own = any(l.get("family_id") == fid for l in _as_list(store.people[child].get("parent_families")))
            if not own:
                confidence.append("candidate")
                store.warn(f"{fid} lists {child} as a child, but {child} does not list {fid}; not followed in the tree")
            if pedigree == "step" and fid in self.private_families:
                continue  # a step-parent is a partner of a parent, which a clean build does not say
            self.edges.setdefault(child, []).append({
                "child_id": child, "family_id": fid,
                "pedigree": pedigree, "lineal": own and pedigree in ("birth", "adopted"),
                "confidence": _weakest(*confidence),
                "decision_id": ruling.get("id") or next((l["decision_id"] for l in links if l.get("decision_id")), None),
                "rationale": ruling.get("rationale"),
            })
        for edges in self.edges.values():
            edges.sort(key=lambda e: (PEDIGREE_RANK.get(e["pedigree"], 4), LINK_RANK[e["confidence"]], _id_key(e["family_id"])))
            births = [e["family_id"] for e in edges if e["pedigree"] == "birth" and e["lineal"]]
            if len(births) > 1:
                store.warn(f"{edges[0]['child_id']} has {len(births)} accepted birth families; the tree follows "
                           f"{births[0]}, not {', '.join(births[1:])}")

    def parents(self, pid):
        """Every parent figure. One family, the surest birth family, fills the father/mother slots.

        Without a birth family an adoptive one is shown there, but the direct line stops.
        """
        edges = self.edges.get(pid, [])
        lineal = [e for e in edges if e["lineal"]][:1]  # sorted, birth first
        found, slots = {}, {}
        for edge in lineal + [e for e in edges if e not in lineal]:
            undecided = []
            partners = self.partners(edge["family_id"])
            # A recorded role settles the slot before anyone is placed by sex.
            for parent, role in sorted(partners, key=lambda p: p[1] not in ("husband", "father", "wife", "mother")):
                if parent in found or parent == pid:
                    continue
                entry = {
                    "person_id": parent, "slot": None, "pedigree": edge["pedigree"], "inferred": False,
                    "confidence": edge["confidence"], "family_id": edge["family_id"],
                    "decision_id": edge["decision_id"], "note": "",
                }
                found[parent] = entry
                if edge in lineal:
                    sex = self.store.people[parent].get("sex")
                    slot = {"husband": "father", "father": "father", "wife": "mother", "mother": "mother"}.get(
                        role) or {"M": "father", "F": "mother"}.get(sex)
                    if slot and slot not in slots:
                        entry["slot"], slots[slot] = slot, parent
                    else:
                        undecided.append(entry)
                elif edge["pedigree"] == "birth":
                    entry["note"] = "alternative, not followed in the tree"
            for entry in undecided:
                # Same-sex or unsexed partners take whichever slot is free.
                free = next((s for s in ("father", "mother") if s not in slots), None)
                if free:
                    entry["slot"], slots[free] = free, entry["person_id"]
                else:
                    entry["note"] = "alternative, not followed in the tree"
        for slot, parent in sorted(slots.items()):
            for fid in self.spouse_of.get(parent, ()):
                for other, _ in self.partners(fid):
                    if other != parent and other != pid and other not in found:
                        found[other] = {
                            "person_id": other, "slot": None, "pedigree": "step", "inferred": True,
                            "confidence": None, "family_id": fid, "decision_id": None,
                            "note": f"{slot}'s other spouse",
                        }
        return list(found.values())

    def marriages(self, pid):
        def when(fid):
            years = [y for e in _as_list(self.store.families[fid].get("events")) for y in [event_year(e)] if y]
            return (min(years) if years else 9999, _id_key(fid))
        return sorted(dict.fromkeys(self.spouse_of.get(pid, ())), key=when)

    def siblings(self, pid):
        out = {}
        parents = [p for p in self.parents(pid) if p["slot"]]
        own = {p["family_id"] for p in parents}
        own_ids = {p["person_id"] for p in parents}
        for fid in sorted(own, key=_id_key):
            for child in self.children(fid):
                if child != pid:
                    edge = self.edge(child, fid)
                    out.setdefault(child, "full" if edge["pedigree"] == "birth" else edge["pedigree"])
        for parent in parents:
            for fid in self.spouse_of.get(parent["person_id"], ()):
                for child in self.children(fid) if fid not in own else ():
                    if child == pid or child in out:
                        continue
                    theirs = {p["person_id"] for p in self.parents(child) if p["slot"]}
                    out[child] = "half" if theirs & own_ids else "step"
        return out

    def _walk(self):
        proband = self.store.resolve(self.store.meta.get("proband_id"))
        if not proband:
            self.store.warn("meta.json proband_id does not match anyone, so there is no direct line")
            return
        queue = [{
            "n": 1, "person_id": proband, "link": None, "family_id": None, "effective": "confirmed",
            "weak": None, "weak_count": 0, "path": frozenset([proband]),
        }]
        while queue:
            slot = queue.pop(0)
            n = slot["n"]
            self.slots[n] = slot
            self.numbers.setdefault(slot["person_id"], []).append(n)
            if n.bit_length() >= MAX_GENERATION:
                self.store.warn(f"direct line stops at generation {MAX_GENERATION}")
                continue
            for parent in self.parents(slot["person_id"]):
                pid = parent["person_id"]
                if not parent["slot"] or parent["pedigree"] != "birth":
                    continue
                if pid in slot["path"]:
                    self.store.warn(f"{pid} is recorded as their own ancestor through {parent['family_id']}")
                    continue
                link = parent["confidence"]
                weak, count = slot["weak"], slot["weak_count"] + (link != "confirmed")
                if link != "confirmed" and (weak is None or LINK_RANK[link] > LINK_RANK[weak["confidence"]]):
                    weak = {
                        "confidence": link, "child_id": slot["person_id"], "parent_id": pid,
                        "family_id": parent["family_id"], "decision_id": parent["decision_id"],
                    }
                queue.append({
                    "n": 2 * n + (parent["slot"] == "mother"), "person_id": pid, "link": link,
                    "family_id": parent["family_id"], "effective": _weakest(slot["effective"], link),
                    "weak": weak, "weak_count": count, "path": slot["path"] | {pid},
                })
        for pid, numbers in self.numbers.items():
            stored = self.store.people[pid].get("ahnentafel")
            if stored and stored not in numbers:
                self.store.warn(f"{pid} stores ahnentafel {stored}, but the tree puts them at {min(numbers)}")

    def best_slot(self, pid):
        """The most certain route to a person who fills more than one slot."""
        numbers = self.numbers.get(pid)
        return self.slots[min(numbers, key=lambda n: (LINK_RANK[self.slots[n]["effective"]], n))] if numbers else None

    def _relate(self):
        labels, label = {}, relation_label
        order = sorted(self.slots)
        for n in order:
            labels.setdefault(self.slots[n]["person_id"], label(n))
        for n in order:
            for parent in self.parents(self.slots[n]["person_id"]):
                if not parent["inferred"]:
                    kind = {"step": "step-parent", "adopted": "adoptive parent", "foster": "foster parent"}.get(
                        parent["pedigree"], "alternative parent")
                    labels.setdefault(parent["person_id"], f"{kind} of {label(n)}")
        for n in order:
            pid = self.slots[n]["person_id"]
            for fid in self.marriages(pid):
                for other, _ in self.partners(fid):
                    labels.setdefault(other, f"{'spouse' if n == 1 else 'other spouse'} of {label(n)}")
            for fid in self.partner_in.get(pid, ()) if n == 1 else ():
                for child in self.children(fid):
                    labels.setdefault(child, "child of proband")
        for n in order:
            for sibling, kind in self.siblings(self.slots[n]["person_id"]).items():
                labels.setdefault(sibling, f"{'' if kind == 'full' else kind + '-'}sibling of {label(n)}")
        changed = True
        while changed:
            changed = False
            for fid in self.store.families:
                members = [p for p, _ in self.partners(fid)] + self.children(fid)
                if any(m in labels for m in members):
                    for member in members:
                        if member not in labels:
                            labels[member], changed = "other relative", True
        return labels

    def upstream(self, n):
        """Ahnentafel numbers of every known ancestor of slot ``n``."""
        found, queue = [], [2 * n, 2 * n + 1]
        while queue:
            m = queue.pop()
            if m in self.slots:
                found.append(m)
                queue += [2 * m, 2 * m + 1]
        return found


# --------------------------------------------------------------------------- payload


class Media:
    """Media paths as links from ``<out>/``.

    A clean build copies its public files beside the site, because a link back into the project
    would break when the folder is shared and would lead to files that are not public.
    """

    def __init__(self, store, privacy, out):
        self.store, self.privacy, self.out = store, privacy, out
        self.copy = privacy.clean
        self.used = set()

    def allowed(self, rel):
        return not self.privacy.clean or (rel in self.privacy.public_paths and (self.store.root / rel).is_file())

    def href(self, rel):
        if self.copy:
            self.used.add(rel)
            return f"./{MEDIA_COPY_DIR}/{rel}"
        path = Path(os.path.relpath(self.store.root / rel, self.out)).as_posix()
        return path if path.startswith("../") else f"./{path}"

    def stage(self, folder):
        """Copy the files in use into a staged site, checking both ends of every copy again."""
        if not self.used:
            return
        for rel in sorted(self.used):
            origin, target = self.store.root / rel, folder / MEDIA_COPY_DIR / rel
            if self.store.local_file(rel)[0] != rel or not self.allowed(rel):
                raise PrivacyError("clean build stopped, nothing written: a media file changed during the build")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not _inside(target, folder):
                raise PrivacyError("clean build stopped, nothing written: a media copy would land outside the site")
            shutil.copyfile(origin, target)
        _write(folder / MEDIA_COPY_DIR / "manifest.json", json.dumps(sorted(self.used), indent=2, ensure_ascii=False) + "\n")


def _inside(path, folder):
    return os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def _encoded(path):
    """A relative path as a URL, segment by segment. Anything that is not relative gives nothing."""
    if _SCHEME.match(path) or path.startswith("/"):
        return ""
    return "/".join(quote(segment, safe="-_.~") for segment in path.split("/"))


def _person_name(person):
    name = person.get("name")
    if isinstance(name, dict):
        return str(name.get("full") or " ".join(
            str(p) for p in (name.get("given"), name.get("surname")) if p) or person["id"])
    return str(name or person["id"])


class Site:
    """The structured payload every output is rendered from."""

    def __init__(self, store, graph, privacy, media, title):
        self.store, self.graph, self.privacy, self.media = store, graph, privacy, media
        self.clean = privacy.clean
        self.hidden = privacy.living if self.clean else set()
        wanted = title or store.meta.get("title") or store.meta.get("project") or "Family history"
        self.title = privacy.text(wanted, withheld="")
        if not self.title:
            self.title = privacy.text(store.meta.get("clean_title"), withheld="").strip() or CLEAN_TITLE
            store.warn("the title names a living person, so the clean build uses another")
        self.sources = self._sources()
        self.files, self.files_by_person = self._files()
        self.profiles, self.withheld_profiles = self._profiles()
        self.associates = self._associates()
        self.conflicts = self._conflicts()
        self.people = self._people()
        self.by_id = {p["id"]: p for p in self.people}
        self.image_ids = {f["id"]: f["image"] for f in self.files}
        self.links = self._tentative_links()

    # -- names

    def name(self, pid):
        return "Living" if pid in self.hidden else _person_name(self.store.people[pid])

    # -- sources and media

    def _source_ids(self, pid):
        ids = list(_as_list(self.store.people[pid].get("source_ids")))
        for event in self.store.events(pid):
            ids += _as_list(event.get("source_ids"))
        return [s for s in dict.fromkeys(ids) if s in self.sources]

    def _sources(self):
        text, out = self.privacy.text, {}
        for sid, source in self.store.sources.items():
            if self.clean and self.privacy.is_source_private(source):
                continue
            record = {
                "id": sid, "title": text(source.get("title")) or sid,
                "citation": text(source.get("citation"), withheld=""),
                "repository": text(source.get("repository"), withheld=""),
                "url": self.privacy.url(source.get("url")), "year": source.get("year"),
                "source_class": source.get("source_class"), "info_class": source.get("info_class"),
                "read_method": source.get("read_method"),
            }
            if not self.clean:
                record["mentions_living"] = source.get("mentions_living")
                record["notes"] = [text(n) for n in _as_list(source.get("notes"))]
            out[sid] = record
        return out

    def _files(self):
        store, files, owners = self.store, [], {}
        citing = {}
        for pid, person in store.people.items():
            ids = [*_as_list(person.get("source_ids"))]
            ids += [s for e in store.events(pid) for s in _as_list(e.get("source_ids"))]
            for sid in ids:
                citing.setdefault(sid, []).append(pid)
        for sid, source in store.sources.items():
            for file in store.source_files(source):
                rel, problem = store.local_file(file["path"])
                if rel is None:
                    store.warn(f"{sid} file is not linked, because its path {problem}: {file['path']}")
                    continue
                if not (store.root / rel).is_file():
                    store.warn(f"{sid} file is missing: {rel}")
                if not self.media.allowed(rel):
                    continue
                people = [store.resolve(p) for p in _as_list(file.get("person_ids"))] or citing.get(sid, [])
                people = [p for p in dict.fromkeys(people) if p and p not in self.hidden]
                record = {
                    "id": f"M-{len(files) + 1:04d}", "source_id": sid if sid in self.sources else None,
                    "path": self.media.href(rel), "kind": file.get("kind"),
                    "caption": self.privacy.text(file.get("caption"), withheld="")
                    or self.sources.get(sid, {}).get("title") or "Archival record",
                    "image": Path(rel).suffix.lower() in IMAGE_EXTENSIONS, "person_ids": people,
                }
                if not self.clean:
                    record["private"] = is_media_private(file, source)
                files.append(record)
                for pid in people:
                    owners.setdefault(pid, []).append(record["id"])
        return files, owners

    def _candidate_sources(self):
        """(person, source) pairs that rest on a decision still marked ``candidate``."""
        pairs = set()
        for decision in self.store.active_decisions:
            if decision.get("confidence") != "candidate" or decision.get("ruling") == "reject":
                continue
            targets = re.findall(r"P-[\w-]*\w", str(decision.get("target") or ""))
            for claim_id in _as_list(decision.get("supporting_claims")):
                claim = self.store.claims.get(claim_id, {})
                for pid in {self.store.resolve(p) for p in [*targets, claim.get("person_id")]}:
                    pairs.add((pid, claim.get("source_id")))
        return pairs

    # -- profiles

    def _profiles(self):
        store, chosen, withheld = self.store, [], []
        slugs, by_path = set(), {}
        for pid, person in store.people.items():
            if not person.get("profile_path"):
                continue
            rel, problem = store.local_file(person["profile_path"])
            if rel is None:
                store.warn(f"{pid} profile is left out, because its path {problem}: {person['profile_path']}")
                continue
            path = store.root / rel
            if not path.is_file():
                store.warn(f"{pid} profile is missing: {rel}")
                continue
            source = path.read_text(encoding="utf-8-sig")
            if self.clean:
                reason = "the subject is living" if pid in self.hidden else self._profile_marker(source)
                if reason:
                    withheld.append({"person_id": pid, "reason": reason})
                    store.warn(f"{pid} profile left out of the clean build: {reason}")
                    continue
            slug = re.sub(r"[^a-z0-9]+", "-", Path(rel).stem.lower()).strip("-") or pid.lower()
            if self.clean and self.privacy.names_living(slug):
                slug = pid.lower()
            while slug in slugs:
                slug += "-2"
            slugs.add(slug)
            by_path[rel] = slug
            chosen.append({"person_id": pid, "slug": slug, "source": source, "rel": rel})
        numbers = self.graph.numbers
        chosen.sort(key=lambda p: (min(numbers.get(p["person_id"], [1 << 60])), _id_key(p["person_id"])))
        for profile in chosen:
            render = MarkdownRenderer(self, profile["slug"], profile.pop("rel"), by_path)
            profile["html"] = render.document(profile.pop("source"))
            profile["title"] = render.title or self.name(profile["person_id"])
        return chosen, withheld

    def _profile_marker(self, source):
        """Why a clean build must leave this profile out, or None if it is cleared.

        The front matter, or else the lines above the first section, has to say
        ``mentions_living: false``. Any other value, anywhere in the file, overrules that.
        """
        front = _FRONT_MATTER.match(source)
        head = front.group(1) if front else re.split(r"^##", source, maxsplit=1, flags=re.M)[0]
        marks = lambda text: [(m.group("key").lower(), m.group("value").strip(" \t*_`\"'").lower())
                              for m in _PROFILE_MARK.finditer(text)]
        if any(value not in ("false", "no") for key, value in marks(head) if key != "mentions_living"):
            return "it is marked private"
        flags = [value for key, value in marks(source) if key == "mentions_living"]
        if any(value != "false" for value in flags):
            return "it is marked private"
        # In front matter only a top-level key speaks for the profile, not one nested in a list.
        if front:
            head = "\n".join(l for l in head.split("\n") if not re.match(r"[\s\-]", l))
        if ("mentions_living", "false") not in marks(head):
            return "it is not marked mentions_living: false"
        if re.search(r"^[>\s*_]*private\b[*_]*\s*:", source, re.I | re.M):
            return "it carries a Private: note"
        if re.search(r"\[living\]|<!--\s*living", source, re.I):
            return "it marks a living person"
        return "it names a living person" if self.privacy.names_living(source) else None

    # -- associates and conflicts

    def _associates(self):
        rows, text = [], self.privacy.text
        for row in self.store.associates:
            if self.clean and self.privacy.is_associate_private(row):
                continue
            people = [self.store.resolve(p) for p in _as_list(row.get("person_ids"))]
            people = [p for p in dict.fromkeys(people) if p and p not in self.hidden]
            name = text(row.get("associate_name"), withheld="")
            if not name and self.clean:
                continue
            record = {
                "id": row.get("id"), "name": name or "Unnamed",
                "category": row.get("category") if row.get("category") in CATEGORIES else "other",
                "event_context": text(row.get("event_context")), "location": text(row.get("location"), withheld=""),
                "branch": text(row.get("branch"), withheld=""),
                "relationship_status": text(row.get("relationship_status")), "person_ids": people,
                "source_ids": [s for s in _as_list(row.get("source_ids")) if s in self.sources],
            }
            if not self.clean:
                record["private"] = self.privacy.is_associate_private(row)
            rows.append(record)
        return rows

    def _claim_text(self, item):
        """One entry of an event's ``conflicts`` list: a claim ID, free text, or an object.

        A clean build shows only what traces to cleared claims, and returns None for the rest.
        """
        if self.clean:
            ids = [*_as_list(item.get("claim_id")), *_as_list(item.get("claim_ids"))] if isinstance(item, dict) else [item]
            claims = [self.store.claims.get(str(c).strip()) for c in ids]
            if not claims or any(c is None or self.privacy.is_claim_private(c) for c in claims):
                return None
            return "; ".join(self._claim_value(c) for c in claims)
        if isinstance(item, dict):
            value = item.get("value") or item.get("claim_id") or item.get("note")
            item = value if value else json.dumps(item, ensure_ascii=False, sort_keys=True)
        claim = self.store.claims.get(str(item).strip())
        return self._claim_value(claim) if claim else self.privacy.text(item)

    def _claim_value(self, claim):
        where = [w for w in (claim.get("source_id") if claim.get("source_id") in self.sources else None,
                             claim.get("read_method")) if w]
        return self.privacy.text(claim.get("value")) + (f" ({', '.join(where)})" if where else "")

    def _conflicts(self):
        """Event-level conflicts, plus claims that disagree and have not been ruled on."""
        store, found = self.store, []
        ruled = {c for d in store.active_decisions if d.get("ruling") in ("accept", "reject", "merge", "split")
                 for c in _as_list(d.get("supporting_claims")) + _as_list(d.get("conflicting_claims"))}
        covered = {}
        for pid in store.people:
            for event in store.events(pid):
                items = _as_list(event.get("conflicts"))
                values = [v for v in map(self._claim_text, items) if v] if pid not in self.hidden else []
                if values:
                    chosen = " ".join(str(v) for v in (event.get("date"), event.get("place")) if v)
                    found.append({
                        "person_id": pid, "field": event.get("subtype") or event_label(event),
                        "values": [self.privacy.text(f"{chosen} (shown)")] * bool(chosen) + values,
                    })
                    covered.setdefault(pid, set()).update(str(i).strip() for i in items if isinstance(i, str))
        groups = {}
        for claim in store.claims.values():
            pid = store.resolve(claim.get("person_id"))
            if not pid or claim["id"] in ruled or claim["id"] in covered.get(pid, ()):
                continue
            if self.clean and self.privacy.is_claim_private(claim):
                continue
            field = re.sub(r"[\s-]+", "_", str(claim.get("field") or "").strip().lower())
            value = re.sub(r"\s+", " ", str(claim.get("value") or "")).strip()
            vital = re.match(r"(birth|death)(?!.*(place|location))", field)
            if vital:
                year = re.search(r"\b(1\d{3}|20\d{2})\b", value)
                field, key = f"{vital.group(1)} year", year.group(1) if year else None
            else:
                key = value.casefold()
            if field and key:
                groups.setdefault((pid, field), {}).setdefault(key, []).append(claim)
        single = re.compile(r"(birth|death) year$|sex$|(birth|death|burial)_?(place|location)$|(father|mother)")
        for (pid, field), values in groups.items():
            if len(values) > 1 and single.match(field):
                found.append({
                    "person_id": pid, "field": field.replace("_", " "),
                    "values": [self._claim_text(c["id"]) for key in sorted(values) for c in values[key]],
                })
        order = self._order
        return sorted(found, key=lambda c: (order(c["person_id"]), c["field"], c["values"]))

    def _order(self, pid):
        numbers = self.graph.numbers.get(pid)
        return (0, min(numbers), "") if numbers else (1, 0, _id_key(pid))

    # -- people

    def _event(self, event):
        text = self.privacy.text
        claims = [self.store.claims[c] for c in _as_list(event.get("claim_ids")) if c in self.store.claims]
        claims = [c for c in claims if not self.clean or not self.privacy.is_claim_private(c)]
        sources = [s for s in _as_list(event.get("source_ids")) if s in self.sources]
        methods = [c.get("read_method") for c in claims] or [self.sources[s]["read_method"] for s in sources]
        record = {
            "type": event.get("type"), "label": event_label(event), "date": text(event.get("date"), withheld=""),
            "year": event_year(event), "place": text(event.get("place"), withheld=""),
            "description": text(event.get("description")), "source_ids": sources,
            "read_methods": sorted({m for m in methods if m}),
            "conflicts": [v for v in map(self._claim_text, _as_list(event.get("conflicts"))) if v],
        }
        if not record["date"] and record["year"]:
            record["date"] = str(record["year"])
        if self.clean:
            record["sources_withheld"] = len({s for s in _as_list(event.get("source_ids")) if s in self.store.sources} - set(sources))
        elif event.get("notes"):
            record["notes"] = "; ".join(text(n) for n in _as_list(event["notes"]))
        return record

    def _family_ref(self, fid):
        """A family ID, or None where it would pair a living person with their partner."""
        return None if fid in self.graph.private_families else fid

    def _marriage(self, pid, fid):
        family = self.store.families[fid]
        partners = [p for p, _ in self.graph.partners(fid) if p != pid]
        events = sorted((e for e in _as_list(family.get("events")) if isinstance(e, dict)), key=_event_sort_key)
        children = []
        for child in self.graph.children(fid):
            edge = self.graph.edge(child, fid)
            children.append({"person_id": child, "pedigree": edge["pedigree"], "confidence": edge["confidence"]})
        record = {
            "family_id": fid, "partner_ids": partners, "events": [self._event(e) for e in events],
            "ended": next((event_label(e) for e in events if e.get("type") in ("DIV", "ANUL")), None),
            "children": children,
        }
        if not self.clean:
            record["notes"] = [self.privacy.text(n) for n in _as_list(family.get("notes"))]
        return record

    def _people(self):
        store, graph, out = self.store, self.graph, []
        profile_of = {p["person_id"]: p["slug"] for p in self.profiles}
        candidates = self._candidate_sources()
        source_of = {f["id"]: f["source_id"] for f in self.files}
        text = self.privacy.text
        for pid in sorted(store.people, key=self._order):
            person, slot = store.people[pid], graph.best_slot(pid)
            numbers = sorted(graph.numbers.get(pid, []))
            living = pid in self.privacy.living
            parents = [dict(p, family_id=self._family_ref(p["family_id"])) for p in graph.parents(pid)]
            record = {
                "id": pid, "name": self.name(pid), "living": living,
                "status": "living" if living else person.get("status") or "partial",
                "direct": bool(numbers), "ahnentafel": numbers[0] if numbers else None, "ahnentafels": numbers,
                "generation": numbers[0].bit_length() if numbers else None,
                "relation": graph.relations.get(pid, "not linked to the tree"),
                "effective_confidence": slot["effective"] if slot else None,
                "via_tentative_link": bool(slot and slot["weak"]),
                "weakest_link": dict(slot["weak"], family_id=self._family_ref(slot["weak"]["family_id"]))
                if slot and slot["weak"] else None,
                "weakest_link_reason": self._reason(slot),
                "child_id": graph.slots[slot["n"] // 2]["person_id"] if slot and slot["n"] > 1 else None,
                "parents": parents,
                "marriages": [self._marriage(pid, fid) for fid in graph.marriages(pid)],
                "siblings": [{"person_id": s, "kind": k} for s, k in graph.siblings(pid).items()],
            }
            if pid in self.hidden:
                out.append(record)
                continue
            name = person.get("name") if isinstance(person.get("name"), dict) else {}
            events = sorted(store.events(pid), key=_event_sort_key)
            birth, death = _first_event(events, BIRTH_TYPES), _first_event(events, DEATH_TYPES)
            media = [{
                "id": m, "candidate": (pid, source_of[m]) in candidates
                or record["effective_confidence"] == "candidate",
            } for m in self.files_by_person.get(pid, [])]
            if self.clean:
                media = [{"id": m["id"]} for m in media]
            record.update({
                "surname": name.get("surname") or "", "maiden": name.get("maiden") or "",
                "nicknames": [text(n) for n in _as_list(name.get("nicknames"))],
                "variants": [v for v in (text(n, withheld="") for n in _as_list(name.get("variants"))) if v],
                "sex": person.get("sex") or "U", "confidence": person.get("confidence") or "unverified",
                "lifespan": lifespan(events, living),
                "birth": {"date": text((birth or {}).get("date")), "place": text((birth or {}).get("place"))},
                "death": {"date": text((death or {}).get("date")), "place": text((death or {}).get("place"))},
                "events": [self._event(e) for e in events],
                "warm_with": self.privacy.unreviewed(person.get("warm_with")),
                "legacy_summary": self.privacy.unreviewed(person.get("legacy_summary")),
                "profile": profile_of.get(pid), "media": media, "source_ids": self._source_ids(pid),
            })
            if not self.clean:
                record["legacy_ids"] = [str(i) for i in _as_list(person.get("legacy_ids"))]
                record["notes"] = [text(n) for n in _as_list(person.get("notes"))]
            out.append(record)
        return out

    def _reason(self, slot):
        if not slot or not slot["weak"]:
            return ""
        weak = slot["weak"]
        extra, family = slot["weak_count"] - 1, self._family_ref(weak["family_id"])
        return (
            f"{self.name(weak['parent_id'])} ({weak['parent_id']}) is only a {weak['confidence']} parent of "
            f"{self.name(weak['child_id'])} ({weak['child_id']})" + (f", through {family}" if family else "")
            + (f"; {extra} more tentative link{'s' if extra > 1 else ''} on the way" if extra else "")
        )

    def _tentative_links(self):
        graph, rows = self.graph, {}
        for n, slot in sorted(graph.slots.items()):
            if n == 1 or slot["link"] == "confirmed":
                continue
            child = graph.slots[n // 2]["person_id"]
            row = rows.setdefault((child, slot["family_id"]), {
                "child_id": child, "family_id": slot["family_id"], "parent_ids": [],
                "confidence": slot["link"], "generation": n.bit_length(), "upstream": set(), "direct": True,
            })
            if slot["person_id"] not in row["parent_ids"]:
                row["parent_ids"].append(slot["person_id"])
            row["upstream"] |= {graph.slots[m]["person_id"] for m in graph.upstream(n)}
        for child, edges in graph.edges.items():
            for edge in edges:
                key = (child, edge["family_id"])
                if edge["confidence"] == "confirmed":
                    continue
                if key not in rows:
                    rows[key] = {
                        "child_id": child, "family_id": edge["family_id"],
                        "parent_ids": [p for p, _ in graph.partners(edge["family_id"])],
                        "confidence": edge["confidence"], "generation": None, "upstream": set(), "direct": False,
                    }
                rows[key]["decision_id"] = edge["decision_id"]
                rows[key]["rationale"] = self.privacy.unreviewed(edge["rationale"])
        for row in rows.values():
            if not self._family_ref(row["family_id"]):  # naming both parents here would pair them
                row.update(family_id=None, parent_ids=[p for p in row["parent_ids"] if p not in self.hidden])
        out = [dict(r, upstream=len(r["upstream"])) for r in rows.values()]
        return sorted(out, key=lambda r: (not r["direct"], -r["upstream"], r["generation"] or 99, _id_key(r["child_id"])))

    # -- derived lists

    @property
    def direct(self):
        return [p for p in self.people if p["direct"]]

    def warming_queue(self):
        return [p for p in self.direct if p["status"] in ("partial", "low_confidence", "cold") and p.get("warm_with")]

    def coverage(self):
        rows = []
        for generation in range(1, max((n.bit_length() for n in self.graph.slots), default=0) + 1):
            slots = [s for n, s in self.graph.slots.items() if n.bit_length() == generation]
            tentative = sum(1 for s in slots if s["weak"])
            rows.append({
                "generation": generation, "label": generation_label(generation), "possible": 1 << (generation - 1),
                "found": len(slots), "confirmed_line": len(slots) - tentative, "tentative_line": tentative,
            })
        return rows

    def stats(self):
        direct = self.direct
        count = lambda rows, key, values: {v: sum(1 for r in rows if r.get(key) == v) for v in values}
        return {
            "people": len(self.people), "direct_line": len(direct), "generations": len(self.coverage()),
            "by_status": count(direct, "status", STATUSES),
            "by_effective_confidence": count(direct, "effective_confidence", LINKS),
            "by_confidence": count(direct, "confidence", ("high", "medium", "low", "unverified")),
            "via_tentative_link": sum(1 for p in direct if p["via_tentative_link"]),
            "tentative_links": len(self.links), "conflicts": len(self.conflicts),
            "sources": len(self.sources), "media": len(self.files), "associates": len(self.associates),
            "profiles": len(self.profiles), "coverage": self.coverage(),
        }

    def payload(self):
        slots = [{
            "n": n, "person_id": s["person_id"], "link": s["link"], "effective_confidence": s["effective"],
            "via_tentative_link": bool(s["weak"]), "weakest_link_reason": self._reason(s),
        } for n, s in sorted(self.graph.slots.items())]
        return {
            "schema_version": 1, "title": self.title, "clean": self.clean,
            "updated_at": self.store.meta.get("updated_at"),
            "proband_id": self.graph.slots[1]["person_id"] if 1 in self.graph.slots else None,
            "stats": self.stats(), "slots": slots, "people": self.people,
            "sources": list(self.sources.values()), "media": self.files, "associates": self.associates,
            "tentative_links": self.links, "conflicts": self.conflicts,
            "profiles": [{k: p[k] for k in ("slug", "title", "person_id")} for p in self.profiles],
        }


EVENT_LABELS = {
    "BIRT": "Born", "CHR": "Christened", "BAPM": "Baptized", "DEAT": "Died", "BURI": "Buried",
    "CENS": "Census", "RESI": "Residence", "OCCU": "Occupation", "IMMI": "Immigrated",
    "EMIG": "Emigrated", "NATU": "Naturalized", "MIL": "Military", "EVEN": "Event",
    "MARR": "Married", "DIV": "Divorced", "ANUL": "Annulled", "ENGA": "Engaged",
    "MARB": "Marriage banns", "MARC": "Marriage contract", "MARL": "Marriage license",
    "MARS": "Marriage settlement",
}


def event_label(event):
    kind = str(event.get("type") or "")
    if kind == "EVEN" and event.get("subtype"):
        subtype = str(event["subtype"])
        return subtype[:1].upper() + subtype[1:]
    return EVENT_LABELS.get(kind, kind.title() or "Event")


# --------------------------------------------------------------------------- Markdown to HTML


_IMAGE = r"!\[(?P<alt>(?:[^\[\]\\]|\\.)*)\]\((?P<img><[^>\n]*>|(?:[^()\n\"]|\([^()\n]*\))*)(?:\s*\"[^\"\n]*\")?\)"
_LINK = r"\[(?P<label>(?:[^\[\]\\\n]|\\.|\[[^\[\]\n]*\])+)\]\((?P<to><[^>\n]*>|(?:[^()\n\"]|\([^()\n]*\))*)(?:\s*\"[^\"\n]*\")?\)"
_INLINE = re.compile(
    r"(?P<esc>\\[\\`*_{}\[\]()#+\-.!|<>~])|(?P<code>`+)(?P<body>.+?)(?<!`)(?P=code)(?!`)|" + _IMAGE + "|" + _LINK
    + r"|<(?P<auto>https?://[^\s<>]+)>|(?P<bare>https?://[^\s<>\"'`]*[^\s<>\"'`.,;:!?)\]*_])|\[(?P<cite>\d{1,3})\]"
)
_ONLY_IMAGES = re.compile(r"\s*(?:" + re.sub(r"\?P<\w+>", "?:", _IMAGE) + r"\s*)+")
_LIST_ITEM = re.compile(r"(\s*)([-*+]|\d{1,4}[.)])(\s+|$)(.*)")
_TABLE_RULE = re.compile(r"\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


_FRONT_MATTER = re.compile(r"\s*---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
_PROFILE_MARK = re.compile(
    r"^(?:[ \t]*<!--)?[ \t>*_`\"'\-]*(?P<key>private|living|mentions_living)[ \t*_`\"']*:"
    r"(?P<value>[^\n#]*?)(?:-->[^\n]*|#[^\n]*)?$", re.I | re.M)


class MarkdownRenderer:
    """The Markdown that profiles use, rendered to safe HTML with links rebuilt for ``<out>/``."""

    def __init__(self, site, slug, rel, profiles):
        self.site, self.slug, self.profiles = site, slug, profiles
        self.folder = os.path.dirname(rel)
        self.title, self.section, self.anchors = None, "", set()

    def document(self, source):
        source = source.replace("\r\n", "\n").replace("\0", "")
        front = _FRONT_MATTER.match(source)
        source = source[front.end():] if front else source
        source = re.sub(r"<!--.*?-->", "", source, flags=re.S)
        if self.site.clean:
            source = self.site.privacy.strip_paths(source)
        body = self.blocks(source.expandtabs(4).split("\n"))
        known = self.anchors
        return re.sub(
            r'<a class="cite" href="#([^"]+)">(.*?)</a>',
            lambda m: m.group(0) if m.group(1) in known else m.group(2), body)

    # -- blocks

    def blocks(self, lines):
        out, i = [], 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            if not stripped:
                i += 1
            elif re.match(r"(```|~~~)", stripped):
                fence, code = stripped[:3], []
                i += 1
                while i < len(lines) and not lines[i].strip().startswith(fence):
                    code.append(lines[i])
                    i += 1
                i += 1
                out.append(f"<pre><code>{html.escape(chr(10).join(code))}</code></pre>")
            elif match := re.match(r"(#{1,6})\s+(.*?)\s*#*$", stripped):
                out.append(self.heading(len(match.group(1)), match.group(2)))
                i += 1
            elif re.fullmatch(r"([-*_])(\s*\1){2,}", stripped):
                out.append("<hr>")
                i += 1
            elif "|" in line and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_RULE.match(lines[i + 1]):
                end = i + 2
                while end < len(lines) and "|" in lines[end] and lines[end].strip():
                    end += 1
                out.append(self.table(lines[i], lines[i + 1], lines[i + 2:end]))
                i = end
            elif stripped.startswith(">"):
                quote_lines = []
                while i < len(lines) and lines[i].strip().startswith(">"):
                    quote_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                    i += 1
                out.append(f"<blockquote>{self.blocks(quote_lines)}</blockquote>")
            elif _LIST_ITEM.match(line):
                block, i = self.list(lines, i)
                out.append(block)
            else:
                para = []
                while i < len(lines) and lines[i].strip() and not (para and self.starts_block(lines, i)):
                    para.append(lines[i])
                    i += 1
                text = "\n".join(para)
                if _ONLY_IMAGES.fullmatch(text):
                    caption, after = self.caption(lines, i)
                    figure = self.figures(text, caption)
                    out.append(figure or "")  # a withheld image takes its caption with it
                    i = after
                    continue
                out.append(f"<p>{self.inline(re.sub(r'(  +|\\)$', chr(1), text, flags=re.M))}</p>".replace("\1", "<br>"))
        return "\n".join(b for b in out if b)

    def starts_block(self, lines, i):
        stripped = lines[i].strip()
        return bool(
            re.match(r"#{1,6}\s|>|```|~~~", stripped) or re.fullmatch(r"([-*_])(\s*\1){2,}", stripped)
            or re.match(r"[-*+]\s|1[.)]\s", stripped)
            or ("|" in stripped and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_RULE.match(lines[i + 1])))

    def heading(self, level, text):
        rendered = self.inline(text)
        plain = html.unescape(re.sub(r"<[^>]+>", "", rendered))
        self.section = plain.lower()
        if level == 1 and self.title is None:
            self.title = plain
        base = anchor = f"{self.slug}-{re.sub(r'[^a-z0-9]+', '-', self.section).strip('-') or 'section'}"
        count = 2
        while anchor in self.anchors:
            anchor, count = f"{base}-{count}", count + 1
        self.anchors.add(anchor)
        level = min(level + 1, 6)
        return f'<h{level} id="{anchor}">{rendered}</h{level}>'

    def table(self, head, rule, rows):
        def cells(row):
            row = re.sub(r"^\s*\||(?<!\\)\|\s*$", "", row.rstrip())
            return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row)]
        align = ["right" if c.endswith(":") and not c.startswith(":") else "center" if c.endswith(":") and c.startswith(":") else ""
                 for c in cells(rule)]
        style = lambda k: f' style="text-align:{align[k]}"' if k < len(align) and align[k] else ""
        titles = cells(head)
        out = ['<div class="scroll"><table>']
        if any(titles):
            out.append("<thead><tr>" + "".join(
                f'<th scope="col"{style(k)}>{self.inline(c)}</th>' for k, c in enumerate(titles)) + "</tr></thead>")
        out.append("<tbody>")
        for row in rows:
            values = (cells(row) + [""] * len(titles))[: max(len(titles), 1)]
            first = "td" if any(titles) else 'th scope="row"'
            out.append("<tr>" + "".join(
                f"<{first if k == 0 else 'td'}{style(k)}>{self.inline(c)}</{'th' if k == 0 and first != 'td' else 'td'}>"
                for k, c in enumerate(values)) + "</tr>")
        return "".join(out) + "</tbody></table></div>"

    def list(self, lines, i):
        first = _LIST_ITEM.match(lines[i])
        indent, ordered = len(first.group(1)), first.group(2)[0].isdigit()
        start = int(first.group(2)[:-1]) if ordered else 1
        items, loose = [], False
        while i < len(lines):
            match = _LIST_ITEM.match(lines[i])
            if not match or len(match.group(1)) > indent + 1 or len(match.group(1)) < indent or match.group(2)[0].isdigit() != ordered:
                break
            content = len(match.group(1)) + len(match.group(2)) + 1
            item, i = [match.group(4)], i + 1
            while i < len(lines):
                if not lines[i].strip():
                    following = next((l for l in lines[i + 1:] if l.strip()), "")
                    if len(following) - len(following.lstrip()) >= content:
                        loose = True
                        item.append("")
                        i += 1
                        continue
                    break
                depth = len(lines[i]) - len(lines[i].lstrip())
                if depth <= indent + 1 and (_LIST_ITEM.match(lines[i]) or self.starts_block(lines, i)):
                    break
                item.append(lines[i][min(depth, content):])
                i += 1
            items.append(item)
            following = i
            while following < len(lines) and not lines[following].strip():
                following += 1
            if following > i and following < len(lines) and (m := _LIST_ITEM.match(lines[following])) and len(m.group(1)) in (indent, indent + 1):
                i = following
        out = []
        numbered = ordered and self.section.startswith("source")
        for number, item in enumerate(items, start):
            anchor = ""
            if numbered:
                self.anchors.add(f"{self.slug}-source-{number}")
                anchor = f' id="{self.slug}-source-{number}"'
            body = self.blocks(item)
            if not loose:
                body = re.sub(r"\A<p>(.*?)</p>", r"\1", body, count=1, flags=re.S)
            out.append(f"<li{anchor}>{body}</li>")
        tag = "ol" if ordered else "ul"
        begin = f' start="{start}"' if ordered and start != 1 else ""
        return f"<{tag}{begin}>{''.join(out)}</{tag}>", i

    def caption(self, lines, i):
        """An italic paragraph straight after an image is its caption."""
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        end = j
        while end < len(lines) and lines[end].strip():
            end += 1
        text = "\n".join(lines[j:end]).strip()
        if re.fullmatch(r"\*(?!\*).+(?<!\*)\*|_(?!_).+(?<!_)_", text, re.S):
            return text[1:-1], end
        return "", i

    def figures(self, text, caption):
        shown = []
        for match in re.finditer(_IMAGE, text):
            target = self.resolve(match.group("img"))
            alt = self.plain(match.group("alt"))
            if target["href"] and target["image"] and not target["external"]:
                shown.append(self.picture(target["href"], alt, self.plain(caption) or alt))
            elif target["href"]:
                shown.append(f'<a href="{html.escape(target["href"])}" rel="noopener">{html.escape(alt or "Image")}</a>')
        if not shown:
            return None
        text = f"<figcaption>{self.inline(caption)}</figcaption>" if caption else ""
        return f"<figure>{''.join(shown)}{text}</figure>"

    @staticmethod
    def picture(href, alt, caption):
        return (f'<button type="button" class="photo" data-src="{html.escape(href)}" data-caption="{html.escape(caption)}">'
                f'<img src="{html.escape(href)}" alt="{html.escape(alt)}" loading="lazy"></button>')

    # -- inline

    def plain(self, text):
        return html.unescape(re.sub(r"<[^>]+>", "", self.inline(text))).strip()

    def inline(self, text):
        kept = []

        def keep(markup):
            kept.append(markup)
            return f"\0{len(kept) - 1}\0"

        def token(m):
            if m.group("esc"):
                return keep(html.escape(m.group("esc")[1]))
            if m.group("code"):
                return keep(f"<code>{html.escape(m.group('body').strip())}</code>")
            if m.group("img") is not None:
                target, alt = self.resolve(m.group("img")), self.plain(m.group("alt"))
                if target["href"] and target["image"] and not target["external"]:
                    return keep(self.picture(target["href"], alt, alt))
                return keep(self.anchor(target, html.escape(alt or "Image"))) if target["href"] else ""
            if m.group("to") is not None:
                return keep(self.anchor(self.resolve(m.group("to")), self.inline(m.group("label"))))
            if m.group("cite"):
                return keep(f'<a class="cite" href="#{self.slug}-source-{int(m.group("cite"))}">[{m.group("cite")}]</a>')
            address = m.group("auto") or m.group("bare")
            return keep(self.anchor(self.resolve(address), html.escape(re.sub(r"^https?://(www\.)?", "", address))))

        text = html.escape(_INLINE.sub(token, text), quote=False)
        text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", text, flags=re.S)
        text = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<strong>\1</strong>", text, flags=re.S)
        text = re.sub(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", r"<em>\1</em>", text, flags=re.S)
        text = re.sub(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])", r"<em>\1</em>", text, flags=re.S)
        text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<del>\1</del>", text, flags=re.S)
        while "\0" in text:
            text = re.sub("\0(\\d+)\0", lambda m: kept[int(m.group(1))], text)
        return text

    def anchor(self, target, label):
        if not target["href"]:
            return label
        href = html.escape(target["href"])
        if target["profile"]:
            return f'<a href="{href}">{label}</a>'
        if target["image"] and not target["external"]:
            caption = html.escape(html.unescape(re.sub(r"<[^>]+>", "", label)))
            return f'<a href="{href}" class="photo-link" data-src="{href}" data-caption="{caption}">{label}</a>'
        return f'<a href="{href}" target="_blank" rel="noopener">{label}</a>'

    def resolve(self, target):
        """Where a link in the profile goes from ``<out>/``; an empty href means plain text."""
        nowhere = {"href": "", "image": False, "external": False, "profile": False}
        target = target.strip().strip("<>").strip()
        privacy = self.site.privacy
        if re.match(r"https?://", target, re.I):
            return dict(nowhere, href=privacy.url(target), external=True)
        if target.startswith("#") and len(target) > 1:
            return dict(nowhere, href=f"#{self.slug}-{target[1:]}", profile=True)
        if not target or re.match(r"[a-z][a-z0-9+.\-]*:|//", target, re.I):
            return nowhere
        path, _, fragment = unquote(target).partition("#")
        if path.startswith("/") or _SCHEME.match(path):
            rel, problem = None, "is not relative"
        else:
            rel, problem = self.site.store.local_file(posixpath.normpath(posixpath.join(self.folder, path)))
        if rel is None:
            self.site.store.warn(f"profile {self.slug} link is shown as text, because its path {problem}: {target}")
            return nowhere
        if rel in self.profiles:
            return dict(nowhere, href=f"#profile/{self.profiles[rel]}", profile=True)
        if not self.site.media.allowed(rel):
            return nowhere
        return dict(
            nowhere, href=_encoded(self.site.media.href(rel)) + (f"#{quote(fragment)}" if fragment else ""),
            image=Path(rel).suffix.lower() in IMAGE_EXTENSIONS)


# --------------------------------------------------------------------------- text outputs


def _cell(value):
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;")


def _table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines + [""]


def _status(value):
    return str(value or "").replace("_", " ")


def render_csv(site):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for n, slot in sorted(site.graph.slots.items()):
        p = site.by_id[slot["person_id"]]
        birth, death = p.get("birth", {}), p.get("death", {})
        writer.writerow([
            p["id"], n, n.bit_length(), p["name"], p.get("sex", ""), p["status"], p.get("confidence", ""),
            slot["effective"], birth.get("date", ""), birth.get("place", ""), death.get("date", ""),
            death.get("place", ""), "; ".join(x["person_id"] for x in p["parents"] if x["slot"]), p.get("warm_with", ""),
        ])
    return buffer.getvalue()


def _person_md(site, pid):
    return f"[{site.name(pid)}](tree.html#{pid})"


def render_ascii(site):
    slots, lines = site.graph.slots, []

    def label(n):
        p = site.by_id[slots[n]["person_id"]]
        bits = [f"{n}. {p['name']}", p.get("lifespan") or "", _status(p["status"])]
        if slots[n]["link"] not in (None, "confirmed"):
            bits.append(f"{slots[n]['link']} link")
        elif slots[n]["weak"]:
            bits.append("via tentative link")
        return "  ".join([bits[0], *(f"[{b}]" if k else f"({b})" for k, b in enumerate(bits[1:]) if b)])

    def walk(n, prefix):
        above = [m for m in (2 * n, 2 * n + 1) if m in slots]
        for m in above:
            last = m == above[-1]
            branch = "~~ " if slots[m]["link"] != "confirmed" else "-- "
            lines.append(f"{prefix}{'`' if last else '|'}{branch}{label(m)}")
            walk(m, prefix + ("    " if last else "|   "))

    if 1 in slots:
        lines.append(label(1))
        walk(1, "")
    return lines


def render_genealogy(site):
    stats, out = site.stats(), [f"# {_cell(site.title)}", ""]
    out += [
        "Generated from `data/` by `build_site.py`. Edit the data, not this file.", "",
        f"{stats['direct_line']} people on the direct line across {stats['generations']} generations, "
        f"{stats['people']} people recorded in all, {stats['sources']} sources. "
        "The [family tree](tree.html), the [associates](associates.md) and the "
        "[human handoff queue](human-handoff.md) are built from the same data.", "",
        "## Generation coverage", "",
    ]
    out += _table(
        ["Generation", "Who", "Found", "Possible", "Coverage", "Confirmed line", "Via a tentative link"],
        [[c["generation"], c["label"], c["found"], c["possible"], _percent(c["found"], c["possible"]),
          c["confirmed_line"], c["tentative_line"]] for c in stats["coverage"]])
    out += ["## Status and confidence", "", "Direct line only. A line is only as certain as its weakest parent link.", ""]
    out += _table(["Status", "People"], [[_status(k), v] for k, v in stats["by_status"].items()])
    out += _table(["Weakest link to the proband", "People"], list(stats["by_effective_confidence"].items()))
    out += _table(["Confidence in the person's own record", "People"], list(stats["by_confidence"].items()))

    out += ["## Load-bearing tentative links", ""]
    if site.links:
        out += ["Each row is a parent link that is not yet confirmed. Upstream counts the ancestors beyond the "
                "named parents who fall away if the link is wrong.", ""]
        out += _table(
            ["Child", "Tentative parents", "Family", "Link", "Upstream", "Line", "Decision", "Why"],
            [[_person_md(site, r["child_id"]), ", ".join(_person_md(site, p) for p in r["parent_ids"])
              or ("not recorded" if r["family_id"] else "withheld"),
              r["family_id"], r["confidence"], r["upstream"], "direct" if r["direct"] else "collateral",
              r.get("decision_id") or "", r.get("rationale") or ""] for r in site.links])
    else:
        out += ["Every recorded parent link is confirmed.", ""]

    out += ["## Unresolved conflicts", ""]
    if site.conflicts:
        out += _table(["Person", "Field", "Values"], [
            [_person_md(site, c["person_id"]), c["field"], "; ".join(c["values"])] for c in site.conflicts])
    else:
        out += ["None recorded.", ""]

    queue = site.warming_queue()
    out += ["## Warming queue", ""]
    if site.clean:
        out += [NOTES_LEFT_OUT, ""]
    elif queue:
        out += ["Nearest generations first.", ""]
        out += _table(["Generation", "Number", "Person", "Status", "Weakest link", "What settles the next step"], [
            [p["generation"], p["ahnentafel"], _person_md(site, p["id"]), _status(p["status"]),
             p["effective_confidence"], p["warm_with"]] for p in queue])
    else:
        out += ["No open next steps recorded.", ""]
    bare = [p for p in site.direct if p["status"] in ("partial", "low_confidence", "cold") and not p.get("warm_with")]
    if bare and not site.clean:
        out += [f"No next step is recorded for {len(bare)} more: " + ", ".join(_person_md(site, p["id"]) for p in bare) + ".", ""]

    out += ["## Pedigree", "", "Father above mother. `~~` marks a probable or candidate parent link.", "", "```text"]
    out += render_ascii(site) or ["No proband set."]
    return "\n".join(out + ["```", ""])


def _percent(part, whole):
    value = 100 * part / whole
    return f"{value:.0f}%" if value >= 1 or not part else "under 1%"


def _source_links(site, ids):
    links = []
    for sid in ids:
        source = site.sources[sid]
        file = next((f for f in site.files if f["source_id"] == sid), None)
        target = _encoded(file["path"]) if file else source["url"]
        title = re.sub(r"[\[\]]", "", source["title"])
        target = target.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
        links.append(f"[{title}]({target})" if target else title)
    return "; ".join(links)


def render_associates(site):
    out = ["# Associates", "", "Neighbors, witnesses, informants and others found beside the family in the records "
           f"for {_cell(site.title)}. Generated from `data/associates.jsonl`.", ""]
    if not site.associates:
        return "\n".join(out + ["None recorded.", ""])
    for category in CATEGORIES:
        rows = [a for a in site.associates if a["category"] == category]
        if not rows:
            continue
        out += [f"## {CATEGORY_LABELS[category]}", ""]
        out += _table(["ID", "Name", "Context", "Place", "Connected to", "Relationship", "Sources"], [
            [a["id"], a["name"] + (" (private)" if a.get("private") else ""), a["event_context"], a["location"],
             ", ".join(_person_md(site, p) for p in a["person_ids"]), a["relationship_status"],
             _source_links(site, a["source_ids"])] for a in rows])
    return "\n".join(out)


def handoff_searches(site):
    """Open searches only a person can finish. A later row that answers or supersedes one closes it."""
    store, open_rows = site.store, {}
    qid_re = re.compile(r"\bQ-\d{4}\b")
    superseded = set()
    for row in store.searches:
        cur_id = str(row.get("id") or "")
        for ref in _as_list(row.get("supersedes")):
            if isinstance(ref, str) and ref and ref != cur_id:
                superseded.add(ref)
        blob = " ".join(str(row.get(k) or "") for k in ("collection", "query", "notes", "coverage"))
        for ref in qid_re.findall(blob):
            if cur_id and ref < cur_id:
                superseded.add(ref)
    for index, row in enumerate(store.searches):
        if row.get("id") in superseded:
            continue
        key = json.dumps([sorted(map(str, _as_list(row.get("target_ids")))), row.get("host"), row.get("repository"),
                          row.get("collection"), row.get("query")], ensure_ascii=False)
        if row.get("outcome") in ("found", "none"):
            open_rows.pop(key, None)
        elif row.get("outcome") in HANDOFF_OUTCOMES:
            open_rows.setdefault(key, []).append((index, row))
    rows = [r for _, r in sorted((pair for group in open_rows.values() for pair in group), key=lambda p: p[0])]
    if site.clean:
        rows = [r for r in rows if _as_list(r.get("target_ids"))
                and not any(site.privacy.is_target_private(t) for t in _as_list(r["target_ids"]))
                and not site.privacy.names_living(" ".join(str(v) for v in r.values()))]
    return rows


def render_handoff(site):
    text, unreviewed = site.privacy.text, site.privacy.unreviewed
    out = ["# Human handoff", "", f"Open work for {_cell(site.title)} that needs a person: a login, an order, a visit "
           "or a decision. Generated from `data/`.", ""]
    rows = handoff_searches(site)
    out += ["## Searches to finish by hand", ""]
    if not rows:
        out += ["None open.", ""]
    groups = {}
    for row in rows:
        host, repository = text(row.get("host")).strip(), text(row.get("repository")).strip()
        groups.setdefault(" / ".join(dict.fromkeys(v for v in (host, repository) if v)) or "Repository not recorded", []).append(row)
    for name in sorted(groups, key=str.casefold):
        out += [f"### {_cell(name)}", ""]
        for row in groups[name]:
            people = [site.store.resolve(t) for t in _as_list(row.get("target_ids"))]
            title = text(row.get("collection")) or "Search"
            out.append(f"- [ ] **{_cell(title)}** ({HANDOFF_OUTCOMES[row['outcome']].lower()}, {row.get('id') or 'no ID'})")
            fields = [
                ("For", ", ".join(_person_md(site, p) for p in people if p)), ("Query", _code(unreviewed(row.get("query")))),
                ("Coverage so far", _cell(unreviewed(row.get("coverage")))), ("Resume at", _code(text(row.get("resume_cursor")))),
                ("Reason", _cell(unreviewed(row.get("notes")))), ("Reopen if", _cell(unreviewed(row.get("reopen_if")))),
            ]
            out += [f"  - {label}: {value}" for label, value in fields if value]
        out.append("")

    near = [p for p in site.warming_queue() if p["generation"] <= HANDOFF_GENERATION]
    out += ["## Next evidence for near ancestors", "", f"Generations 1 to {HANDOFF_GENERATION}, nearest first.", ""]
    out += [f"- [ ] **{_person_md(site, p['id'])}** (generation {p['generation']}, {_status(p['status'])}): "
            f"{_cell(p['warm_with'])}" for p in near] or [NOTES_LEFT_OUT if site.clean else "None open."]
    out.append("")

    notes = [unreviewed(n) for n in _as_list(site.store.meta.get("human_handoff_notes"))]
    notes = [n for n in notes if n.strip()]
    if notes:
        out += ["## Notes", ""] + [f"- [ ] {_cell(n)}" for n in notes] + [""]
    return "\n".join(out)


def _code(value):
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return ""
    fence = "``" if "`" in value else "`"
    pad = " " if "`" in value else ""
    return f"{fence}{pad}{value}{pad}{fence}"


# --------------------------------------------------------------------------- viewer


def _tone(person, tentative):
    """Which accent a person carries. Doubt about the line outranks progress on the record."""
    if person["status"] == "living":
        return "living"
    if tentative or person["status"] == "low_confidence":
        return "tentative"
    return person["status"] if person["status"] in ("complete", "partial", "cold") else "partial"


def _tag(slot):
    if slot["link"] not in (None, "confirmed"):
        return "tentative link"
    return "via tentative link" if slot["weak"] else ""


def render_pedigree(site):
    """The pedigree as nested lists. The connectors between cards are CSS borders."""
    slots, esc = site.graph.slots, html.escape

    def node(n):
        slot, person = slots[n], site.by_id[slots[n]["person_id"]]
        up = [m for m in (2 * n, 2 * n + 1) if m in slots]
        generation, link, tag = n.bit_length(), slot["link"] or "confirmed", _tag(slot)
        side = "" if n == 1 else "maternal" if (n >> (generation - 2)) & 1 else "paternal"
        images = sum(1 for m in person.get("media", []) if site.image_ids.get(m["id"]))
        folded = bool(up) and generation >= OPEN_GENERATIONS
        classes = ["node", "m" if n % 2 else "f"] + ["tentative"] * bool(slot["weak"]) + ["cold"] * (person["status"] == "cold")
        if up and all(slots[m]["link"] != "confirmed" for m in up):
            classes.append("stub-dashed")
        fold = (
            f'<button type="button" class="fold" aria-expanded="{str(not folded).lower()}" '
            f'aria-label="Parents of {esc(person["name"])}">{"▸" if folded else "▾"}</button>') if up else ""
        years = person.get("lifespan")
        second = f'<span class="years">{esc(years)}</span>' if years else f"<span>{esc(relation_label(n).capitalize())}</span>"
        return (
            f'<li class="{" ".join(classes)}" data-n="{n}" data-id="{esc(person["id"])}" data-generation="{generation}" '
            f'data-side="{side}" data-link="{link}" data-tone="{_tone(person, slot["weak"])}">'
            f'<i class="elbow" aria-hidden="true"></i><div class="hold"><div class="card">'
            f'<button type="button" class="open" data-person="{esc(person["id"])}">'
            f'<span class="name">{esc(person["name"])}</span>'
            f'<span class="line">{second}'
            + (f'<span class="count">{images} image{"s" if images > 1 else ""}</span>' if images else "")
            + f'</span><span class="line"><span class="status">{esc(_status(person["status"]).capitalize())}</span>'
            + (f'<span class="tag">{tag}</span>' if tag else "")
            + f"</span></button>{fold}</div></div>"
            + (f'<ul class="up"{" hidden" if folded else ""}>{"".join(node(m) for m in up)}</ul>' if up else "")
            + "</li>")

    if 1 not in slots:
        return '<p class="empty">No proband is set yet. Add <code>proband_id</code> to data/meta.json.</p>'
    return f'<ul class="root">{node(1)}</ul>'


def render_html(site):
    stats, esc = site.stats(), html.escape
    payload = json.dumps(site.payload(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    payload = payload.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    facts = [
        (stats["direct_line"], "in the direct line"), (stats["generations"], "generations"),
        (stats["conflicts"], "open conflicts"),
    ]
    pills = lambda group, counts, tones: "".join(
        f'<button type="button" class="pill" data-filter="{group}" data-value="{key}" data-tone="{tones.get(key, key)}" '
        f'aria-pressed="false">{esc(_status(key).capitalize())}{" line" if group == "link" else ""} <b>{value}</b></button>'
        for key, value in counts.items() if value)
    profiles = "".join(
        f'<article class="prose" id="profile-{esc(p["slug"])}" data-slug="{esc(p["slug"])}" data-title="{esc(p["title"])}" '
        f'data-owner="{esc(p["person_id"])}" hidden>{p["html"]}</article>' for p in site.profiles)
    present = [c for c in CATEGORIES if any(a["category"] == c for a in site.associates)]
    tokens = {
        "TITLE": esc(site.title), "CSS": _CSS, "JS": _JS.replace("OPEN_GENERATIONS", str(OPEN_GENERATIONS)), "DATA": payload, "PEDIGREE": render_pedigree(site),
        "FACTS": "".join(f"<span><b>{esc(str(v))}</b> {esc(k)}</span>" for v, k in facts),
        "STATUS_PILLS": pills("status", stats["by_status"], {"low_confidence": "tentative"}),
        "LINK_PILLS": pills("link", stats["by_effective_confidence"],
                            {"confirmed": "complete", "probable": "tentative", "candidate": "tentative"}),
        "PROFILES": profiles, "NO_PROFILES": "" if site.profiles else " hidden",
        "NO_ASSOCIATES": "" if site.associates else " hidden",
        "PRIVATE_MARK": "" if site.clean else '<span class="private-mark" title="Includes living people. '
                                              'Build with --clean for a copy to share.">Private copy</span>',
        "CATEGORIES": "".join(f'<option value="{c}">{esc(CATEGORY_LABELS[c])}</option>' for c in present),
    }
    return re.sub(r"%%([A-Z_]+)%%", lambda m: tokens[m.group(1)], _PAGE)


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="referrer" content="no-referrer">
<title>%%TITLE%%</title>
<style>%%CSS%%</style>
</head>
<body data-view="tree" data-side="all">
<header class="top">
  <h1>%%TITLE%%</h1>%%PRIVATE_MARK%%
  <nav class="tabs" aria-label="Views">
    <button type="button" data-view="tree">Tree</button>
    <button type="button" data-view="outline">Outline</button>
    <button type="button" data-view="profiles"%%NO_PROFILES%%>Profiles</button>
    <button type="button" data-view="associates"%%NO_ASSOCIATES%%>Associates</button>
  </nav>
  <div class="find">
    <input type="search" id="q" placeholder="Name, place or ID" aria-label="Search people" autocomplete="off" spellcheck="false">
    <span id="tally" aria-live="polite"></span>
    <div id="hits" hidden></div>
  </div>
</header>
<nav class="segments" aria-label="Sections">
  <button type="button" data-segment="all">Tree</button>
  <button type="button" data-segment="paternal">Paternal</button>
  <button type="button" data-segment="maternal">Maternal</button>
  <button type="button" data-segment="profiles"%%NO_PROFILES%%>Profiles</button>
  <button type="button" data-segment="search">Search</button>
</nav>
<div class="bar">
  <div class="group switch" role="group" aria-label="Layout">
    <button type="button" class="pill" data-view="cards">Cards</button>
    <button type="button" class="pill" data-view="tree">Graph</button>
    <button type="button" class="pill" data-view="outline">Outline</button>
    <button type="button" class="pill" data-view="associates"%%NO_ASSOCIATES%%>Associates</button>
  </div>
  <div class="group sides" role="group" aria-label="Branch">
    <button type="button" class="pill" data-side="all">All</button>
    <button type="button" class="pill" data-side="paternal">Paternal</button>
    <button type="button" class="pill" data-side="maternal">Maternal</button>
  </div>
  <div class="group filters" role="group" aria-label="Status">%%STATUS_PILLS%%</div>
  <div class="group filters" role="group" aria-label="Weakest link to the proband">%%LINK_PILLS%%</div>
  <div class="facts">%%FACTS%%</div>
</div>
<main>
  <section id="view-tree" aria-label="Pedigree" tabindex="-1">%%PEDIGREE%%</section>
  <div class="group zoom" role="group" aria-label="Zoom">
    <button type="button" class="pill" id="unfold">Expand all</button>
    <button type="button" class="pill" id="zoom-out" aria-label="Zoom out">−</button>
    <button type="button" class="pill" id="zoom-fit" title="Fit the open branches">Fit</button>
    <button type="button" class="pill" id="zoom-in" aria-label="Zoom in">+</button>
  </div>
  <section id="view-cards" aria-label="Generations" hidden></section>
  <section id="view-outline" aria-label="Outline" hidden>
    <form class="jump" id="jump">
      <span id="levels" class="group"></span>
      <label>Go to number or ID <input id="jump-to" inputmode="text" autocomplete="off" size="8"></label>
      <button type="submit" class="pill">Go</button>
    </form>
    <div id="outline"></div>
  </section>
  <section id="view-profiles" aria-label="Profiles" hidden>
    <nav id="profile-list" aria-label="Profiles"></nav>
    <div id="reader" tabindex="-1">%%PROFILES%%</div>
  </section>
  <section id="view-associates" aria-label="Associates" hidden>
    <form class="jump" onsubmit="return false">
      <label>Find <input type="search" id="fan-q" placeholder="Name, place or context" autocomplete="off"></label>
      <label>Kind <select id="fan-kind"><option value="">All kinds</option>%%CATEGORIES%%</select></label>
      <span id="fan-tally" aria-live="polite"></span>
    </form>
    <table id="fan"><thead><tr><th scope="col">Name</th><th scope="col">Kind</th><th scope="col">Context</th><th scope="col">Connected to</th><th scope="col">Relationship</th><th scope="col">Sources</th></tr></thead><tbody></tbody></table>
  </section>
  <section id="view-search" aria-label="Search results" hidden></section>
  <aside id="drawer" role="dialog" aria-labelledby="drawer-name" hidden></aside>
</main>
<div id="scrim" hidden></div>
<div id="lightbox" role="dialog" aria-modal="true" aria-label="Record image" hidden>
  <div class="stage"><img id="lightbox-image" alt=""></div>
  <button type="button" id="lightbox-close" aria-label="Close image">×</button>
  <button type="button" id="lightbox-prev" aria-label="Previous image">‹</button>
  <button type="button" id="lightbox-next" aria-label="Next image">›</button>
  <p><span id="lightbox-count"></span> <span id="lightbox-caption"></span></p>
</div>
<noscript><p class="empty">Details, search and profiles need JavaScript. The pedigree above works without it.</p></noscript>
<script type="application/json" id="data">%%DATA%%</script>
<script>%%JS%%</script>
</body>
</html>
"""

_CSS = r"""
:root{
  --bg:#13161a;--panel:#181c21;--card:#1e2329;--raised:#272d35;--line:#333b45;--wire:#596573;
  --text:#e7eaee;--soft:#a5afbb;--link:#8fbfe8;
  --complete:#74c69a;--partial:#7db2e2;--tentative:#e3aa5f;--cold:#8b96a3;--living:#a7b0bb;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --card-w:252px;--card-h:88px;--half:54px;--gap:52px;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{-webkit-text-size-adjust:100%}
body{margin:0;height:100dvh;display:flex;flex-direction:column;overflow:hidden;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
button,input,select{font:inherit;color:inherit}
button{background:none;border:0;padding:0;cursor:pointer;text-align:left}
a{color:var(--link);text-underline-offset:2px}
:focus-visible{outline:2px solid var(--link);outline-offset:2px}
section:focus,#reader:focus{outline:none}
h1,h2,h3,h4,p{margin:0}
code,.years,.id{font-family:var(--mono);font-size:.92em}
.years,.id{white-space:nowrap}
[data-tone=complete]{--tone:var(--complete)}[data-tone=partial]{--tone:var(--partial)}
[data-tone=tentative]{--tone:var(--tentative)}[data-tone=cold]{--tone:var(--cold)}[data-tone=living]{--tone:var(--living)}

/* header */
.top{display:flex;align-items:center;gap:12px 20px;padding:10px 20px;background:var(--panel);border-bottom:1px solid var(--line)}
h1{font-size:17px;font-weight:650;line-height:1.3;letter-spacing:-.005em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.private-mark{flex:none;font-size:12px;color:var(--soft);border:1px solid var(--line);border-radius:4px;padding:1px 7px}
.tabs{display:flex;gap:2px;margin-left:8px}
.tabs button{padding:6px 12px;border-radius:6px;color:var(--soft)}
.tabs button:hover{color:var(--text);background:var(--card)}
.tabs button[aria-current=page]{color:var(--text);background:var(--raised)}
.find{position:relative;margin-left:auto;display:flex;align-items:center;gap:10px}
.find input,.jump input,.jump select{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 10px}
.find input{width:260px}
input::placeholder{color:var(--soft);opacity:1}
#tally,#fan-tally{color:var(--soft);font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}
#tally{order:-1}
#hits{position:absolute;z-index:20;top:calc(100% + 8px);right:0;width:340px;max-height:60vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px;box-shadow:0 12px 32px #0009;padding:4px}
.hit{display:grid;grid-template-columns:1fr auto;gap:0 12px;width:100%;padding:7px 10px;border-radius:5px}
.hit:hover,.hit:focus-visible{background:var(--raised)}
.hit small{font-size:12px;color:var(--soft)}
.hit .years{font-size:12px;color:var(--soft);align-self:center;white-space:nowrap}
.hit small{grid-column:1/-1}
.empty{padding:28px;color:var(--soft)}

/* facts and filters */
.segments{display:none}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 18px;padding:8px 20px;border-bottom:1px solid var(--line)}
.facts{display:flex;flex-wrap:wrap;gap:2px 16px;color:var(--soft);font-size:13px;margin-left:auto}
.facts b{color:var(--text);font-weight:600;font-variant-numeric:tabular-nums}
.group{display:flex;gap:4px;align-items:center}
.pill{padding:3px 10px;border:1px solid var(--line);border-radius:6px;font-size:13px;color:var(--soft);white-space:nowrap}
.pill:hover{color:var(--text);border-color:var(--wire)}
.pill[aria-pressed=true]{color:var(--text);background:var(--raised);border-color:var(--wire)}
.pill b{font-weight:500;font-variant-numeric:tabular-nums}
.filters .pill::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--tone);margin-right:7px;vertical-align:1px}
.filters .pill[aria-pressed=true]{border-color:var(--tone)}
.switch{display:none}
.zoom{position:absolute;left:16px;bottom:16px;z-index:5;padding:4px;background:var(--panel);border:1px solid var(--line);border-radius:9px}
.zoom .pill{min-width:32px;text-align:center}
body:not([data-view=tree]) .zoom{display:none}
body[data-view=profiles] .bar,body[data-view=associates] .facts,body[data-view=associates] .sides,body[data-view=associates] .filters{display:none}

main{flex:1;min-height:0;display:flex;position:relative}
main>section{flex:1;min-width:0;overflow:auto}

/* pedigree: each card sits on the seam between its father's row and its mother's row */
#view-tree{cursor:grab;user-select:none;-webkit-user-select:none;overscroll-behavior:contain}
#view-tree.dragging{cursor:grabbing}
.root,.up{list-style:none;margin:0;padding:0}
.root{width:max-content;padding:28px 60px 28px 0;margin-left:-24px}
.up{display:contents}
.node{display:grid;grid-template-columns:var(--gap) var(--card-w) max-content;grid-template-rows:minmax(var(--half),auto) minmax(var(--half),auto);width:max-content}
.up>.node{grid-column:3}
.up>.node.f{grid-row:1;align-self:end}
.up>.node.m{grid-row:2;align-self:start}
.hold{grid-column:2;grid-row:1;align-self:end;height:0;position:relative;z-index:1}
.card{position:relative;height:var(--card-h);transform:translateY(-50%);background:var(--card);border:1px solid color-mix(in srgb,var(--tone) 52%,var(--line));border-radius:8px;transition:opacity .15s}
.node.cold>.hold>.card{border-style:dashed;background:var(--bg)}
.card:hover{background:var(--raised)}
.card.active{border-color:var(--tone);box-shadow:0 0 0 2px color-mix(in srgb,var(--tone) 45%,transparent)}
.card.dim{opacity:.25}
.open{display:flex;flex-direction:column;justify-content:space-between;width:100%;height:100%;padding:9px 18px 9px 13px;border-radius:7px}
.open .name{font-weight:600;line-height:1.3;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.line{display:flex;justify-content:space-between;gap:8px;font-size:12px;line-height:1.4;color:var(--soft);white-space:nowrap}
.status{color:var(--tone)}
.status::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--tone);margin-right:6px;vertical-align:1px}
.tag{color:var(--tentative);border:1px dashed color-mix(in srgb,var(--tentative) 65%,transparent);border-radius:4px;padding:0 5px;font-size:12px;line-height:1.35;white-space:nowrap}
.elbow{grid-column:1;margin-left:calc(var(--gap)/2);border:0 solid var(--wire)}
.root>.node>.elbow{display:none}
.node.f>.elbow{grid-row:2;border-width:2px 0 0 2px;border-top-left-radius:10px;margin-top:-1px}
.node.m>.elbow{grid-row:1;border-width:0 0 2px 2px;border-bottom-left-radius:10px;margin-bottom:-1px}
.node.tentative>.elbow{border-color:color-mix(in srgb,var(--tentative) 60%,var(--line))}
.node[data-link=probable]>.elbow,.node[data-link=candidate]>.elbow{border-style:dashed;border-color:var(--tentative)}
.node:has(>.up:not([hidden]))>.hold>.card::after{content:"";position:absolute;left:100%;top:calc(50% - 1px);width:calc(var(--gap)/2);border-top:2px solid var(--wire)}
.node.tentative:has(>.up:not([hidden]))>.hold>.card::after{border-color:color-mix(in srgb,var(--tentative) 60%,var(--line))}
.node.stub-dashed:has(>.up:not([hidden]))>.hold>.card::after{border-top-style:dashed;border-color:var(--tentative)}
.fold{position:absolute;z-index:2;right:-12px;top:50%;margin-top:-12px;width:24px;height:24px;border-radius:50%;background:var(--raised);border:1px solid var(--wire);font-size:18px;line-height:21px;text-align:center;color:var(--text)}
.fold::before{content:"";position:absolute;inset:-8px}
.fold:hover{border-color:var(--text)}

/* generation cards */
#view-cards,#view-search{padding:12px 16px 40px}
#view-search:not([hidden]){display:grid;gap:8px;align-content:start}
#view-search h2{font-size:16px;margin-top:16px}
.gen{margin-bottom:10px}
.gen>summary{display:flex;align-items:baseline;gap:10px;padding:10px 0;font-size:16px;font-weight:600;cursor:pointer;list-style:none}
.gen>summary::-webkit-details-marker{display:none}
.gen>summary::after{content:"▸";margin-left:auto;color:var(--soft)}
.gen[open]>summary::after{content:"▾"}
.gen>summary small{font-size:13px;font-weight:400;color:var(--soft)}
.couple{display:grid;gap:8px;margin-bottom:16px}
.couple>p{font-size:13px;color:var(--soft)}
.person{display:grid;gap:3px;width:100%;min-height:64px;padding:11px 14px;background:var(--card);border:1px solid color-mix(in srgb,var(--tone) 52%,var(--line));border-radius:8px}
.person[data-tone=cold]{border-style:dashed;background:var(--bg)}
.person .name{font-weight:600;font-size:16px;line-height:1.3}
.person .line{font-size:13px;white-space:normal;flex-wrap:wrap}

/* outline */
#view-outline,#view-associates{padding:0 20px 40px}
.jump{position:sticky;top:0;z-index:3;display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;padding:12px 0;background:var(--bg);color:var(--soft);font-size:13px}
.jump input,.jump select{margin-left:6px;color:var(--text)}
#levels{flex-wrap:wrap}
#outline ul{list-style:none;margin:0;padding:0 0 0 22px}
#outline>ul{padding:0}
#outline ul ul{border-left:1px solid var(--line);margin-left:11px;padding-left:10px}
#outline li.loose>ul,#outline li[data-link=probable],#outline li[data-link=candidate]{border-left-color:var(--tentative)}
.row{display:flex;align-items:center;gap:4px;border-radius:6px}
.row:hover{background:var(--card)}
.row.active{background:var(--raised)}
.row .twist{width:24px;height:30px;text-align:center;color:var(--soft);flex:none}
.row .entry{flex:1;min-width:0;display:flex;flex-wrap:wrap;align-items:baseline;gap:0 12px;padding:5px 8px 5px 0}
.row .id{color:var(--soft);min-width:34px}
.row .name{font-weight:550}
.row .years,.row small{color:var(--soft);font-size:12px}
.row .status{font-size:12px;margin-left:auto}

/* profiles */
#view-profiles{display:flex;overflow:hidden}
#profile-list{flex:none;width:260px;overflow:auto;padding:20px 12px;border-right:1px solid var(--line)}
#profile-list>button{display:block;width:100%;padding:8px 12px;border-radius:6px}
#profile-list>button:hover{background:var(--card)}
#profile-list>button[aria-current=true]{background:var(--raised)}
#profile-list small{display:block;color:var(--soft);font-size:12px}
#profile-list ol{list-style:none;margin:4px 0 12px;padding:0 0 0 12px}
#profile-list ol a{display:block;padding:3px 0;font-size:13px;color:var(--soft);text-decoration:none}
#profile-list ol a:hover{color:var(--text)}
#reader{flex:1;min-width:0;overflow:auto;padding:28px 40px 80px;scroll-behavior:smooth}
.prose{max-width:760px;margin:0 auto;font-size:16px;line-height:1.65;overflow-wrap:break-word}
.prose>*+*{margin-top:1em}
.prose h2{font-size:28px;line-height:1.2;letter-spacing:-.015em;text-wrap:balance}
.prose h3{font-size:20px;line-height:1.3;margin-top:2em;letter-spacing:-.005em}
.prose h4,.prose h5,.prose h6{font-size:16px;margin-top:1.6em}
.prose h2+*,.prose h3+*,.prose h4+*{margin-top:.6em}
.prose ul,.prose ol{padding-left:1.5em}
.prose li+li{margin-top:.4em}
.prose li>ul,.prose li>ol{margin-top:.4em}
.prose blockquote{margin-left:0;margin-right:0;padding:2px 0 2px 18px;border-left:2px solid var(--wire);color:var(--soft)}
.prose blockquote p+p{margin-top:.7em}
.prose hr{border:0;border-top:1px solid var(--line);margin:2em 0}
.prose pre{overflow:auto;padding:12px;background:var(--card);border-radius:6px;font-size:14px}
.prose code{background:var(--card);border-radius:3px;padding:.1em .3em;font-size:.88em}
.prose pre code{background:none;padding:0}
.prose figure{margin:1.4em 0}
.prose figcaption{margin-top:8px;font-size:14px;line-height:1.5;color:var(--soft)}
.photo{display:block;cursor:zoom-in;border-radius:6px;overflow:hidden;background:var(--card);max-width:100%}
.photo img{display:block;max-width:100%;max-height:520px;min-width:60px;min-height:40px}
.scroll{overflow-x:auto}
.prose table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.5}
.prose th,.prose td{text-align:left;vertical-align:top;padding:8px 14px 8px 0;border-bottom:1px solid var(--line);min-width:90px;overflow-wrap:normal}
.prose th{font-weight:600}
.prose tbody th{white-space:nowrap}
.cite{font-size:.82em;text-decoration:none;font-variant-numeric:tabular-nums}
.prose li:target,.prose li.found{background:var(--raised);box-shadow:0 0 0 6px var(--raised);border-radius:2px}
.back{margin:0 auto 18px;max-width:760px;display:flex;gap:8px}

/* associates */
#fan{border-collapse:collapse;width:100%;min-width:760px;font-size:13px}
#fan th,#fan td{text-align:left;vertical-align:top;padding:10px 16px 10px 0;border-bottom:1px solid var(--line)}
#fan th{color:var(--soft);font-weight:500}
#fan td:first-child{font-weight:600;font-size:14px}
#fan td a,#fan td>span{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden}
#fan td a+a{margin-top:6px}
#fan-q{width:240px}
#fan small{display:block;color:var(--soft);font-size:12px;font-weight:400}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{display:inline-flex;flex-wrap:wrap;align-items:baseline;gap:0 7px;padding:4px 10px;background:var(--card);border:1px solid var(--line);border-radius:6px;font-size:13px}
button.chip:hover{border-color:var(--wire);background:var(--raised)}
.chip small{font-size:12px;color:var(--soft)}
.chip.doubt{border:1px dashed var(--tentative)}

/* drawer */
#drawer{flex:none;width:420px;overflow:auto;background:var(--panel);border-left:1px solid var(--line);padding:0 20px 40px;overflow-wrap:anywhere;overscroll-behavior:contain}
.head{position:sticky;top:0;z-index:2;display:flex;align-items:flex-start;gap:12px;padding:18px 0 10px;background:var(--panel)}
.head h2{flex:1;font-size:20px;line-height:1.25;letter-spacing:-.01em;text-wrap:balance}
.head h2:focus{outline:none}
.close{flex:none;width:32px;height:32px;margin:-4px -6px 0 0;border-radius:6px;font-size:22px;line-height:28px;text-align:center;color:var(--soft)}
.close:hover{background:var(--raised);color:var(--text)}
.sub{color:var(--soft);font-size:13px}
.sub+.sub{margin-top:2px}
.badges{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0 0}
.badge{font-size:12px;padding:1px 8px;border:1px solid var(--line);border-radius:4px;color:var(--soft)}
.badge.status{border-color:color-mix(in srgb,var(--tone) 55%,var(--line));color:var(--tone)}
.warning{margin-top:14px;padding:10px 12px;border:1px dashed var(--tentative);border-radius:6px;font-size:13px}
.warning b{color:var(--tentative);font-weight:600}
.moves{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:14px}
.moves button{padding:6px 10px;min-height:46px;background:var(--card);border:1px solid var(--line);border-radius:6px;min-width:0}
.moves button:not(:disabled):hover{border-color:var(--wire);background:var(--raised)}
.moves small{display:block;font-size:12px;color:var(--soft);line-height:1.3}
.moves span{display:block;font-size:13px;line-height:1.35;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.moves button:disabled{cursor:default;background:none}
.moves button:disabled span{color:var(--soft)}
.read{display:block;width:100%;margin-top:10px;padding:9px 12px;border-radius:6px;background:#2b4257;color:#e9f3fc;font-weight:550}
.read:hover{background:#34506a}
#drawer h3{font-size:14px;font-weight:650;margin:24px 0 8px}
.next{padding:10px 12px;background:var(--card);border-radius:6px;font-size:14px}
#drawer .next h3{margin:0 0 4px}
.next{margin-top:16px}
.events{list-style:none;margin:0;padding:0}
.events li{display:grid;grid-template-columns:104px 1fr;gap:0 12px;padding:8px 0;border-top:1px solid var(--line);font-size:14px}
.events li:first-child{border-top:0;padding-top:0}
.events time{font-family:var(--mono);font-size:12px;line-height:1.75;color:var(--soft)}
.events p{line-height:1.45}
.events p+p{margin-top:2px;color:var(--soft);font-size:13px}
.events .conflict{color:var(--tentative);font-size:13px}
.method{display:inline-block;font-size:12px;line-height:1.4;padding:0 6px;margin-left:4px;border-radius:4px;border:1px solid var(--line);color:var(--soft)}
.method[data-method=image]{color:var(--complete);border-color:color-mix(in srgb,var(--complete) 45%,var(--line))}
.kin{margin-bottom:12px}
.kin>p{font-size:13px;color:var(--soft);margin-bottom:5px}
.kin>.events{margin:10px 0}
.thumbs{display:grid;grid-template-columns:1fr 1fr;gap:12px 10px}
.thumb{width:100%;cursor:zoom-in}
.thumb img{display:block;width:100%;height:112px;object-fit:cover;object-position:top;background:var(--card);border:1px solid var(--line);border-radius:6px}
.thumb:hover img{border-color:var(--wire)}
.thumb.gone img{visibility:hidden}
.thumb.gone{cursor:default}
.thumb.gone::before{content:"Image file not found";display:block;margin-bottom:-20px;font-size:12px;color:var(--soft)}
.thumb span{display:block;font-size:12px;line-height:1.4;color:var(--soft);margin-top:5px}
.thumb em{font-style:normal;color:var(--tentative);margin-right:5px}
.plain{white-space:pre-line;font-size:14px}
.sources{margin:0;padding:0;list-style:none;font-size:13px}
.sources li{padding:7px 0;border-top:1px solid var(--line)}
.sources li:first-child{border-top:0;padding-top:0}
.sources li>*+*{margin-top:2px}
.sources small{display:block;color:var(--soft);font-size:12px}
#scrim{position:fixed;inset:0;z-index:29;background:#0009}

/* lightbox */
#lightbox{position:fixed;inset:0;z-index:50;display:flex;flex-direction:column;background:#0a0c0ff2}
#lightbox .stage{flex:1;min-height:0;display:flex;overflow:auto;padding:16px 64px 8px}
#lightbox img{margin:auto;max-width:100%;max-height:100%;cursor:zoom-in;border-radius:3px}
#lightbox.actual img{max-width:none;max-height:none;cursor:zoom-out}
#lightbox p{padding:8px 64px 18px;text-align:center;font-size:14px;color:var(--text);max-height:30vh;overflow:auto}
#lightbox-count{color:var(--soft);font-variant-numeric:tabular-nums;margin-right:8px}
#lightbox>button{position:absolute;width:44px;height:44px;border-radius:8px;background:var(--card);font-size:24px;line-height:40px;text-align:center}
#lightbox>button:hover{background:var(--raised)}
#lightbox-close{top:12px;right:12px}
#lightbox-prev{left:12px;top:calc(50% - 22px)}
#lightbox-next{right:12px;top:calc(50% - 22px)}

@media (max-width:1180px){#drawer{position:absolute;inset:0 0 0 auto;z-index:10;box-shadow:-16px 0 40px #0007}}

@media (max-width:767px){
  body{height:auto;min-height:100dvh;overflow:visible;display:block}
  body.locked{overflow:hidden}
  .top{padding:12px 16px 8px;border:0;flex-wrap:wrap}
  h1{white-space:normal;font-size:18px;flex:1}
  .tabs,.sides{display:none}
  .zoom{position:fixed;bottom:calc(16px + env(safe-area-inset-bottom))}
  .find{display:none;width:100%;margin:0}
  body[data-view=search] .find{display:flex}
  .find input{flex:1;width:auto;min-height:44px;font-size:16px}
  #hits{display:none}
  .segments{position:sticky;top:0;z-index:8;display:flex;background:var(--panel);border-bottom:1px solid var(--line);padding:0 8px}
  .segments button{flex:1 1 auto;min-height:46px;padding:0 4px;text-align:center;font-size:14px;color:var(--soft);border-bottom:2px solid transparent}
  .segments button[aria-current=page]{color:var(--text);border-bottom-color:var(--text)}
  .bar{gap:8px;padding:10px 0 10px 16px;flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none}
  .bar::-webkit-scrollbar,.facts{display:none}
  .switch{display:flex}
  .pill{min-height:36px;padding:0 12px}
  .bar .group:last-child{padding-right:16px}
  body[data-view=search] .bar{display:none}
  main{display:block}
  main>section{overflow:visible}
  #view-tree{height:calc(100dvh - 116px);overflow:auto;touch-action:pan-x pan-y}
  .fold{width:30px;height:30px;right:-15px;margin-top:-15px;line-height:26px}
  #view-outline,#view-associates{padding:0 16px 40px}
  .jump{position:static}
  .jump input,.jump select{font-size:16px;min-height:44px}
  #outline ul ul{margin-left:4px;padding-left:4px}
  .row .twist{height:44px}
  .row .entry{min-height:44px;align-items:center;align-content:center;gap:0 8px}
  .row .status{margin-left:0}
  #view-profiles{display:block}
  #profile-list{width:auto;border:0;padding:12px 8px}
  #profile-list>button{min-height:56px}
  #profile-list ol{display:none}
  body.reading #profile-list{display:none}
  body:not(.reading) #reader{display:none}
  #reader{overflow:visible;padding:16px 16px 60px}
  .prose h2{font-size:25px}
  .prose tbody th{white-space:normal}
  #fan{min-width:0}
  #fan thead{display:none}
  #fan tr{display:block;padding:12px 0;border-bottom:1px solid var(--line)}
  #fan td{display:block;padding:2px 0;border:0}
  #fan td:empty{display:none}
  .chip{min-height:40px;align-items:center}
  #scrim:not([hidden]){display:block}
  #drawer{position:fixed;inset:auto 0 0 0;z-index:30;width:100%;height:90dvh;border:0;border-radius:14px 14px 0 0;padding:0 16px calc(32px + env(safe-area-inset-bottom));animation:rise .22s cubic-bezier(.2,.8,.3,1)}
  .head{padding-top:16px}
  .close{width:44px;height:44px;margin:-10px -10px 0 0;line-height:40px;font-size:26px}
  .moves button{min-height:54px}
  .read{min-height:46px}
  #lightbox .stage{padding:60px 8px 8px}
  #lightbox p{padding:8px 64px 24px}
  #lightbox-prev,#lightbox-next{top:auto;bottom:16px}
}
@media (min-width:768px){#scrim,[data-profiles],body[data-view=associates] .bar{display:none!important}}
@keyframes rise{from{transform:translateY(40%)}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important;scroll-behavior:auto!important}}
"""

_JS = r"""
(() => {
'use strict';
const D = JSON.parse(document.getElementById('data').textContent);
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const index = (rows, key) => new Map(rows.map(r => [r[key], r]));
const people = index(D.people, 'id'), sources = index(D.sources, 'id'), media = index(D.media, 'id');
const slots = index(D.slots, 'n'), profiles = index(D.profiles, 'slug');
const phone = matchMedia('(max-width:767px)');
const calm = matchMedia('(prefers-reduced-motion:reduce)');
const body = document.body, tree = $('#view-tree'), root = $('.root'), drawer = $('#drawer'), box = $('#lightbox');
const state = {view: 'tree', side: 'all', q: '', status: new Set(), link: new Set(), at: -1, matches: [], person: null, shut: new Set()};

const plural = (n, one, many) => n + ' ' + (n === 1 ? one : many || one + 's');
const words = s => String(s || '').replace(/_/g, ' ');
const cap = s => { s = words(s); return s.charAt(0).toUpperCase() + s.slice(1); };
const url = p => {  // a relative path, encoded by segment; anything shaped like a scheme gives nothing
  p = String(p ?? '');
  if (!p || /^\s*[a-zA-Z][a-zA-Z0-9+.-]*:/.test(p) || p.startsWith('/')) return '';
  const safe = p.split('/').map(encodeURIComponent).join('/');
  return /^\.\.?\//.test(safe) ? safe : './' + safe;
};
const gen = n => { let g = 0; while (n >= 1) { g++; n = Math.floor(n / 2); } return g; };
const sideOf = n => { while (n > 3) n = Math.floor(n / 2); return n === 2 ? 'paternal' : n === 3 ? 'maternal' : ''; };
const date = s => String(s || '').replace(/\b[A-Z]{3,}\b/g, w =>
  ({ABT: 'about', EST: 'est.', CAL: 'calc.', BEF: 'before', AFT: 'after', BET: 'between', AND: 'and', FROM: 'from'})[w] || w[0] + w.slice(1).toLowerCase());
const tone = (p, slot) => p.status === 'living' ? 'living'
  : (slot ? slot.via_tentative_link : p.via_tentative_link) || p.status === 'low_confidence' ? 'tentative'
  : ['complete', 'partial', 'cold'].includes(p.status) ? p.status : 'partial';
const tag = slot => slot && slot.link && slot.link !== 'confirmed' ? 'tentative link' : slot && slot.via_tentative_link ? 'via tentative link' : '';
const tagHTML = t => t ? '<span class="tag">' + t + '</span>' : '';
const pictures = p => (p.media || []).map(m => ({...media.get(m.id), candidate: m.candidate})).filter(m => m.image);
const GENERATIONS = D.stats.coverage;

for (const p of D.people) {
  p.haystack = [p.id, p.name, p.surname, p.maiden, ...(p.nicknames || []), ...(p.variants || []), ...(p.legacy_ids || []), p.relation,
    p.lifespan, ...p.ahnentafels.map(n => '#' + n), ...(p.events || []).flatMap(e => [e.place, e.year])].join(' ').toLowerCase();
}
const SEARCH = D.people.filter(p => p.direct || !D.clean || !p.living);

/* matching */
const filtering = () => state.q || state.status.size || state.link.size;
function passes(p, slot) {
  const link = slot ? slot.effective_confidence : p.effective_confidence;
  return (!state.status.size || state.status.has(p.status)) && (!state.link.size || state.link.has(link))
    && state.q.toLowerCase().split(/\s+/).every(w => p.haystack.includes(w));
}
const inSide = n => state.side === 'all' || n === 1 || sideOf(n) === state.side;

/* views */
function setView(view, keep) {
  if (view === 'tree' && !keep && phone.matches && state.view !== 'cards') view = 'cards';
  if (view === 'cards' && !phone.matches) view = 'tree';
  if (view === 'profiles' && !D.profiles.length) view = phone.matches ? 'cards' : 'tree';
  state.view = body.dataset.view = view;
  for (const s of $$('main > section')) s.hidden = s.id !== 'view-' + view;
  for (const b of $$('.tabs [data-view]')) b.toggleAttribute('aria-current', false), b.dataset.view === view && b.setAttribute('aria-current', 'page');
  for (const b of $$('.switch [data-view]')) b.setAttribute('aria-pressed', b.dataset.view === view);
  marks();
  if (view !== 'profiles') body.classList.remove('reading');
  if (view === 'cards') renderCards();
  if (view === 'outline') renderOutline();
  if (view === 'associates') renderAssociates();
  if (view === 'search') { renderSearch(); $('#q').focus(); }
  if (view === 'tree' && !state.placed) { state.placed = true; fit(); }
}
function marks() {
  const on = state.view === 'profiles' || state.view === 'search' ? state.view : state.view === 'associates' ? '' : state.side;
  for (const b of $$('.segments button')) b.dataset.segment === on ? b.setAttribute('aria-current', 'page') : b.removeAttribute('aria-current');
  for (const b of $$('.sides button')) b.setAttribute('aria-pressed', b.dataset.side === state.side);
}
function setSide(side) {
  state.side = body.dataset.side = side;
  for (const li of $$('.root > .node > .up > .node')) li.hidden = side !== 'all' && li.dataset.side !== side;
  marks();
  if (state.view === 'cards') renderCards();
  if (state.view === 'outline') renderOutline();
  applySearch(false);
  if (state.view === 'tree') fit(); else state.placed = false;
}

/* pedigree */
let scale = 1;
function setScale(v) { scale = Math.min(1.8, Math.max(.2, v)); if (root) root.style.zoom = scale; }
function zoomAt(factor, x, y) {
  const r = tree.getBoundingClientRect(), old = scale;
  const px = (x ?? r.left + r.width / 2) - r.left, py = (y ?? r.top + r.height / 2) - r.top;
  const cx = tree.scrollLeft + px, cy = tree.scrollTop + py;
  setScale(scale * factor);
  tree.scrollTo({left: cx * scale / old - px, top: cy * scale / old - py, behavior: 'instant'});
}
function fit() {
  if (!root) return;
  setScale(1);
  const r = root.getBoundingClientRect();
  setScale(Math.min(1, Math.max(phone.matches ? .5 : .4, Math.min(tree.clientWidth / r.width, tree.clientHeight / r.height))));
  center($('.root > .node > .hold .card'), 'start', 'instant');
}
function center(card, inline = 'center', behavior) {
  if (!card) return;
  const c = card.getBoundingClientRect(), t = tree.getBoundingClientRect();
  tree.scrollTo({
    left: tree.scrollLeft + c.left - t.left - (inline === 'center' ? (t.width - c.width) / 2 : 20),
    top: tree.scrollTop + c.top - t.top - (t.height - c.height) / 2,
    behavior: behavior || (calm.matches ? 'instant' : 'smooth')});
}
function fold(li, open) {
  const up = li.querySelector(':scope > .up'), b = li.querySelector(':scope > .hold .fold');
  if (!up) return;
  up.hidden = !open;
  b.textContent = open ? '▾' : '▸';
  b.setAttribute('aria-expanded', open);
  const n = $$('.fold[aria-expanded=false]', root).length;
  $('#unfold').textContent = n ? 'Expand all' : 'Collapse';
}
function openTo(li) {
  for (let p = li.parentElement.closest('.node'); p; p = p.parentElement.closest('.node')) fold(p, true);
}
function nodeOf(id) { return $$('.node', root || tree).find(li => li.dataset.id === id && !li.closest('.node[hidden]')) || $$('.node', root || tree).find(li => li.dataset.id === id); }
function reveal(id) {
  const li = nodeOf(id);
  if (!li) return;
  if (state.side !== 'all' && li.dataset.side && li.dataset.side !== state.side) setSide('all');
  openTo(li);
  center(li.querySelector('.card'));
}

/* search and filters */
function applySearch(scroll = true) {
  const on = filtering();
  state.matches = on ? SEARCH.filter(p => p.direct ? p.ahnentafels.some(n => inSide(n) && passes(p, slots.get(n))) : !state.link.size && passes(p)) : [];
  state.at = -1;
  for (const li of $$('.node', tree)) {
    li.querySelector('.card').classList.toggle('dim', !!on && !passes(people.get(li.dataset.id), slots.get(+li.dataset.n)));
  }
  $('#tally').textContent = on ? plural(state.matches.length, 'match', 'matches') : '';
  const hits = $('#hits');
  hits.hidden = !state.q || document.activeElement !== $('#q');
  hits.innerHTML = hitList(state.matches, 12);
  if (state.view === 'cards') renderCards();
  if (state.view === 'outline') renderOutline();
  if (state.view === 'search') renderSearch();
  const first = state.matches.find(p => p.direct);
  if (scroll && on && first && state.view === 'tree') reveal(first.id);
}
function hitList(rows, limit) {
  if (!rows.length) return '<p class="empty">No one matches. Try a surname, a county or an ID.</p>';
  return rows.slice(0, limit).map(p => '<button type="button" class="hit" data-person="' + esc(p.id) + '"><span>' + esc(p.name) +
    '</span><span class="years">' + esc(p.lifespan || p.id) + '</span><small>' + esc(cap(p.relation)) + '</small></button>').join('') +
    (rows.length > limit ? '<p class="empty">' + (rows.length - limit) + ' more. Add a word to narrow it down.</p>' : '');
}
function step(back) {
  const rows = state.matches;
  if (!rows.length) return;
  state.at = (state.at + (back ? -1 : 1) + rows.length) % rows.length;
  $('#tally').textContent = (state.at + 1) + ' of ' + rows.length;
  go(rows[state.at].id);
}
function renderSearch() {
  const q = state.q;
  const fans = q ? D.associates.filter(a => fanText(a).includes(q.toLowerCase())) : [];
  $('#view-search').innerHTML = !q ? '<p class="empty">Search by name, place, surname or ID.</p>'
    : state.matches.slice(0, 60).map(p => personCard(p, slots.get(p.ahnentafel))).join('') +
      (state.matches.length > 60 ? '<p class="empty">' + (state.matches.length - 60) + ' more. Add a word to narrow it down.</p>' : '') +
      (fans.length ? '<h2>Associates</h2>' + fans.map(fanCard).join('') : '') +
      (!state.matches.length && !fans.length ? '<p class="empty">No one matches. Try a surname, a county or an ID.</p>' : '');
}

/* cards by generation */
function personCard(p, slot) {
  const n = pictures(p).length;
  return '<button type="button" class="person" data-person="' + esc(p.id) + '" data-tone="' + tone(p, slot) + '"><span class="name">' + esc(p.name) +
    '</span><span class="line">' + (p.lifespan ? '<span class="years">' + esc(p.lifespan) + '</span>' : '') + '<span>' + esc(cap(p.relation)) + '</span></span>' +
    '<span class="line"><span class="status">' + esc(cap(p.status)) + '</span>' + (n ? '<span>' + plural(n, 'image') + '</span>' : '') + tagHTML(tag(slot)) + '</span></button>';
}
function renderCards() {
  const view = $('#view-cards'), on = filtering(), rows = new Map();
  const kept = new Set($$('details[open]', view).map(d => d.dataset.generation)), first = !view.childElementCount;
  for (const s of D.slots) {
    if (!inSide(s.n) || (on && !passes(people.get(s.person_id), s))) continue;
    const g = gen(s.n), child = Math.floor(s.n / 2);
    if (!rows.has(g)) rows.set(g, new Map());
    if (!rows.get(g).has(child)) rows.get(g).set(child, []);
    rows.get(g).get(child).push(s);
  }
  view.innerHTML = [...rows].map(([g, couples]) => {
    const total = [...couples.values()].flat().length;
    const open = on || (first ? g <= 4 : kept.has(String(g)));
    return '<details class="gen" data-generation="' + g + '"' + (open ? ' open' : '') + '><summary>' + esc(GENERATIONS[g - 1].label) +
      (g > 1 ? ' <small>' + total + ' found</small>' : '') + '</summary>' + [...couples].map(([child, pair]) => '<div class="couple">' +
      (g > 2 ? '<p>Parents of ' + esc(people.get(slots.get(child).person_id).name) + '</p>' : '') +
      pair.map(s => personCard(people.get(s.person_id), s)).join('') + '</div>').join('') + '</details>';
  }).join('') || '<p class="empty">No one in this branch matches these filters.</p>';
}

/* outline */
function renderOutline() {
  const on = filtering();
  const branch = n => {
    const s = slots.get(n);
    if (!s || !inSide(n)) return '';
    const p = people.get(s.person_id), up = branch(2 * n) + branch(2 * n + 1);
    if (on && !up && !passes(p, s)) return '';
    const shut = !on && state.shut.has(n);
    return '<li data-n="' + n + '" data-link="' + (s.link || '') + '"' + (s.via_tentative_link ? ' class="loose"' : '') + '><div class="row' + (state.person === p.id ? ' active' : '') + '" data-tone="' + tone(p, s) + '">' +
      (up ? '<button type="button" class="twist" data-twist="' + n + '" aria-expanded="' + !shut + '" aria-label="Parents of ' + esc(p.name) + '">' + (shut ? '▸' : '▾') + '</button>' : '<span class="twist"></span>') +
      '<button type="button" class="entry" data-person="' + esc(p.id) + '"><span class="id">' + n + '</span><span class="name">' + esc(p.name) + '</span><span class="years">' + esc(p.lifespan || '') +
      '</span>' + tagHTML(tag(s)) + '<span class="status">' + esc(cap(p.status)) + '</span></button></div>' + (up && !shut ? '<ul>' + up + '</ul>' : '') + '</li>';
  };
  $('#outline').innerHTML = slots.size ? '<ul>' + branch(1) + '</ul>' : '<p class="empty">No proband is set yet.</p>';
  $('#levels').innerHTML = 'Generation ' + GENERATIONS.map(g => '<button type="button" class="pill" data-level="' + g.generation + '" title="' + esc(g.label) + '">' + g.generation + '</button>').join('');
}
function jumpOutline(n) {
  for (let m = Math.floor(n / 2); m >= 1; m = Math.floor(m / 2)) state.shut.delete(m);
  renderOutline();
  const li = $('#outline li[data-n="' + n + '"]');
  if (li) { li.scrollIntoView({block: 'center'}); li.querySelector('.entry').focus({preventScroll: true}); }
}

/* associates */
const KINDS = {neighbor: 'Neighbor', witness: 'Witness', informant: 'Informant', burial_lot: 'Shared burial lot', military: 'Military comrade', community: 'Community', other: 'Other'};
const fanText = a => [a.id, a.name, KINDS[a.category], a.event_context, a.location, a.branch, a.relationship_status, ...a.person_ids.map(p => people.get(p)?.name)].join(' ').toLowerCase();
const chip = (id, note, doubt) => { const p = people.get(id); return p ? '<button type="button" class="chip' + (doubt ? ' doubt' : '') + '" data-person="' + esc(id) + '">' + esc(p.name) + (note ? ' <small>' + esc(note) + '</small>' : '') + '</button>' : ''; };
const chips = html => '<div class="chips">' + html + '</div>';
function sourceLink(id) {
  const s = sources.get(id); if (!s) return '';
  const f = D.media.find(m => m.source_id === id), href = f ? url(f.path) : s.url;
  if (!href) return '<span>' + esc(s.title) + '</span>';
  const hint = '" title="' + esc(s.title);
  return f && f.image ? '<a href="' + esc(href) + '" data-src="' + esc(href) + '" data-caption="' + esc(f.caption) + hint + '">' + esc(s.title) + '</a>'
    : '<a href="' + esc(href) + hint + '" target="_blank" rel="noopener">' + esc(s.title) + '</a>';
}
const fanCard = a => '<div class="couple"><div><b>' + esc(a.name) + '</b><p class="sub">' + esc([KINDS[a.category], a.event_context, a.location].filter(Boolean).join('. ')) + '</p></div>' + chips(a.person_ids.map(p => chip(p)).join('')) + '</div>';
function renderAssociates() {
  const q = $('#fan-q').value.trim().toLowerCase(), kind = $('#fan-kind').value;
  const rows = D.associates.filter(a => (!kind || a.category === kind) && q.split(/\s+/).every(w => fanText(a).includes(w)));
  $('#fan-tally').textContent = rows.length + ' of ' + D.associates.length;
  $('#fan tbody').innerHTML = rows.map(a => '<tr><td>' + esc(a.name) + (a.private ? ' <small>private</small>' : '') + '</td><td>' + KINDS[a.category] + '</td><td>' + esc(a.event_context) +
    (a.location ? '<small>' + esc(a.location) + '</small>' : '') + '</td><td>' + (a.person_ids.length ? chips(a.person_ids.map(p => chip(p)).join('')) : '') + '</td><td>' + esc(a.relationship_status) +
    '</td><td>' + a.source_ids.map(sourceLink).join('') + '</td></tr>').join('') || '<tr><td colspan="6">No associate matches.</td></tr>';
}

/* drawer */
const methodHTML = ms => ms.map(m => '<span class="method" data-method="' + esc(m) + '" title="How the source was read">' + esc(m) + '</span>').join('');
function eventHTML(e) {
  const where = [e.place, e.description].filter(Boolean);
  return '<li><time>' + esc(date(e.date) || 'No date') + '</time><div><p>' + esc(e.label) + methodHTML(e.read_methods) + '</p>' + where.map(w => '<p>' + esc(w) + '</p>').join('') +
    (e.notes ? '<p>' + esc(e.notes) + '</p>' : '') + (e.conflicts.length ? '<p class="conflict">Conflicts with ' + e.conflicts.map(esc).join('; ') + '</p>' : '') +
    (e.sources_withheld ? '<p>' + plural(e.sources_withheld, 'source') + ' withheld for privacy</p>' : '') + '</div></li>';
}
const linkNote = l => [l.note || l.pedigree, l.confidence].filter(Boolean).join(', ');
const doubtful = l => l.confidence && l.confidence !== 'confirmed';
function personHTML(p) {
  const slot = p.ahnentafel ? D.slots.filter(s => s.person_id === p.id).sort((a, b) => a.via_tentative_link - b.via_tentative_link)[0] : null;
  const find = s => p.parents.find(l => l.slot === s)?.person_id;
  const spouses = p.marriages.flatMap(m => m.partner_ids), kids = p.marriages.flatMap(m => m.children.map(c => c.person_id));
  const move = (label, id, none) => '<button type="button"' + (id ? ' data-person="' + esc(id) + '"' : ' disabled') + '><small>' + label + '</small><span>' + esc(id ? people.get(id).name : none) + '</span></button>';
  const list = p.direct ? p.ahnentafels.join(', ') : '';
  const out = ['<div class="head"><h2 id="drawer-name" tabindex="-1">' + esc(p.name) + '</h2><button type="button" class="close" aria-label="Close details">×</button></div>'];
  const aka = [...(p.nicknames || []).map(n => '“' + n + '”'), ...(p.maiden && p.maiden !== p.surname ? ['born ' + p.maiden] : []), ...(p.variants || [])];
  if (p.lifespan) out.push('<p class="sub years">' + esc(p.lifespan) + '</p>');
  if (aka.length) out.push('<p class="sub">Also ' + esc(aka.join(', ')) + '</p>');
  out.push('<p class="sub">' + esc(cap(p.relation)) + (p.direct ? ', generation ' + p.generation + ', number ' + list : '') + '. <span class="id">' + esc(p.id) + '</span></p>');
  out.push('<div class="badges" data-tone="' + tone(p, slot) + '"><span class="badge status">' + esc(cap(p.status)) + '</span>' + (p.confidence ? '<span class="badge">Record confidence: ' + esc(p.confidence) + '</span>' : '') +
    (p.effective_confidence ? '<span class="badge">Line: ' + esc(p.effective_confidence) + '</span>' : '') + '</div>');
  if (p.via_tentative_link) out.push('<div class="warning"><b>' + cap(tag(slot) || 'via tentative link') + '.</b> ' + esc(p.weakest_link_reason) + '.</div>');
  out.push('<div class="moves">' + move('Father', find('father'), 'Not known') + move('Mother', find('mother'), 'Not known') +
    move(spouses.length > 1 ? 'Spouse, first of ' + spouses.length : 'Spouse', spouses[0], 'None recorded') + move(p.child_id ? 'Child in this line' : 'Child', p.child_id || kids[0], 'None recorded') + '</div>');
  if (p.profile) out.push('<button type="button" class="read" data-profile="' + esc(p.profile) + '">Read full profile →</button>');
  if (D.clean && p.living) out.push('<p class="next">Details of living people are left out of this copy.</p>');
  if (p.warm_with && ['partial', 'low_confidence', 'cold'].includes(p.status)) out.push('<div class="next"><h3>What settles the next step</h3><p>' + esc(p.warm_with) + '</p></div>');
  if (p.events && p.events.length) out.push('<h3>Events</h3><ol class="events">' + p.events.map(e => eventHTML(e)).join('') + '</ol>');

  const kin = [];
  if (p.parents.length) kin.push('<div class="kin"><p>Parents</p>' + chips(p.parents.map(l => chip(l.person_id, linkNote(l), doubtful(l))).join('')) + '</div>');
  p.marriages.forEach((m, i) => {
    const label = p.marriages.length > 1 ? 'Marriage or partnership ' + (i + 1) : 'Marriage or partnership';
    kin.push('<div class="kin"><p>' + label + (m.ended ? ', ' + m.ended.toLowerCase() : '') + '</p>' + (m.partner_ids.length ? chips(m.partner_ids.map(x => chip(x)).join('')) : '<p>Partner not recorded</p>') +
      (m.events.length ? '<ol class="events">' + m.events.map(e => eventHTML(e)).join('') + '</ol>' : '') +
      (m.children.length ? '<p>Children listed</p>' + chips(m.children.map(c => chip(c.person_id, c.pedigree === 'birth' ? (doubtful(c) ? c.confidence : '') : linkNote(c), doubtful(c))).join('')) : '') + '</div>');
  });
  if (p.siblings.length) kin.push('<div class="kin"><p>Siblings</p>' + chips(p.siblings.map(s => chip(s.person_id, s.kind === 'full' ? '' : s.kind)).join('')) + '</div>');
  if (kin.length) out.push('<h3>Family</h3>' + kin.join(''));

  const own = (p.media || []).map(m => ({...media.get(m.id), candidate: m.candidate})), pics = own.filter(m => m.image), docs = own.filter(m => !m.image);
  const flags = m => (m.private ? '<em>private</em>' : '') + (m.candidate ? '<em>candidate</em>' : '');
  if (pics.length) out.push('<h3>Records</h3><div class="thumbs">' + pics.map(m => '<button type="button" class="thumb" data-src="' + esc(url(m.path)) + '" data-caption="' + esc(m.caption) + '"><img src="' + esc(url(m.path)) +
    '" alt="" loading="lazy"><span>' + flags(m) + esc(m.caption) + '</span></button>').join('') + '</div>');
  if (docs.length) out.push('<h3>Documents</h3><ul class="sources">' + docs.map(m => '<li>' + flags(m) + '<a href="' + esc(url(m.path)) + '" target="_blank" rel="noopener">' + esc(m.caption) + '</a></li>').join('') + '</ul>');
  if (p.legacy_summary) out.push('<h3>Earlier summary</h3><p class="plain">' + esc(p.legacy_summary) + '</p>');
  const fans = D.associates.filter(a => a.person_ids.includes(p.id));
  if (fans.length) out.push('<h3>Associates</h3><ul class="sources">' + fans.map(a => '<li>' + esc(a.name) + '<small>' + esc([KINDS[a.category], a.event_context].filter(Boolean).join('. ')) + '</small></li>').join('') + '</ul>');
  if (p.source_ids && p.source_ids.length) out.push('<h3>Sources</h3><ul class="sources">' + p.source_ids.map(id => { const s = sources.get(id);
    return '<li>' + sourceLink(id) + methodHTML(s.read_method ? [s.read_method] : []) + (s.citation && s.citation !== s.title ? '<small>' + esc(s.citation) + '</small>' : '') + '<small>' + esc([id, s.repository].filter(Boolean).join(', ')) +
      (s.url && D.media.some(m => m.source_id === id) ? ' <a href="' + esc(s.url) + '" target="_blank" rel="noopener">Online copy</a>' : '') + '</small></li>'; }).join('') + '</ul>');
  if (p.notes && p.notes.length) out.push('<h3>Notes</h3>' + p.notes.map(n => '<p class="plain">' + esc(n) + '</p>').join(''));
  return out.join('');
}
let opener = null;
function showPerson(id) {
  const p = people.get(id);
  if (!p) return hidePerson();
  if (drawer.hidden) opener = document.activeElement;
  state.person = id;
  drawer.innerHTML = personHTML(p);
  drawer.hidden = $('#scrim').hidden = false;
  drawer.setAttribute('aria-modal', phone.matches);
  drawer.scrollTop = 0;
  body.classList.toggle('locked', phone.matches);
  for (const c of $$('.card.active, .row.active')) c.classList.remove('active');
  for (const li of $$('.node', tree)) if (li.dataset.id === id) li.querySelector('.card').classList.add('active');
  for (const r of $$('#outline .entry')) if (r.dataset.person === id) r.parentElement.classList.add('active');
  $('#drawer-name').focus({preventScroll: true});
  if (state.view === 'tree') {
    const li = nodeOf(id);
    if (li) {
      const c = li.querySelector('.card').getBoundingClientRect(), t = tree.getBoundingClientRect(), edge = drawer.getBoundingClientRect().left;
      if (!c.width || c.left < t.left || c.right > Math.min(t.right, phone.matches ? t.right : edge) || c.top < t.top || c.bottom > t.bottom) reveal(id);
    }
  }
}
function hidePerson() {
  if (drawer.hidden) return;
  drawer.hidden = $('#scrim').hidden = true;
  state.person = null;
  body.classList.remove('locked');
  for (const c of $$('.card.active, .row.active')) c.classList.remove('active');
  if (opener && opener.isConnected) opener.focus({preventScroll: true});
}

/* profiles */
function showProfile(slug, anchor) {
  if (!profiles.has(slug)) slug = D.profiles[0]?.slug;
  if (!slug) return;
  hidePerson();
  if (state.view !== 'profiles') setView('profiles');
  body.classList.add('reading');
  for (const a of $$('#reader article')) a.hidden = a.dataset.slug !== slug;
  listProfiles(slug);
  const target = anchor && document.getElementById(anchor);
  if (target) {
    for (const x of $$('.found')) x.classList.remove('found');
    if (target.tagName === 'LI') target.classList.add('found');
    target.scrollIntoView({block: 'start'});
  } else { $('#reader').scrollTop = 0; if (phone.matches) scrollTo(0, 0); }
}
function listProfiles(slug) {
  $('#profile-list').innerHTML = D.profiles.map(p => '<button type="button" data-profile="' + esc(p.slug) + '" aria-current="' + (p.slug === slug) + '">' + esc(p.title) + '<small>' + esc(cap(people.get(p.person_id).relation)) + '</small></button>' +
    (p.slug === slug ? '<ol>' + $$('#profile-' + CSS.escape(slug) + ' h3').map(h => '<li><a href="#' + esc(h.id) + '">' + esc(h.textContent) + '</a></li>').join('') + '</ol>' : '')).join('');
}
for (const a of $$('#reader article')) {
  const bar = document.createElement('div');
  bar.className = 'back';
  bar.innerHTML = (D.profiles.length > 1 ? '<button type="button" class="pill" data-profiles>All profiles</button>' : '') + '<button type="button" class="pill" data-person="' + esc(a.dataset.owner) + '">Open their record</button>';
  a.prepend(bar);
}

/* lightbox */
let gallery = [], shown = 0, before = null;
function openBox(items, i) {
  if (!items.length) return;
  gallery = items; before = document.activeElement;
  box.hidden = false;
  paint(i);
  $('#lightbox-close').focus();
}
function paint(i) {
  shown = (i + gallery.length) % gallery.length;
  const g = gallery[shown], many = gallery.length > 1;
  box.classList.remove('actual');
  $('#lightbox-image').src = g.src;
  $('#lightbox-image').alt = g.caption;
  $('#lightbox-caption').textContent = g.caption;
  $('#lightbox-count').textContent = many ? (shown + 1) + ' of ' + gallery.length : '';
  $('#lightbox-prev').hidden = $('#lightbox-next').hidden = !many;
}
function closeBox() {
  box.hidden = true;
  $('#lightbox-image').removeAttribute('src');
  if (before && before.isConnected) before.focus({preventScroll: true});
}

/* addresses: #P-0001 opens a person, #profile/slug a profile, #slug-heading a place in one */
function go(id) { if (location.hash === '#' + id) showPerson(id); else location.hash = id; }
function route() {
  const h = decodeURIComponent(location.hash.slice(1));
  if (people.has(h)) return showPerson(h);
  hidePerson();
  if (h.startsWith('profile/')) return showProfile(h.slice(8));
  const place = h && document.getElementById(h)?.closest('#reader article');
  if (place) showProfile(place.dataset.slug, h);
}
function clearHash() { try { history.replaceState(null, '', location.pathname + location.search); } catch { location.hash = ''; } }
function closeDrawer() { hidePerson(); if (location.hash) clearHash(); }

document.addEventListener('click', e => {
  // An image inside a [data-src] button stands for the button, so look for that first.
  const t = e.target.closest('[data-src]') || e.target.closest('button, a, img, #scrim, .stage');
  if (!e.target.closest('.find')) $('#hits').hidden = true;
  if (!t) return;
  const d = t.dataset;
  if (t.id === 'scrim' || t.classList.contains('close')) return closeDrawer();
  if (t.id === 'lightbox-close' || t.classList.contains('stage')) return closeBox();
  if (t.id === 'lightbox-prev') return paint(shown - 1);
  if (t.id === 'lightbox-next') return paint(shown + 1);
  if (t.id === 'lightbox-image') return box.classList.toggle('actual');
  if (d.src) {
    if (e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    if (t.classList.contains('gone')) return;
    const same = t.classList.contains('photo') ? $$('.photo', t.closest('article')) : t.classList.contains('thumb') ? $$('.thumb:not(.gone)', drawer) : [t];
    return openBox(same.map(x => ({src: x.dataset.src, caption: x.dataset.caption})), same.indexOf(t));
  }
  if (d.person) { $('#hits').hidden = true; return go(d.person); }
  if (d.profile) return location.hash === '#profile/' + d.profile ? showProfile(d.profile) : void (location.hash = 'profile/' + d.profile);
  if ('profiles' in d) { clearHash(); body.classList.remove('reading'); listProfiles(null); if (!phone.matches) showProfile(D.profiles[0].slug); return; }
  if (d.segment) {
    if (d.segment === 'profiles') { clearHash(); hidePerson(); setView('profiles'); body.classList.remove('reading'); return listProfiles(null); }
    if (d.segment === 'search') return setView('search');
    if (!['cards', 'tree', 'outline'].includes(state.view)) setView('cards');
    return setSide(d.segment);
  }
  if (d.view) {
    if (d.view === 'profiles') { if (state.view !== 'profiles') showProfile($('#reader article:not([hidden])')?.dataset.slug); return; }
    return setView(d.view, true);
  }
  if (d.side) return setSide(d.side);
  if (d.filter) {
    const set = state[d.filter];
    set.has(d.value) ? set.delete(d.value) : set.add(d.value);
    t.setAttribute('aria-pressed', set.has(d.value));
    return applySearch();
  }
  if (t.classList.contains('fold')) {
    const li = t.closest('.node'), top = t.getBoundingClientRect();
    fold(li, t.getAttribute('aria-expanded') === 'false');
    const now = t.getBoundingClientRect();
    return tree.scrollBy({left: now.left - top.left, top: now.top - top.top, behavior: 'instant'});
  }
  if (d.twist) { const n = +d.twist; state.shut.has(n) ? state.shut.delete(n) : state.shut.add(n); renderOutline(); return $('[data-twist="' + n + '"]')?.focus(); }
  if (d.level) {
    const g = +d.level;
    for (const s of D.slots) gen(s.n) < g ? state.shut.delete(s.n) : state.shut.add(s.n);
    const first = D.slots.find(s => gen(s.n) === g && inSide(s.n));
    return first && jumpOutline(first.n);
  }
  if (t.id === 'zoom-in') return zoomAt(1.25);
  if (t.id === 'zoom-out') return zoomAt(.8);
  if (t.id === 'zoom-fit') return fit();
  if (t.id === 'unfold') {
    const open = t.textContent === 'Expand all';
    for (const li of $$('.node', root)) fold(li, open || +li.dataset.generation < OPEN_GENERATIONS);
    return fit();
  }
});
document.addEventListener('error', e => { const b = e.target.closest?.('.thumb'); if (b) b.classList.add('gone'); }, true);
document.addEventListener('keydown', e => {
  if (!box.hidden) {
    if (e.key === 'Escape') closeBox();
    else if (e.key === 'ArrowLeft' && gallery.length > 1) paint(shown - 1);
    else if (e.key === 'ArrowRight' && gallery.length > 1) paint(shown + 1);
    else if (e.key === 'Tab') {
      const stops = $$('button:not([hidden])', box), at = stops.indexOf(document.activeElement);
      stops[(at + (e.shiftKey ? -1 : 1) + stops.length) % stops.length].focus();
    } else return;
    return e.preventDefault();
  }
  if (e.key === 'Escape') { if (!$('#hits').hidden) $('#hits').hidden = true; else closeDrawer(); }
  if (e.key === 'Tab' && !drawer.hidden && phone.matches) {
    const stops = $$('button:not(:disabled), a[href]', drawer), last = stops[stops.length - 1];
    if (e.shiftKey ? !drawer.contains(document.activeElement) || document.activeElement === stops[0] : document.activeElement === last) { e.preventDefault(); (e.shiftKey ? last : stops[0]).focus(); }
  }
  if (e.key === '/' && !e.target.closest('input, select, textarea')) { e.preventDefault(); if (phone.matches) setView('search'); $('#q').focus(); }
});
let wait;
$('#q').addEventListener('input', e => { clearTimeout(wait); wait = setTimeout(() => { state.q = e.target.value.trim(); applySearch(); }, 120); });
$('#q').addEventListener('focus', () => { $('#hits').hidden = !state.q; });
$('#q').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); clearTimeout(wait); if (state.q !== e.target.value.trim()) { state.q = e.target.value.trim(); applySearch(false); } step(e.shiftKey); $('#hits').hidden = true; if (!phone.matches) e.target.focus(); } });
$('#fan-q').addEventListener('input', renderAssociates);
$('#fan-kind').addEventListener('change', renderAssociates);
$('#jump').addEventListener('submit', e => {
  e.preventDefault();
  const v = $('#jump-to').value.trim(), p = D.people.find(x => x.id.toLowerCase() === v.toLowerCase());
  const n = /^\d+$/.test(v) ? +v : p && p.ahnentafel;
  $('#jump-to').setCustomValidity(slots.has(n) ? '' : 'No one on the direct line has that number or ID.');
  if (!$('#jump-to').reportValidity()) return;
  if (!inSide(n)) setSide('all');
  jumpOutline(n);
});
$('#jump-to').addEventListener('input', e => e.target.setCustomValidity(''));

/* panning: drag with a mouse, scroll with a trackpad or finger; zoom with a mouse wheel or a pinch */
let drag = null;
tree.addEventListener('pointerdown', e => { if (e.pointerType === 'mouse' && e.button === 0 && !e.target.closest('.fold')) drag = {x: e.clientX, y: e.clientY, left: tree.scrollLeft, top: tree.scrollTop}; });
addEventListener('pointermove', e => {
  if (!drag) return;
  const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
  if (!drag.on) { if (Math.hypot(dx, dy) < 5) return; drag.on = true; tree.setPointerCapture(e.pointerId); tree.classList.add('dragging'); }
  tree.scrollTo({left: drag.left - dx, top: drag.top - dy, behavior: 'instant'});
});
for (const type of ['pointerup', 'pointercancel', 'blur']) addEventListener(type, () => { drag = null; tree.classList.remove('dragging'); });
tree.addEventListener('wheel', e => {
  const wheel = e.deltaMode !== 0 || (!e.deltaX && Math.abs(e.wheelDeltaY || 0) >= 120 && e.wheelDeltaY % 120 === 0);
  if (!(e.ctrlKey || e.metaKey || (wheel && !e.shiftKey))) return;
  e.preventDefault();
  zoomAt(wheel ? (e.deltaY < 0 ? 1.15 : 1 / 1.15) : Math.exp(Math.max(-.3, Math.min(.3, -e.deltaY * .01))), e.clientX, e.clientY);
}, {passive: false});
let pinch = null;
const spread = t => ({d: Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY), x: (t[0].clientX + t[1].clientX) / 2, y: (t[0].clientY + t[1].clientY) / 2});
tree.addEventListener('touchstart', e => { if (e.touches.length === 2) { pinch = spread(e.touches); e.preventDefault(); } }, {passive: false});
tree.addEventListener('touchmove', e => { if (pinch && e.touches.length === 2) { e.preventDefault(); const p = spread(e.touches); zoomAt(p.d / pinch.d, p.x, p.y); pinch = p; } }, {passive: false});
tree.addEventListener('touchend', () => { pinch = null; });

phone.addEventListener('change', () => {
  body.classList.toggle('locked', phone.matches && !drawer.hidden);
  if (phone.matches && state.view === 'tree') setView('cards');
  else if (!phone.matches && ['cards', 'search'].includes(state.view)) { state.placed = false; setView('tree', true); }
});
addEventListener('hashchange', route);
setView(phone.matches ? 'cards' : 'tree');
if (root) fold($('.root > .node'), true);
route();
})();
"""


# --------------------------------------------------------------------------- build


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def _publish_clean(outputs, media, privacy, out, root):
    """Stage the whole site next to ``out``, check what was staged, then move it into place.

    Everything the build owns is replaced: the generated files and the media folder. Other files
    in ``out`` are left alone. If a move fails, the ones already made are undone.
    """
    owned = out / MEDIA_COPY_DIR
    if owned.is_dir() and not owned.is_symlink() and any(owned.iterdir()) and not (owned / "manifest.json").is_file():
        raise BuildError(f"{owned} was not made by this script, so it is not replaced; move it or choose another folder")
    beside = out / "exports" if out == root else out.parent  # stay inside the project
    beside.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=beside))
    try:
        staged = work / "site"
        for name, content in outputs.items():
            _write(staged / name, content)
        media.stage(staged)
        privacy.verify_staged(staged, outputs, media.used)
        _swap(staged, work / "previous", out, [MEDIA_COPY_DIR, *outputs])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _swap(staged, previous, out, names):
    if not os.path.lexists(out):
        os.rename(staged, out)
        return
    moved = []
    try:
        for name in names:
            new, live, old = staged / name, out / name, previous / name
            live.parent.mkdir(parents=True, exist_ok=True)
            old.parent.mkdir(parents=True, exist_ok=True)
            if live.parent != out and not _inside(live.parent, out):
                raise BuildError(f"{live.parent} leads outside {out}")
            if os.path.lexists(live):
                os.replace(live, old)
                moved.append((old, live))
            if new.exists():
                os.replace(new, live)
                moved.append((live, new))
    except BaseException:
        for now, before in reversed(moved):
            os.replace(now, before)
        raise


def build_all(root, out_dir=None, clean=False, title=None):
    """Build every view of the project at ``root`` into ``out_dir``.

    The default is ``root`` itself, or ``<root>/exports/clean`` for a clean build. Returns a
    summary with the files written, statistics, warnings and any profiles that a clean build
    left out. Raises ``BuildError`` for unreadable data, and ``PrivacyError`` if a clean build
    would leak; in both cases nothing has been published.
    """
    store = Store(root)
    default = store.root / "exports" / "clean" if clean else store.root
    out = Path(os.path.realpath(out_dir if out_dir is not None else default))
    privacy = Privacy(store, bool(clean))
    graph = Graph(store, privacy.living if clean else None)
    media = Media(store, privacy, out)
    site = Site(store, graph, privacy, media, title)
    outputs = {
        "tree.html": render_html(site),
        "genealogy.md": render_genealogy(site),
        "associates.md": render_associates(site),
        "human-handoff.md": render_handoff(site),
        "exports/tree.json": json.dumps(site.payload(), indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        "exports/ancestors.csv": render_csv(site),
    }
    if clean:
        _publish_clean(outputs, media, privacy, out, store.root)
    else:
        for name, content in outputs.items():
            _write(out / name, content)
    return {
        "out": str(out), "clean": bool(clean), "files": sorted(outputs), "stats": site.stats(),
        "profiles_withheld": site.withheld_profiles, "warnings": list(store.warnings),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build tree.html, Markdown summaries and exports from data/.")
    parser.add_argument("--root", default=".", help="project directory that holds data/ (default: current directory)")
    parser.add_argument("--out", help="output directory (default: the project directory, or exports/clean inside it with --clean)")
    parser.add_argument("--clean", action="store_true", help="build a copy that is safe to share: no living people, no private media")
    parser.add_argument("--title", help="override the title in data/meta.json")
    args = parser.parse_args(argv)
    try:
        summary = build_all(args.root, args.out, args.clean, args.title)
    except BuildError as exc:
        print(f"build_site: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
