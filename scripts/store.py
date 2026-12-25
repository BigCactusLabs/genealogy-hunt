#!/usr/bin/env python3
"""Canonical JSON/JSONL genealogy store, atomic persistence, SQLite index, and DuckDB query runner.

Pure Python standard library only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import schema

GITIGNORE_ENTRIES = [".gen/", ".cache/", "exports/*.gdz", "exports/clean/", "node_modules/", ".DS_Store"]
DUCKDB_DEFAULT_BIN = Path("/opt/homebrew/bin/duckdb")

LEDGER_FILES = {
    "claims": "claims.jsonl",
    "decisions": "decisions.jsonl",
    "searches": "searches.jsonl",
    "associates": "associates.jsonl",
}

ID_PREFIX_NUM_RE = re.compile(r"^([A-Z]+)-(\d+)$")


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == content:
                return
        except OSError:
            pass
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(path, text)


def atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(rec, sort_keys=True, ensure_ascii=False) for rec in records]
    content = ("\n".join(lines) + "\n") if lines else ""
    atomic_write_text(path, content)


class GenealogyStore:
    """In-memory view over `<root>/data/` with canonical atomic saves and ID minting."""

    def __init__(self, root: Path | str, lenient: bool = False) -> None:
        self.root = Path(root).resolve()
        self.data_dir = self.root / "data"
        self.people_dir = self.data_dir / "people"
        self.families_dir = self.data_dir / "families"
        self.sources_dir = self.data_dir / "sources"

        self.meta: dict[str, Any] = {}
        self.people: dict[str, dict[str, Any]] = {}
        self.families: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, dict[str, Any]] = {}
        self.claims: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []
        self.associates: list[dict[str, Any]] = []
        self.load_errors: list[str] = []

        self._counters: dict[str, int] = {}
        self.load(lenient=lenient)

    def load(self, lenient: bool = False) -> None:
        self.load_errors = []
        self.meta = {}
        self.people = {}
        self.families = {}
        self.sources = {}
        self.claims = []
        self.decisions = []
        self.searches = []
        self.associates = []

        meta_path = self.data_dir / "meta.json"
        if meta_path.exists():
            try:
                parsed = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("meta.json root must be a JSON object")
                self.meta = parsed
            except Exception as exc:
                msg = f"Failed to parse {meta_path.relative_to(self.root)}: {exc}"
                if not lenient:
                    raise ValueError(msg) from exc
                self.load_errors.append(msg)
        else:
            msg = f"Missing {meta_path.relative_to(self.root)}"
            if not lenient:
                raise FileNotFoundError(msg)
            self.load_errors.append(msg)

        for label, directory, pattern, target in (
            ("person", self.people_dir, "P-*.json", self.people),
            ("family", self.families_dir, "F-*.json", self.families),
            ("source", self.sources_dir, "S-*.json", self.sources),
        ):
            if not directory.exists():
                continue
            seen_files: dict[str, str] = {}
            for path in sorted(directory.glob(pattern)):
                rel = str(path.relative_to(self.root))
                try:
                    obj = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(obj, dict):
                        raise ValueError(f"{label} record must be a JSON object")
                except Exception as exc:
                    msg = f"Failed to parse {rel}: {exc}"
                    if not lenient:
                        raise ValueError(msg) from exc
                    self.load_errors.append(msg)
                    continue

                rec_id = obj.get("id")
                if rec_id != path.stem:
                    msg = f"{label.capitalize()} filename/ID mismatch in {rel}: stem={path.stem!r}, id={rec_id!r}"
                    if not lenient:
                        raise ValueError(msg)
                    self.load_errors.append(msg)

                key = rec_id if isinstance(rec_id, str) and rec_id else path.stem
                if key in seen_files:
                    msg = f"Duplicate {label} ID {key!r} in {seen_files[key]} and {rel}"
                    if not lenient:
                        raise ValueError(msg)
                    self.load_errors.append(msg)
                    # Do NOT silently overwrite the first loaded record
                    continue
                seen_files[key] = rel
                target[key] = obj

        for attr, filename in LEDGER_FILES.items():
            path = self.data_dir / filename
            records: list[dict[str, Any]] = []
            if path.exists():
                for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                    if not line.strip():
                        continue
                    try:
                        records.append(json.loads(line))
                    except Exception as exc:
                        msg = f"Failed to parse {path.relative_to(self.root)}:{lineno}: {exc}"
                        if not lenient:
                            raise ValueError(msg) from exc
                        self.load_errors.append(msg)
            setattr(self, attr, records)

        self._init_counters()

    def _init_counters(self) -> None:
        self._counters = {p: 0 for p in ("P", "F", "S", "C", "D", "Q", "AS", "E")}

        def _bump(val: Any) -> None:
            if not isinstance(val, str):
                return
            m = ID_PREFIX_NUM_RE.match(val)
            if m:
                prefix, num = m.group(1), int(m.group(2))
                if num > self._counters.get(prefix, 0):
                    self._counters[prefix] = num

        for pid, person in self.people.items():
            _bump(pid)
            for ev in person.get("events") or []:
                _bump(ev.get("id"))
        for fid, fam in self.families.items():
            _bump(fid)
            for ev in fam.get("events") or []:
                _bump(ev.get("id"))
        for sid in self.sources:
            _bump(sid)
        for ledger in (self.claims, self.decisions, self.searches, self.associates):
            for rec in ledger:
                _bump(rec.get("id"))

    def next_id(self, prefix: str) -> str:
        nxt = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = nxt
        return f"{prefix}-{nxt:04d}"

    def save_meta(self) -> None:
        self.meta["updated_at"] = schema.utc_now_iso()
        atomic_write_json(self.data_dir / "meta.json", self.meta)

    def save_person(self, person_id: str) -> None:
        atomic_write_json(self.people_dir / f"{person_id}.json", self.people[person_id])

    def save_family(self, family_id: str) -> None:
        atomic_write_json(self.families_dir / f"{family_id}.json", self.families[family_id])

    def save_source(self, source_id: str) -> None:
        atomic_write_json(self.sources_dir / f"{source_id}.json", self.sources[source_id])

    def save_ledger(self, kind: str) -> None:
        filename = LEDGER_FILES[kind]
        atomic_write_jsonl(self.data_dir / filename, getattr(self, kind))

    def save_all(self) -> None:
        self.people_dir.mkdir(parents=True, exist_ok=True)
        self.families_dir.mkdir(parents=True, exist_ok=True)
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        self.save_meta()
        for pid in sorted(self.people):
            self.save_person(pid)
        for fid in sorted(self.families):
            self.save_family(fid)
        for sid in sorted(self.sources):
            self.save_source(sid)
        for kind in LEDGER_FILES:
            self.save_ledger(kind)


def init_project(
    root: Path | str,
    project: str,
    title: str,
    proband_name: str,
    submitter: str = "",
    force: bool = False,
) -> GenealogyStore:
    """Initialize a new canonical genealogy project directory.

    Refuses to overwrite an existing `<root>/data/meta.json` unless `force=True`.
    """
    root_path = Path(root).resolve()
    meta_path = root_path / "data" / "meta.json"
    if meta_path.exists() and not force:
        raise FileExistsError(
            f"Project already initialized at {root_path} ({meta_path} exists). Pass force=True to overwrite."
        )

    for rel in (
        "data/people",
        "data/families",
        "data/sources",
        "sources",
        "profiles",
        "research-logs",
        "exports",
    ):
        (root_path / rel).mkdir(parents=True, exist_ok=True)

    gitignore = root_path / ".gitignore"
    existing_lines: list[str] = []
    if gitignore.exists():
        existing_lines = gitignore.read_text(encoding="utf-8").splitlines()
    for entry in GITIGNORE_ENTRIES:
        if entry not in existing_lines:
            existing_lines.append(entry)
    atomic_write_text(gitignore, "\n".join(existing_lines) + "\n")

    now = schema.utc_now_iso()
    meta = {
        "schema_version": schema.SCHEMA_VERSION,
        "project": project,
        "title": title,
        "proband_id": "P-0001",
        "submitter": submitter or proband_name,
        "created_at": now,
        "updated_at": now,
        "human_handoff_notes": [],
    }
    atomic_write_json(meta_path, meta)

    proband = {
        "id": "P-0001",
        "legacy_ids": [],
        "ahnentafel": 1,
        "merged_into": None,
        "name": schema.normalize_name_parts(proband_name),
        "sex": "U",
        "living": True,
        "status": "living",
        "confidence": "high",
        "events": [],
        "parent_families": [],
        "spouse_families": [],
        "source_ids": [],
        "warm_with": None,
        "profile_path": None,
        "legacy_summary": None,
        "notes": [],
    }
    atomic_write_json(root_path / "data" / "people" / "P-0001.json", proband)

    for filename in LEDGER_FILES.values():
        ledger_path = root_path / "data" / filename
        if force or not ledger_path.exists():
            atomic_write_text(ledger_path, "")

    store = GenealogyStore(root_path)
    rebuild_sqlite_index(store)
    return store


def _mentions_living_str(val: Any) -> str:
    if val is True:
        return "true"
    if val is False:
        return "false"
    return "unknown"


def _build_sqlite_at(store: GenealogyStore, tmp_path: Path) -> None:
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(
            """
            CREATE TABLE people (
                id TEXT PRIMARY KEY,
                ahnentafel INTEGER,
                merged_into TEXT,
                full_name TEXT NOT NULL,
                given_name TEXT,
                surname TEXT,
                maiden_name TEXT,
                sex TEXT NOT NULL,
                living INTEGER NOT NULL,
                status TEXT NOT NULL,
                confidence TEXT NOT NULL,
                birth_year INTEGER,
                death_year INTEGER,
                warm_with TEXT,
                profile_path TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE families (
                id TEXT PRIMARY KEY,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE family_partners (
                family_id TEXT NOT NULL REFERENCES families(id),
                person_id TEXT NOT NULL REFERENCES people(id),
                role TEXT NOT NULL,
                PRIMARY KEY (family_id, person_id)
            ) STRICT;

            CREATE TABLE family_children (
                family_id TEXT NOT NULL REFERENCES families(id),
                person_id TEXT NOT NULL REFERENCES people(id),
                pedigree TEXT NOT NULL,
                confidence TEXT NOT NULL,
                PRIMARY KEY (family_id, person_id)
            ) STRICT;

            CREATE TABLE sources (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_class TEXT NOT NULL,
                info_class TEXT NOT NULL,
                read_method TEXT NOT NULL,
                repository TEXT,
                url TEXT,
                citation TEXT,
                census_year INTEGER,
                year INTEGER,
                mentions_living TEXT NOT NULL,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE source_files (
                id INTEGER PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id),
                path TEXT NOT NULL,
                kind TEXT,
                caption TEXT,
                mentions_living TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE events (
                id TEXT PRIMARY KEY,
                owner_type TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                type TEXT NOT NULL,
                subtype TEXT,
                date_text TEXT,
                year INTEGER,
                month INTEGER,
                place TEXT,
                description TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE claims (
                id TEXT PRIMARY KEY,
                source_id TEXT REFERENCES sources(id),
                persona_name TEXT,
                person_id TEXT REFERENCES people(id),
                field TEXT NOT NULL,
                value TEXT NOT NULL,
                quote TEXT,
                read_method TEXT,
                model_version TEXT,
                crop_path TEXT,
                created_at TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE decisions (
                id TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                ruling TEXT NOT NULL,
                confidence TEXT NOT NULL,
                supersedes TEXT,
                rationale TEXT,
                decided_by TEXT,
                decided_at TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE searches (
                id TEXT PRIMARY KEY,
                repository TEXT,
                host TEXT,
                collection TEXT,
                query TEXT,
                method TEXT NOT NULL,
                model_version TEXT,
                coverage TEXT,
                outcome TEXT NOT NULL,
                resume_cursor TEXT,
                reopen_if TEXT,
                notes TEXT,
                recorded_at TEXT,
                json TEXT NOT NULL
            ) STRICT;

            CREATE TABLE associates (
                id TEXT PRIMARY KEY,
                associate_name TEXT NOT NULL,
                category TEXT NOT NULL,
                event_context TEXT,
                location TEXT,
                branch TEXT,
                relationship_status TEXT,
                mentions_living TEXT,
                json TEXT NOT NULL
            ) STRICT;
            """
        )

        event_seq = 0

        for pid in sorted(store.people):
            p = store.people[pid]
            name = schema.normalize_name_parts(p.get("name"))
            by, _ = schema.earliest_birth_year_month(p)
            dy, _ = schema.earliest_death_year_month(p)
            conn.execute(
                """
                INSERT INTO people (
                    id, ahnentafel, merged_into, full_name, given_name, surname, maiden_name,
                    sex, living, status, confidence, birth_year, death_year, warm_with,
                    profile_path, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    p.get("ahnentafel"),
                    p.get("merged_into"),
                    name["full"],
                    name["given"],
                    name["surname"],
                    name.get("maiden"),
                    str(p.get("sex") or "U"),
                    1 if p.get("living") else 0,
                    str(p.get("status") or "partial"),
                    str(p.get("confidence") or "medium"),
                    by,
                    dy,
                    p.get("warm_with"),
                    p.get("profile_path"),
                    json.dumps(p, sort_keys=True, ensure_ascii=False),
                ),
            )
            for ev in p.get("events") or []:
                event_seq += 1
                eid = ev.get("id") or f"P:{pid}:{event_seq}"
                ey, em = schema.extract_year_month(ev.get("date"), ev.get("year"), ev.get("month"))
                # Plain INSERT (never INSERT OR REPLACE) so event ID collisions fail loudly
                conn.execute(
                    """
                    INSERT INTO events (
                        id, owner_type, owner_id, type, subtype, date_text, year, month,
                        place, description, json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(eid),
                        "person",
                        pid,
                        str(ev.get("type") or "EVEN"),
                        ev.get("subtype"),
                        ev.get("date"),
                        ey,
                        em,
                        ev.get("place"),
                        ev.get("description"),
                        json.dumps(ev, sort_keys=True, ensure_ascii=False),
                    ),
                )

        for fid in sorted(store.families):
            f = store.families[fid]
            conn.execute(
                "INSERT INTO families (id, json) VALUES (?, ?)",
                (fid, json.dumps(f, sort_keys=True, ensure_ascii=False)),
            )
            for partner in f.get("partners") or []:
                ppid = partner.get("person_id")
                if ppid in store.people:
                    conn.execute(
                        "INSERT OR IGNORE INTO family_partners (family_id, person_id, role) VALUES (?, ?, ?)",
                        (fid, ppid, str(partner.get("role") or "partner")),
                    )
            for child in f.get("children") or []:
                cpid = child.get("person_id")
                if cpid in store.people:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO family_children (family_id, person_id, pedigree, confidence)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            fid,
                            cpid,
                            str(child.get("pedigree") or "birth"),
                            str(child.get("confidence") or "candidate"),
                        ),
                    )
            for ev in f.get("events") or []:
                event_seq += 1
                eid = ev.get("id") or f"F:{fid}:{event_seq}"
                ey, em = schema.extract_year_month(ev.get("date"), ev.get("year"), ev.get("month"))
                conn.execute(
                    """
                    INSERT INTO events (
                        id, owner_type, owner_id, type, subtype, date_text, year, month,
                        place, description, json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(eid),
                        "family",
                        fid,
                        str(ev.get("type") or "EVEN"),
                        ev.get("subtype"),
                        ev.get("date"),
                        ey,
                        em,
                        ev.get("place"),
                        ev.get("description"),
                        json.dumps(ev, sort_keys=True, ensure_ascii=False),
                    ),
                )

        file_seq = 0
        for sid in sorted(store.sources):
            s = store.sources[sid]
            conn.execute(
                """
                INSERT INTO sources (
                    id, title, source_class, info_class, read_method, repository, url,
                    citation, census_year, year, mentions_living, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    str(s.get("title") or ""),
                    str(s.get("source_class") or "unknown"),
                    str(s.get("info_class") or "indeterminate"),
                    str(s.get("read_method") or "unknown"),
                    s.get("repository"),
                    s.get("url"),
                    s.get("citation"),
                    s.get("census_year"),
                    s.get("year"),
                    _mentions_living_str(s.get("mentions_living")),
                    json.dumps(s, sort_keys=True, ensure_ascii=False),
                ),
            )
            for fe in s.get("files") or []:
                file_seq += 1
                conn.execute(
                    """
                    INSERT INTO source_files (id, source_id, path, kind, caption, mentions_living, json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        file_seq,
                        sid,
                        str(fe.get("path") or ""),
                        fe.get("kind"),
                        fe.get("caption"),
                        _mentions_living_str(fe.get("mentions_living"))
                        if "mentions_living" in fe and fe["mentions_living"] is not None
                        else None,
                        json.dumps(fe, sort_keys=True, ensure_ascii=False),
                    ),
                )

        for c in store.claims:
            cid = c.get("id")
            if not cid:
                continue
            src_id = c.get("source_id") if c.get("source_id") in store.sources else None
            per_id = c.get("person_id") if c.get("person_id") in store.people else None
            conn.execute(
                """
                INSERT INTO claims (
                    id, source_id, persona_name, person_id, field, value, quote,
                    read_method, model_version, crop_path, created_at, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    src_id,
                    c.get("persona_name"),
                    per_id,
                    str(c.get("field") or ""),
                    str(c.get("value") or ""),
                    c.get("quote"),
                    c.get("read_method"),
                    c.get("model_version"),
                    c.get("crop_path"),
                    c.get("created_at"),
                    json.dumps(c, sort_keys=True, ensure_ascii=False),
                ),
            )

        for d in store.decisions:
            did = d.get("id")
            if not did:
                continue
            conn.execute(
                """
                INSERT INTO decisions (
                    id, target, ruling, confidence, supersedes, rationale, decided_by, decided_at, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    str(d.get("target") or ""),
                    str(d.get("ruling") or ""),
                    str(d.get("confidence") or ""),
                    d.get("supersedes"),
                    d.get("rationale"),
                    d.get("decided_by"),
                    d.get("decided_at"),
                    json.dumps(d, sort_keys=True, ensure_ascii=False),
                ),
            )

        for q in store.searches:
            qid = q.get("id")
            if not qid:
                continue
            conn.execute(
                """
                INSERT INTO searches (
                    id, repository, host, collection, query, method, model_version,
                    coverage, outcome, resume_cursor, reopen_if, notes, recorded_at, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qid,
                    q.get("repository"),
                    q.get("host"),
                    q.get("collection"),
                    q.get("query"),
                    str(q.get("method") or "manual"),
                    q.get("model_version"),
                    q.get("coverage"),
                    str(q.get("outcome") or "none"),
                    q.get("resume_cursor"),
                    q.get("reopen_if"),
                    q.get("notes"),
                    q.get("recorded_at"),
                    json.dumps(q, sort_keys=True, ensure_ascii=False),
                ),
            )

        for a in store.associates:
            aid = a.get("id")
            if not aid:
                continue
            conn.execute(
                """
                INSERT INTO associates (
                    id, associate_name, category, event_context, location, branch,
                    relationship_status, mentions_living, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    str(a.get("associate_name") or ""),
                    str(a.get("category") or "other"),
                    a.get("event_context"),
                    a.get("location"),
                    a.get("branch"),
                    a.get("relationship_status"),
                    _mentions_living_str(a.get("mentions_living"))
                    if "mentions_living" in a and a["mentions_living"] is not None
                    else "unknown",
                    json.dumps(a, sort_keys=True, ensure_ascii=False),
                ),
            )

        conn.execute(
            """
            CREATE VIEW IF NOT EXISTS people_flat AS
            SELECT
                p.id,
                p.ahnentafel,
                p.merged_into,
                p.full_name,
                p.given_name AS given,
                p.surname,
                p.maiden_name AS maiden,
                p.sex,
                p.living,
                p.status,
                p.confidence,
                p.birth_year,
                p.death_year,
                json_array_length(coalesce(json_extract(p.json, '$.source_ids'), '[]')) AS source_count,
                json_array_length(coalesce(json_extract(p.json, '$.parent_families'), '[]')) AS parent_family_count,
                p.warm_with,
                p.profile_path
            FROM people p
            """
        )
        conn.execute(
            """
            CREATE VIEW IF NOT EXISTS sources_flat AS
            SELECT
                s.id,
                s.title,
                s.source_class,
                s.info_class,
                s.read_method,
                s.repository,
                s.url,
                s.year,
                s.census_year,
                s.mentions_living,
                (SELECT COUNT(*) FROM source_files sf WHERE sf.source_id = s.id) AS file_count
            FROM sources s
            """
        )
        conn.commit()
    except Exception:
        conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        conn.close()


def stage_sqlite_index(store: GenealogyStore) -> Path:
    """Build staged SQLite index at `<root>/.gen/.index.sqlite.tmp.<pid>` without replacing live DB yet."""
    gen_dir = store.root / ".gen"
    gen_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = gen_dir / f".index.sqlite.tmp.{os.getpid()}"
    _build_sqlite_at(store, tmp_path)
    return tmp_path


def rebuild_sqlite_index(store: GenealogyStore) -> Path:
    """Build derived STRICT SQLite index at `<root>/.gen/index.sqlite` atomically."""
    db_path = store.root / ".gen" / "index.sqlite"
    tmp_path = stage_sqlite_index(store)
    os.replace(tmp_path, db_path)
    return db_path


def _newest_data_mtime(root: Path) -> float:
    data_dir = root / "data"
    newest = 0.0
    if not data_dir.exists():
        return newest
    for f in data_dir.rglob("*"):
        if f.is_file():
            try:
                mt = f.stat().st_mtime
                if mt > newest:
                    newest = mt
            except OSError:
                pass
    return newest


def _find_duckdb_bin() -> str | None:
    if DUCKDB_DEFAULT_BIN.exists() and os.access(DUCKDB_DEFAULT_BIN, os.X_OK):
        return str(DUCKDB_DEFAULT_BIN)
    return shutil.which("duckdb")


def _sql_quote(path: Path | str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _scan_json_dir_keys(files: list[Path]) -> tuple[set[str], set[str], set[str]]:
    """Inspect top-level, name-struct, and event-struct keys actually present across JSON files."""
    top_keys: set[str] = set()
    name_keys: set[str] = set()
    event_keys: set[str] = set()
    for fp in files:
        try:
            obj = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        top_keys.update(obj.keys())
        nm = obj.get("name")
        if isinstance(nm, dict):
            name_keys.update(nm.keys())
        evs = obj.get("events")
        if isinstance(evs, list):
            for ev in evs:
                if isinstance(ev, dict):
                    event_keys.update(ev.keys())
    return top_keys, name_keys, event_keys


def _build_duckdb_views_sql(root: Path) -> str:
    data_dir = root / "data"
    stmts: list[str] = []

    dir_specs = [
        (
            "people",
            data_dir / "people",
            "P-*.json",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS BIGINT) AS ahnentafel, "
            "CAST(NULL AS VARCHAR) AS sex, CAST(NULL AS BOOLEAN) AS living, "
            "CAST(NULL AS VARCHAR) AS status, CAST(NULL AS VARCHAR) AS confidence WHERE FALSE",
        ),
        (
            "families",
            data_dir / "families",
            "F-*.json",
            "SELECT CAST(NULL AS VARCHAR) AS id WHERE FALSE",
        ),
        (
            "sources",
            data_dir / "sources",
            "S-*.json",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS title, "
            "CAST(NULL AS VARCHAR) AS source_class, CAST(NULL AS VARCHAR) AS info_class, "
            "CAST(NULL AS VARCHAR) AS read_method WHERE FALSE",
        ),
    ]
    for view_name, directory, glob_pat, empty_sql in dir_specs:
        if directory.exists() and any(directory.glob(glob_pat)):
            pat = _sql_quote(directory / glob_pat)
            stmts.append(
                f"CREATE VIEW {view_name} AS SELECT * FROM read_json_auto({pat}, format='unstructured', union_by_name=true);"
            )
        else:
            stmts.append(f"CREATE VIEW {view_name} AS {empty_sql};")

    jsonl_specs = [
        (
            "claims",
            data_dir / "claims.jsonl",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS source_id, "
            "CAST(NULL AS VARCHAR) AS persona_name, CAST(NULL AS VARCHAR) AS person_id, "
            "CAST(NULL AS VARCHAR) AS field, CAST(NULL AS VARCHAR) AS value WHERE FALSE",
        ),
        (
            "decisions",
            data_dir / "decisions.jsonl",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS target, "
            "CAST(NULL AS VARCHAR) AS ruling, CAST(NULL AS VARCHAR) AS confidence, "
            "CAST(NULL AS VARCHAR) AS rationale WHERE FALSE",
        ),
        (
            "searches",
            data_dir / "searches.jsonl",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS repository, "
            "CAST(NULL AS VARCHAR) AS method, CAST(NULL AS VARCHAR) AS outcome, "
            "CAST(NULL AS VARCHAR) AS resume_cursor WHERE FALSE",
        ),
        (
            "associates",
            data_dir / "associates.jsonl",
            "SELECT CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS associate_name, "
            "CAST(NULL AS VARCHAR) AS category, CAST(NULL AS VARCHAR) AS location WHERE FALSE",
        ),
    ]
    for view_name, fpath, empty_sql in jsonl_specs:
        has_rows = fpath.exists() and any(
            line.strip() for line in fpath.read_text(encoding="utf-8").splitlines()
        )
        if has_rows:
            qpath = _sql_quote(fpath)
            stmts.append(
                f"CREATE VIEW {view_name} AS SELECT * FROM read_json_auto({qpath}, format='newline_delimited', union_by_name=true);"
            )
        else:
            stmts.append(f"CREATE VIEW {view_name} AS {empty_sql};")

    # Flattened convenience views so ad-hoc SQL can reference full_name, surname,
    # birth_year, death_year, and counts directly without nested struct/list boilerplate.
    # Inspect present keys first so optional fields never trigger DuckDB Binder Errors.
    people_files = sorted((data_dir / "people").glob("P-*.json")) if (data_dir / "people").exists() else []
    if people_files:
        p_top, p_name, p_ev = _scan_json_dir_keys(people_files)

        def _pcol(col: str, cast_type: str) -> str:
            return col if col in p_top else f"CAST(NULL AS {cast_type}) AS {col}"

        def _ncol(key: str, alias: str) -> str:
            if "name" in p_top and key in p_name:
                qkey = f'"{key}"' if key == "full" else key
                return f"name.{qkey} AS {alias}"
            return f"CAST(NULL AS VARCHAR) AS {alias}"

        if "events" in p_top and "type" in p_ev and "year" in p_ev:
            birth_expr = (
                "list_min(list_transform("
                "list_filter(coalesce(events, []), lambda e: e.type IN ('BIRT','CHR','BAPM') AND e.year IS NOT NULL), "
                "lambda e: e.year)) AS birth_year"
            )
            death_expr = (
                "list_min(list_transform("
                "list_filter(coalesce(events, []), lambda e: e.type IN ('DEAT','BURI') AND e.year IS NOT NULL), "
                "lambda e: e.year)) AS death_year"
            )
        else:
            birth_expr = "CAST(NULL AS BIGINT) AS birth_year"
            death_expr = "CAST(NULL AS BIGINT) AS death_year"

        src_cnt = "len(coalesce(source_ids, []))" if "source_ids" in p_top else "CAST(0 AS BIGINT)"
        pf_cnt = "len(coalesce(parent_families, []))" if "parent_families" in p_top else "CAST(0 AS BIGINT)"

        stmts.append(
            "CREATE VIEW people_flat AS SELECT "
            f"{_pcol('id', 'VARCHAR')}, {_pcol('ahnentafel', 'BIGINT')}, {_pcol('merged_into', 'VARCHAR')}, "
            f"{_ncol('full', 'full_name')}, {_ncol('given', 'given')}, {_ncol('surname', 'surname')}, {_ncol('maiden', 'maiden')}, "
            f"{_pcol('sex', 'VARCHAR')}, {_pcol('living', 'BOOLEAN')}, {_pcol('status', 'VARCHAR')}, {_pcol('confidence', 'VARCHAR')}, "
            f"{birth_expr}, {death_expr}, "
            f"{src_cnt} AS source_count, {pf_cnt} AS parent_family_count, "
            f"{_pcol('warm_with', 'VARCHAR')}, {_pcol('profile_path', 'VARCHAR')} "
            "FROM people;"
        )
    else:
        stmts.append(
            "CREATE VIEW people_flat AS SELECT "
            "CAST(NULL AS VARCHAR) AS id, CAST(NULL AS BIGINT) AS ahnentafel, CAST(NULL AS VARCHAR) AS merged_into, "
            "CAST(NULL AS VARCHAR) AS full_name, CAST(NULL AS VARCHAR) AS given, CAST(NULL AS VARCHAR) AS surname, "
            "CAST(NULL AS VARCHAR) AS maiden, CAST(NULL AS VARCHAR) AS sex, CAST(NULL AS BOOLEAN) AS living, "
            "CAST(NULL AS VARCHAR) AS status, CAST(NULL AS VARCHAR) AS confidence, "
            "CAST(NULL AS BIGINT) AS birth_year, CAST(NULL AS BIGINT) AS death_year, "
            "CAST(NULL AS BIGINT) AS source_count, CAST(NULL AS BIGINT) AS parent_family_count, "
            "CAST(NULL AS VARCHAR) AS warm_with, CAST(NULL AS VARCHAR) AS profile_path WHERE FALSE;"
        )

    source_files = sorted((data_dir / "sources").glob("S-*.json")) if (data_dir / "sources").exists() else []
    if source_files:
        s_top, _, _ = _scan_json_dir_keys(source_files)

        def _scol(col: str, cast_type: str) -> str:
            return col if col in s_top else f"CAST(NULL AS {cast_type}) AS {col}"

        f_cnt = "len(coalesce(files, []))" if "files" in s_top else "CAST(0 AS BIGINT)"
        stmts.append(
            "CREATE VIEW sources_flat AS SELECT "
            f"{_scol('id', 'VARCHAR')}, {_scol('title', 'VARCHAR')}, {_scol('source_class', 'VARCHAR')}, "
            f"{_scol('info_class', 'VARCHAR')}, {_scol('read_method', 'VARCHAR')}, {_scol('repository', 'VARCHAR')}, "
            f"{_scol('url', 'VARCHAR')}, {_scol('year', 'BIGINT')}, {_scol('census_year', 'BIGINT')}, "
            f"{_scol('mentions_living', 'VARCHAR')}, {f_cnt} AS file_count "
            "FROM sources;"
        )
    else:
        stmts.append(
            "CREATE VIEW sources_flat AS SELECT "
            "CAST(NULL AS VARCHAR) AS id, CAST(NULL AS VARCHAR) AS title, CAST(NULL AS VARCHAR) AS source_class, "
            "CAST(NULL AS VARCHAR) AS info_class, CAST(NULL AS VARCHAR) AS read_method, "
            "CAST(NULL AS VARCHAR) AS repository, CAST(NULL AS VARCHAR) AS url, "
            "CAST(NULL AS BIGINT) AS year, CAST(NULL AS BIGINT) AS census_year, "
            "CAST(NULL AS VARCHAR) AS mentions_living, CAST(NULL AS BIGINT) AS file_count WHERE FALSE;"
        )

    return "\n".join(stmts) + "\n"


def _has_multiple_sql_statements(sql: str) -> bool:
    """Detect >1 semicolon-separated SQL statements outside single/double quotes."""
    in_single = False
    in_double = False
    stmts = 0
    buf: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_double:
            if in_single and i + 1 < n and sql[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == ";" and not in_single and not in_double:
            if "".join(buf).strip():
                stmts += 1
            buf = []
        else:
            buf.append(ch)
        i += 1
    if "".join(buf).strip():
        stmts += 1
    return stmts > 1


def describe_query_schema(root: Path | str, engine: str = "auto") -> dict[str, list[dict[str, Any]]]:
    """Return column schemas for all registered query views."""
    views = ("people_flat", "sources_flat", "people", "families", "sources", "claims", "decisions", "searches", "associates")
    root_path = Path(root).resolve()
    duckdb_bin = _find_duckdb_bin() if engine in ("auto", "duckdb") else None
    out: dict[str, list[dict[str, Any]]] = {}
    if duckdb_bin:
        for v in views:
            rows = run_duckdb_query(root_path, f"DESCRIBE {v}", engine="duckdb")
            out[v] = [{"column": r.get("column_name"), "type": r.get("column_type")} for r in rows]
        return out
    sqlite_tables = (
        "people_flat",
        "sources_flat",
        "people",
        "families",
        "family_partners",
        "family_children",
        "sources",
        "source_files",
        "events",
        "claims",
        "decisions",
        "searches",
        "associates",
    )
    for t in sqlite_tables:
        rows = run_duckdb_query(root_path, f"PRAGMA table_info({t})", engine="sqlite")
        out[t] = [{"column": r.get("name"), "type": r.get("type")} for r in rows]
    return out


def run_duckdb_query(root: Path | str, sql: str, engine: str = "auto") -> list[dict[str, Any]]:
    """Run an ad-hoc SQL query over `data/` using DuckDB (default) or fresh SQLite fallback."""
    root_path = Path(root).resolve()
    if _has_multiple_sql_statements(sql):
        raise ValueError(
            "Multiple SQL statements are not supported in a single `gen query` call; "
            "run one statement per call (or use `gen query --schema` to inspect all views)."
        )
    duckdb_bin = _find_duckdb_bin() if engine in ("auto", "duckdb") else None

    if engine == "duckdb" and not duckdb_bin:
        raise RuntimeError("duckdb binary not found (install duckdb or pass --engine sqlite)")

    if duckdb_bin:
        init_sql = _build_duckdb_views_sql(root_path)
        query_sql = sql.strip()
        if not query_sql.endswith(";"):
            query_sql += ";"
        with tempfile.NamedTemporaryFile("w", suffix=".sql", encoding="utf-8", delete=False) as init_fh:
            init_fh.write(init_sql)
            init_path = Path(init_fh.name)
        try:
            proc = subprocess.run(
                [duckdb_bin, "-json", "-init", str(init_path), "-c", query_sql],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"DuckDB query failed: {proc.stderr.strip() or proc.stdout.strip()}")
            out = proc.stdout.strip()
            if not out:
                return []
            return json.loads(out)
        finally:
            init_path.unlink(missing_ok=True)

    # SQLite fallback with automatic freshness check against data/ mtimes
    db_path = root_path / ".gen" / "index.sqlite"
    needs_rebuild = (not db_path.exists()) or (_newest_data_mtime(root_path) > db_path.stat().st_mtime)
    if needs_rebuild:
        store = GenealogyStore(root_path)
        db_path = rebuild_sqlite_index(store)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql)
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()
