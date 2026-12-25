#!/usr/bin/env python3
"""Canonical genealogy schema constants, validators, privacy containment,
safe path validation, and unified accepted-edge lineage traversal.

Pure Python standard library only.
Contract: references/schema.md (v1).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
CURRENT_YEAR = datetime.now().year

SEX_VALUES = frozenset({"M", "F", "U"})
STATUS_VALUES = frozenset({"living", "complete", "partial", "low_confidence", "cold"})
CONFIDENCE_VALUES = frozenset({"high", "medium", "low", "unverified"})
PEDIGREE_VALUES = frozenset({"birth", "step", "adopted", "foster"})
EDGE_CONFIDENCE_VALUES = frozenset({"confirmed", "probable", "candidate"})
EDGE_CONFIDENCE_RANK = {"confirmed": 3, "probable": 2, "candidate": 1}

PERSON_EVENT_TYPES = frozenset(
    {
        "BIRT",
        "CHR",
        "BAPM",
        "DEAT",
        "BURI",
        "CENS",
        "RESI",
        "OCCU",
        "IMMI",
        "EMIG",
        "NATU",
        "MIL",
        "EVEN",
    }
)
FAMILY_EVENT_TYPES = frozenset(
    {
        "MARR",
        "DIV",
        "ANUL",
        "ENGA",
        "MARB",
        "MARC",
        "MARL",
        "MARS",
        "CENS",
        "RESI",
        "EVEN",
    }
)
PARTNER_ROLES = frozenset({"husband", "wife", "partner", "spouse"})
SOURCE_CLASSES = frozenset({"original", "derivative", "authored", "unknown"})
INFO_CLASSES = frozenset({"primary", "secondary", "indeterminate"})
READ_METHODS = frozenset({"image", "ocr", "text", "index", "database", "oral", "unknown"})
DECISION_RULINGS = frozenset({"accept", "reject", "tentative", "merge", "split"})
CONCLUSIVE_RULINGS = frozenset({"accept", "reject", "merge", "split"})
DECIDED_BY_VALUES = frozenset({"lead", "human"})
SEARCH_METHODS = frozenset(
    {
        "api",
        "image_eye",
        "pdf_text",
        "vlm_kurrent",
        "vlm_heritage",
        "vlm_chandra",
        "vlm_glm",
        "fast_ocr",
        "index",
        "browser",
        "manual",
    }
)
SEARCH_OUTCOMES = frozenset({"found", "none", "blocked", "ocr_only", "incomplete", "human_only"})
ASSOCIATE_CATEGORIES = frozenset(
    {"neighbor", "witness", "informant", "burial_lot", "military", "community", "other"}
)

PERSON_ID_RE = re.compile(r"^P-\d{4,}$")
FAMILY_ID_RE = re.compile(r"^F-\d{4,}$")
SOURCE_ID_RE = re.compile(r"^S-\d{4,}$")
CLAIM_ID_RE = re.compile(r"^C-\d{4,}$")
DECISION_ID_RE = re.compile(r"^D-\d{4,}$")
SEARCH_ID_RE = re.compile(r"^Q-\d{4,}$")
ASSOCIATE_ID_RE = re.compile(r"^AS-\d{4,}$")
EVENT_ID_RE = re.compile(r"^E-\d{4,}$")
TEMP_ID_RE = re.compile(r"^\$[A-Za-z][A-Za-z0-9_-]*$")
EDGE_TARGET_RE = re.compile(
    r"^edge:(P-\d{4,}|\$[A-Za-z][A-Za-z0-9_-]*)->(F-\d{4,}|\$[A-Za-z][A-Za-z0-9_-]*)$"
)
URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
USER_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)")

DEFAULT_ALLOWED_ROOTS = ("sources", "evidence", "profiles", "reports/profiles")

MONTH_NUM = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

YEAR_RE = re.compile(r"\b(1[4-9]\d{2}|20[0-9]\d)\b")
MONTH_RE = re.compile(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\b")


def get_current_year() -> int:
    return datetime.now().year


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_years(date_str: str | None) -> list[int]:
    if not date_str:
        return []
    return [int(y) for y in YEAR_RE.findall(str(date_str))]


def extract_year_month(
    date_str: str | None,
    fallback_year: int | None = None,
    fallback_month: int | None = None,
) -> tuple[int | None, int | None]:
    yrs = extract_years(date_str)
    year = fallback_year if isinstance(fallback_year, int) else (yrs[0] if yrs else None)
    month = fallback_month if isinstance(fallback_month, int) else None
    if month is None and date_str:
        m = MONTH_RE.search(str(date_str).upper())
        if m:
            month = MONTH_NUM[m.group(1)]
    return year, month


def event_years(event: dict[str, Any]) -> list[int]:
    yrs = extract_years(event.get("date"))
    ey = event.get("year")
    if isinstance(ey, int) and ey not in yrs:
        yrs.insert(0, ey)
    return yrs


def normalize_name_parts(name: dict[str, Any] | str | None) -> dict[str, Any]:
    if isinstance(name, str):
        full = name.strip()
        parts = full.split()
        given = " ".join(parts[:-1]) if len(parts) > 1 else full
        surname = parts[-1] if len(parts) > 1 else ""
        return {
            "full": full,
            "given": given,
            "surname": surname,
            "maiden": None,
            "nicknames": [],
            "variants": [],
        }
    if not isinstance(name, dict):
        return {
            "full": "",
            "given": "",
            "surname": "",
            "maiden": None,
            "nicknames": [],
            "variants": [],
        }
    full = str(name.get("full") or "").strip()
    given = name.get("given")
    surname = name.get("surname")
    if not full and (given or surname):
        full = " ".join(p for p in [str(given or "").strip(), str(surname or "").strip()] if p)
    if full and (given is None or surname is None):
        parts = full.split()
        if given is None:
            given = " ".join(parts[:-1]) if len(parts) > 1 else full
        if surname is None:
            surname = parts[-1] if len(parts) > 1 else ""
    return {
        "full": full,
        "given": str(given or "").strip(),
        "surname": str(surname or "").strip(),
        "maiden": name.get("maiden"),
        "nicknames": list(name.get("nicknames") or []),
        "variants": list(name.get("variants") or []),
    }


def earliest_birth_year_month(person: dict[str, Any]) -> tuple[int | None, int | None]:
    candidates: list[tuple[int, int | None]] = []
    for ev in person.get("events") or []:
        if ev.get("type") in ("BIRT", "CHR", "BAPM"):
            y, m = extract_year_month(ev.get("date"), ev.get("year"), ev.get("month"))
            if y is not None:
                candidates.append((y, m))
    if not candidates:
        return None, None
    return min(candidates, key=lambda ym: (ym[0], ym[1] if ym[1] is not None else 0))


def earliest_death_year_month(person: dict[str, Any]) -> tuple[int | None, int | None]:
    candidates: list[tuple[int, int | None]] = []
    for ev in person.get("events") or []:
        if ev.get("type") in ("DEAT", "BURI"):
            y, m = extract_year_month(ev.get("date"), ev.get("year"), ev.get("month"))
            if y is not None:
                candidates.append((y, m))
    if not candidates:
        return None, None
    return min(candidates, key=lambda ym: (ym[0], ym[1] if ym[1] is not None else 13))


def has_death_event(person: dict[str, Any]) -> bool:
    return any(ev.get("type") in ("DEAT", "BURI") for ev in (person.get("events") or []))


def validate_project_relpath(
    root: Path | str | None,
    rel_path: Any,
    allowed_roots: tuple[str, ...] = DEFAULT_ALLOWED_ROOTS,
    check_exists: bool = False,
) -> tuple[bool, str | None, Path | None]:
    """Validate a project-relative media/profile path for strict containment.

    Rejects absolute paths, `..` traversal, URI schemes, control characters,
    paths outside `allowed_roots`, resolved symlinks escaping `<root>/<allowed>`,
    and directories (when `check_exists=True`).
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        return False, "path must be a non-empty string", None
    raw = rel_path.strip()
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        return False, f"path contains forbidden control characters: {rel_path!r}", None
    if URI_SCHEME_RE.match(raw):
        return False, f"URI scheme not allowed in project path: {rel_path!r}", None
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or Path(raw).is_absolute():
        return False, f"absolute path not allowed: {rel_path!r}", None

    parts = [p for p in norm.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        return False, f"path traversal component not allowed: {rel_path!r}", None

    clean_norm = "/".join(parts)
    matched_root: str | None = None
    for ar in allowed_roots:
        ar_clean = ar.strip("/").replace("\\", "/")
        if clean_norm == ar_clean:
            return False, f"path must reference a file inside {ar_clean}/, not the directory itself: {rel_path!r}", None
        if clean_norm.startswith(ar_clean + "/"):
            matched_root = ar_clean
            break
    if matched_root is None:
        return (
            False,
            f"path {rel_path!r} must be under one of {allowed_roots}",
            None,
        )

    if root is None:
        return True, None, None

    root_resolved = Path(root).resolve()
    allowed_base = (root_resolved / matched_root).resolve()
    if not allowed_base.is_relative_to(root_resolved):
        return (
            False,
            f"allowed root {matched_root}/ resolves outside project root: {rel_path!r}",
            None,
        )
    candidate = root_resolved / clean_norm
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return False, f"failed to resolve path {rel_path!r}: {exc}", None

    if not resolved.is_relative_to(allowed_base):
        return (
            False,
            f"resolved path escapes allowed root {matched_root}/: {rel_path!r}",
            None,
        )

    if check_exists:
        if not resolved.exists():
            return False, f"missing file: {rel_path}", None
        if not resolved.is_file():
            return False, f"path must be a regular file, not a directory: {rel_path}", None

    return True, None, resolved


def resolve_merged_person(
    people: dict[str, dict[str, Any]],
    person_id: str,
) -> tuple[str, list[str], bool]:
    """Follow `merged_into` pointers safely with cycle protection.

    Returns `(terminal_id, chain_ids, has_cycle)`.
    """
    chain: list[str] = []
    visited: set[str] = set()
    cur = person_id
    while cur in people:
        if cur in visited:
            return cur, chain, True
        visited.add(cur)
        chain.append(cur)
        nxt = people[cur].get("merged_into")
        if not nxt or nxt not in people:
            return cur, chain, False
        cur = nxt
    return cur, chain, False


def find_merge_cycles(people: dict[str, dict[str, Any]]) -> list[list[str]]:
    """Return any cycles in `merged_into` chains."""
    cycles: list[list[str]] = []
    seen_cycles: set[frozenset[str]] = set()
    for pid in sorted(people):
        if not people[pid].get("merged_into"):
            continue
        term, chain, has_cycle = resolve_merged_person(people, pid)
        if has_cycle:
            idx = chain.index(term) if term in chain else 0
            cyc = chain[idx:]
            key = frozenset(cyc)
            if key not in seen_cycles:
                seen_cycles.add(key)
                cycles.append(cyc)
    return cycles


def is_person_living(person: dict[str, Any], current_year: int | None = None) -> bool:
    """Deterministic living-person check.

    True if:
      - person.living is True, OR
      - person.status == "living", OR
      - no DEAT/BURI event AND earliest BIRT/CHR/BAPM year > current_year - 110.
    """
    cy = current_year if current_year is not None else get_current_year()
    if person.get("living") is True:
        return True
    if person.get("status") == "living":
        return True
    if has_death_event(person):
        return False
    birt_y, _ = earliest_birth_year_month(person)
    if birt_y is not None and birt_y > cy - 110:
        return True
    return False


def is_media_private(
    source: dict[str, Any] | None,
    file_entry: dict[str, Any] | None = None,
    current_year: int | None = None,
) -> bool:
    """Strict fail-closed privacy check for sources and local media files.

    - If `file_entry` is provided:
        returns True UNLESS `file_entry.get("mentions_living") is False` AND
        (`(source or {}).get("mentions_living") is False` OR `file_entry.get("kind") == "crop"`).
        Missing/`None`/`"unknown"`/`True` ALWAYS returns True!
    - If `file_entry` is None:
        returns True UNLESS `(source or {}).get("mentions_living") is False`.
    """
    _ = current_year if current_year is not None else get_current_year()
    src_flag = (source or {}).get("mentions_living")

    if file_entry is not None:
        fe_flag = file_entry.get("mentions_living")
        if fe_flag is not False:
            return True
        if src_flag is False or file_entry.get("kind") == "crop":
            return False
        return True

    return src_flag is not False


def _compile_living_name_patterns(
    people: dict[str, dict[str, Any]],
    living_ids: set[str],
) -> tuple[list[str], list[re.Pattern[str]]]:
    """Collect multi-word living full names / variants / given+surname pairs so shared
    standalone surnames with deceased ancestors do not false-positive."""
    phrases: set[str] = set()
    for pid in sorted(living_ids):
        p = people.get(pid)
        if not p:
            continue
        name = normalize_name_parts(p.get("name"))
        full = name["full"].strip()
        given = name["given"].strip()
        surname = name["surname"].strip()
        maiden = str(name.get("maiden") or "").strip()

        if full and full.lower() != "living":
            # Full name (prefer >= 2 words, or unique single name if >= 4 chars)
            if len(full.split()) >= 2 or len(full) >= 4:
                phrases.add(full)
        if given and surname:
            phrases.add(f"{given} {surname}")
            first_given = given.split()[0]
            if first_given and len(first_given) >= 2:
                phrases.add(f"{first_given} {surname}")
            # GEDCOM slash format e.g. "Alex /Rivera/"
            phrases.add(f"{given} /{surname}/")
        if given and maiden:
            phrases.add(f"{given} {maiden}")
            first_given = given.split()[0]
            if first_given and len(first_given) >= 2:
                phrases.add(f"{first_given} {maiden}")
        for var in name.get("variants") or []:
            vs = str(var).strip()
            if len(vs.split()) >= 2:
                phrases.add(vs)
        for nick in name.get("nicknames") or []:
            ns = str(nick).strip()
            if len(ns.split()) >= 2:
                phrases.add(ns)
            elif ns and surname and len(ns) >= 2:
                phrases.add(f"{ns} {surname}")

    sorted_phrases = sorted(phrases, key=lambda s: (-len(s), s.lower()))
    patterns: list[re.Pattern[str]] = []
    for ph in sorted_phrases:
        # Match whitespace flexibly and require word boundaries around alphanumeric edges
        tokens = [re.escape(t) for t in ph.split()]
        body = r"\s+".join(tokens)
        prefix = r"\b" if ph[0].isalnum() else ""
        suffix = r"\b" if ph[-1].isalnum() else ""
        patterns.append(re.compile(f"{prefix}{body}{suffix}", re.IGNORECASE))
    return sorted_phrases, patterns


def text_matches_living_or_private(
    text: str | None,
    living_name_patterns: list[re.Pattern[str]],
    private_rel_paths: set[str],
) -> list[str]:
    """Scan a string for living names, private media paths, `/Users/` paths, or SSNs."""
    if not text:
        return []
    hits: list[str] = []
    for pat in living_name_patterns:
        m = pat.search(text)
        if m:
            hits.append(f"living name match: {m.group(0)!r}")
    low = text.lower()
    for rp in sorted(private_rel_paths):
        if rp and rp.lower() in low:
            hits.append(f"private media path: {rp!r}")
        else:
            fname = Path(rp).name
            if fname and len(fname) >= 5 and fname.lower() in low:
                hits.append(f"private media filename: {fname!r}")
    m_user = USER_HOME_PATH_RE.search(text)
    if m_user:
        hits.append(f"local user path: {m_user.group(0)!r}")
    m_ssn = SSN_RE.search(text)
    if m_ssn:
        hits.append(f"SSN-shaped token: {m_ssn.group(0)!r}")
    return hits


def build_privacy_context(store: Any, current_year: int | None = None) -> dict[str, Any]:
    """Build canonical living-identity map, resolved-path media privacy map, and
    excluded source/associate sets across the entire store."""
    cy = current_year if current_year is not None else get_current_year()
    people: dict[str, dict[str, Any]] = store.people
    families: dict[str, dict[str, Any]] = store.families
    sources: dict[str, dict[str, Any]] = store.sources
    root = Path(store.root).resolve()

    # 1. Cycle-safe merge chains: if ANY member in a merge chain is living, the whole chain is living
    merge_survivor: dict[str, str] = {}
    chain_groups: dict[str, set[str]] = {}
    for pid in sorted(people):
        surv, chain, _ = resolve_merged_person(people, pid)
        merge_survivor[pid] = surv
        grp = chain_groups.setdefault(surv, set())
        grp.update(chain)

    living_ids: set[str] = set()
    for surv, members in chain_groups.items():
        if any(is_person_living(people[m], cy) for m in members if m in people):
            living_ids.update(members)

    # 2. Living name patterns
    living_names, living_name_patterns = _compile_living_name_patterns(people, living_ids)

    # 3. Canonical resolved-path privacy map across ALL sources & files
    private_paths: set[Path] = set()
    private_rel_paths: set[str] = set()
    source_has_living_file_person: set[str] = set()

    for sid, src in sorted(sources.items()):
        for fe in src.get("files") or []:
            rel = str(fe.get("path") or "").strip().replace("\\", "/")
            if not rel:
                continue
            fe_pids = {merge_survivor.get(p, p) for p in (fe.get("person_ids") or [])}
            fe_raw_pids = set(fe.get("person_ids") or [])
            has_living_pid = bool((fe_pids | fe_raw_pids) & living_ids)
            if has_living_pid:
                source_has_living_file_person.add(sid)

            fe_private = is_media_private(src, fe, cy) or has_living_pid
            if fe_private:
                private_rel_paths.add(rel)
                ok, _, resolved = validate_project_relpath(
                    root, rel, allowed_roots=("sources", "evidence"), check_exists=False
                )
                if ok and resolved is not None:
                    private_paths.add(resolved)
                else:
                    try:
                        private_paths.add((root / rel).resolve())
                    except OSError:
                        pass

    # 4. Identify sources linked to any living person via person/event/family/file refs
    living_linked_sources: set[str] = set(source_has_living_file_person)
    for pid in living_ids:
        p = people.get(pid)
        if not p:
            continue
        living_linked_sources.update(p.get("source_ids") or [])
        for ev in p.get("events") or []:
            living_linked_sources.update(ev.get("source_ids") or [])

    living_partner_families: set[str] = set()
    for fid, fam in sorted(families.items()):
        partner_ids = {pt.get("person_id") for pt in (fam.get("partners") or []) if pt.get("person_id")}
        partner_resolved = {merge_survivor.get(p, p) for p in partner_ids}
        child_ids = {ch.get("person_id") for ch in (fam.get("children") or []) if ch.get("person_id")}
        child_resolved = {merge_survivor.get(c, c) for c in child_ids}

        if (partner_ids | partner_resolved) & living_ids:
            living_partner_families.add(fid)

        if (partner_ids | partner_resolved | child_ids | child_resolved) & living_ids:
            living_linked_sources.update(fam.get("source_ids") or [])
            for ev in fam.get("events") or []:
                living_linked_sources.update(ev.get("source_ids") or [])

    # 5. Exclude sources matching mentions_living !== false, living link, or living name/private path in metadata
    private_source_ids: set[str] = set()
    for sid, src in sorted(sources.items()):
        if is_media_private(src, None, cy):
            private_source_ids.add(sid)
            continue
        if sid in living_linked_sources:
            private_source_ids.add(sid)
            continue
        meta_blob = "\n".join(
            str(x)
            for x in [
                src.get("title") or "",
                src.get("citation") or "",
                src.get("url") or "",
                *(src.get("notes") or []),
            ]
            if x
        )
        if text_matches_living_or_private(meta_blob, living_name_patterns, private_rel_paths):
            private_source_ids.add(sid)

    # 6. Exclude associates where mentions_living !== false or any participant is living
    private_associate_ids: set[str] = set()
    for assoc in store.associates:
        aid = assoc.get("id")
        if not aid:
            continue
        if assoc.get("mentions_living") is not False:
            private_associate_ids.add(aid)
            continue
        apids = set(assoc.get("person_ids") or [])
        apids_resolved = {merge_survivor.get(p, p) for p in apids}
        if (apids | apids_resolved) & living_ids:
            private_associate_ids.add(aid)
            continue
        if set(assoc.get("source_ids") or []) & private_source_ids:
            private_associate_ids.add(aid)
            continue
        assoc_blob = "\n".join(
            str(x)
            for x in [
                assoc.get("associate_name") or "",
                assoc.get("event_context") or "",
                assoc.get("location") or "",
                assoc.get("relationship_status") or "",
            ]
            if x
        )
        if text_matches_living_or_private(assoc_blob, living_name_patterns, private_rel_paths):
            private_associate_ids.add(aid)

    return {
        "current_year": cy,
        "merge_survivor": merge_survivor,
        "living_ids": living_ids,
        "living_partner_families": living_partner_families,
        "living_names": living_names,
        "living_name_patterns": living_name_patterns,
        "private_paths": private_paths,
        "private_rel_paths": private_rel_paths,
        "private_source_ids": private_source_ids,
        "private_associate_ids": private_associate_ids,
    }


def _is_mentions_living_val(val: Any) -> bool:
    return val is True or val is False or val == "unknown"


def _check_id_or_temp(val: Any, pattern: re.Pattern[str], allow_temp: bool) -> bool:
    if not isinstance(val, str):
        return False
    if pattern.match(val):
        return True
    if allow_temp and TEMP_ID_RE.match(val):
        return True
    return False


def validate_meta(meta: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(meta, dict) or not meta:
        return ["meta.json must be a non-empty JSON object"]
    if meta.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"meta.schema_version must be {SCHEMA_VERSION}")
    for key in ("project", "title", "proband_id"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            errs.append(f"meta.{key} must be a non-empty string")
    if isinstance(meta.get("proband_id"), str) and not PERSON_ID_RE.match(meta["proband_id"]):
        errs.append(f"meta.proband_id invalid format: {meta['proband_id']!r}")
    if "human_handoff_notes" in meta and not isinstance(meta["human_handoff_notes"], list):
        errs.append("meta.human_handoff_notes must be a list")
    return errs


def _validate_event(
    ev: Any,
    valid_types: frozenset[str],
    ctx: str,
    allow_temp: bool = False,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(ev, dict):
        return [f"{ctx} must be an object"]
    etype = ev.get("type")
    if etype not in valid_types:
        errs.append(f"{ctx}.type invalid: {etype!r}")
    if ev.get("id") is not None and not _check_id_or_temp(ev["id"], EVENT_ID_RE, allow_temp):
        errs.append(f"{ctx}.id invalid: {ev['id']!r}")
    if ev.get("year") is not None and not isinstance(ev["year"], int):
        errs.append(f"{ctx}.year must be int or null")
    if ev.get("month") is not None:
        if not isinstance(ev["month"], int) or not (1 <= ev["month"] <= 12):
            errs.append(f"{ctx}.month must be int 1..12 or null")
    for s_id in ev.get("source_ids") or []:
        if not _check_id_or_temp(s_id, SOURCE_ID_RE, allow_temp):
            errs.append(f"{ctx}.source_ids contains invalid id: {s_id!r}")
    for c_id in ev.get("claim_ids") or []:
        if not _check_id_or_temp(c_id, CLAIM_ID_RE, allow_temp):
            errs.append(f"{ctx}.claim_ids contains invalid id: {c_id!r}")
    if "conflicts" in ev and ev["conflicts"] is not None and not isinstance(ev["conflicts"], list):
        errs.append(f"{ctx}.conflicts must be a list")
    return errs


def validate_person(person: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(person, dict):
        return ["person must be a JSON object"]
    pid = person.get("id")
    if not allow_temp:
        if not isinstance(pid, str) or not PERSON_ID_RE.match(pid):
            errs.append(f"person.id invalid: {pid!r}")
    elif pid is not None and not _check_id_or_temp(pid, PERSON_ID_RE, True):
        errs.append(f"person.id invalid: {pid!r}")

    name = person.get("name")
    if not isinstance(name, dict) or not isinstance(name.get("full"), str) or not name["full"].strip():
        errs.append(f"person {pid}: name.full must be a non-empty string")
    if person.get("sex") not in SEX_VALUES:
        errs.append(f"person {pid}: sex must be one of {sorted(SEX_VALUES)}, got {person.get('sex')!r}")
    if not isinstance(person.get("living"), bool):
        errs.append(f"person {pid}: living must be boolean")
    if person.get("status") not in STATUS_VALUES:
        errs.append(f"person {pid}: status invalid: {person.get('status')!r}")
    if person.get("confidence") not in CONFIDENCE_VALUES:
        errs.append(f"person {pid}: confidence invalid: {person.get('confidence')!r}")
    if person.get("merged_into") is not None and not _check_id_or_temp(
        person["merged_into"], PERSON_ID_RE, allow_temp
    ):
        errs.append(f"person {pid}: merged_into invalid: {person['merged_into']!r}")
    if person.get("ahnentafel") is not None and (
        not isinstance(person["ahnentafel"], int) or person["ahnentafel"] < 1
    ):
        errs.append(f"person {pid}: ahnentafel must be positive int or null")
    if person.get("profile_path") is not None:
        ok, perr, _ = validate_project_relpath(
            None, person["profile_path"], allowed_roots=("profiles", "reports/profiles")
        )
        if not ok:
            errs.append(f"person {pid}: profile_path invalid: {perr}")

    events = person.get("events", [])
    if not isinstance(events, list):
        errs.append(f"person {pid}: events must be a list")
    else:
        for idx, ev in enumerate(events):
            errs.extend(_validate_event(ev, PERSON_EVENT_TYPES, f"person {pid}.events[{idx}]", allow_temp))

    pfs = person.get("parent_families", [])
    if not isinstance(pfs, list):
        errs.append(f"person {pid}: parent_families must be a list")
    else:
        for idx, pf in enumerate(pfs):
            if not isinstance(pf, dict):
                errs.append(f"person {pid}.parent_families[{idx}] must be object")
                continue
            if not _check_id_or_temp(pf.get("family_id"), FAMILY_ID_RE, allow_temp):
                errs.append(f"person {pid}.parent_families[{idx}].family_id invalid: {pf.get('family_id')!r}")
            if pf.get("pedigree", "birth") not in PEDIGREE_VALUES:
                errs.append(f"person {pid}.parent_families[{idx}].pedigree invalid: {pf.get('pedigree')!r}")
            if pf.get("confidence", "candidate") not in EDGE_CONFIDENCE_VALUES:
                errs.append(f"person {pid}.parent_families[{idx}].confidence invalid: {pf.get('confidence')!r}")
            if pf.get("decision_id") is not None and not _check_id_or_temp(
                pf["decision_id"], DECISION_ID_RE, allow_temp
            ):
                errs.append(
                    f"person {pid}.parent_families[{idx}].decision_id invalid: {pf.get('decision_id')!r}"
                )

    sfs = person.get("spouse_families", [])
    if not isinstance(sfs, list):
        errs.append(f"person {pid}: spouse_families must be a list")
    else:
        for sf in sfs:
            if not _check_id_or_temp(sf, FAMILY_ID_RE, allow_temp):
                errs.append(f"person {pid}.spouse_families contains invalid id: {sf!r}")

    for sid in person.get("source_ids") or []:
        if not _check_id_or_temp(sid, SOURCE_ID_RE, allow_temp):
            errs.append(f"person {pid}.source_ids contains invalid id: {sid!r}")

    return errs


def validate_family(family: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(family, dict):
        return ["family must be a JSON object"]
    fid = family.get("id")
    if not allow_temp:
        if not isinstance(fid, str) or not FAMILY_ID_RE.match(fid):
            errs.append(f"family.id invalid: {fid!r}")
    elif fid is not None and not _check_id_or_temp(fid, FAMILY_ID_RE, True):
        errs.append(f"family.id invalid: {fid!r}")

    partners = family.get("partners", [])
    if not isinstance(partners, list):
        errs.append(f"family {fid}: partners must be a list")
    else:
        for idx, p in enumerate(partners):
            if not isinstance(p, dict):
                errs.append(f"family {fid}.partners[{idx}] must be object")
                continue
            if not _check_id_or_temp(p.get("person_id"), PERSON_ID_RE, allow_temp):
                errs.append(f"family {fid}.partners[{idx}].person_id invalid: {p.get('person_id')!r}")
            if p.get("role") not in PARTNER_ROLES:
                errs.append(f"family {fid}.partners[{idx}].role invalid: {p.get('role')!r}")

    children = family.get("children", [])
    if not isinstance(children, list):
        errs.append(f"family {fid}: children must be a list")
    else:
        for idx, c in enumerate(children):
            if not isinstance(c, dict):
                errs.append(f"family {fid}.children[{idx}] must be object")
                continue
            if not _check_id_or_temp(c.get("person_id"), PERSON_ID_RE, allow_temp):
                errs.append(f"family {fid}.children[{idx}].person_id invalid: {c.get('person_id')!r}")
            if c.get("pedigree", "birth") not in PEDIGREE_VALUES:
                errs.append(f"family {fid}.children[{idx}].pedigree invalid: {c.get('pedigree')!r}")
            if c.get("confidence", "candidate") not in EDGE_CONFIDENCE_VALUES:
                errs.append(f"family {fid}.children[{idx}].confidence invalid: {c.get('confidence')!r}")

    events = family.get("events", [])
    if not isinstance(events, list):
        errs.append(f"family {fid}: events must be a list")
    else:
        for idx, ev in enumerate(events):
            errs.extend(_validate_event(ev, FAMILY_EVENT_TYPES, f"family {fid}.events[{idx}]", allow_temp))

    for sid in family.get("source_ids") or []:
        if not _check_id_or_temp(sid, SOURCE_ID_RE, allow_temp):
            errs.append(f"family {fid}.source_ids contains invalid id: {sid!r}")

    return errs


def validate_source(source: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(source, dict):
        return ["source must be a JSON object"]
    sid = source.get("id")
    label = sid or source.get("temp_id")
    if not allow_temp:
        if not isinstance(sid, str) or not SOURCE_ID_RE.match(sid):
            errs.append(f"source.id invalid: {sid!r}")
    elif sid is not None and not _check_id_or_temp(sid, SOURCE_ID_RE, True):
        errs.append(f"source.id invalid: {sid!r}")

    if not isinstance(source.get("title"), str) or not source["title"].strip():
        errs.append(f"source {label}: title must be a non-empty string")
    if source.get("source_class") not in SOURCE_CLASSES:
        errs.append(f"source {label}: source_class invalid: {source.get('source_class')!r}")
    if source.get("info_class") not in INFO_CLASSES:
        errs.append(f"source {label}: info_class invalid: {source.get('info_class')!r}")
    if source.get("read_method") not in READ_METHODS:
        errs.append(f"source {label}: read_method invalid: {source.get('read_method')!r}")
    if not _is_mentions_living_val(source.get("mentions_living")):
        errs.append(f"source {label}: mentions_living must be true, false, or 'unknown'")
    if source.get("year") is not None and not isinstance(source["year"], int):
        errs.append(f"source {label}: year must be int or null")
    if source.get("census_year") is not None and not isinstance(source["census_year"], int):
        errs.append(f"source {label}: census_year must be int or null")

    files = source.get("files", [])
    if not isinstance(files, list):
        errs.append(f"source {label}: files must be a list")
    else:
        for idx, fe in enumerate(files):
            if not isinstance(fe, dict):
                errs.append(f"source {label}.files[{idx}] must be object")
                continue
            ok, perr, _ = validate_project_relpath(
                None, fe.get("path"), allowed_roots=("sources", "evidence")
            )
            if not ok:
                errs.append(f"source {label}.files[{idx}].path invalid: {perr}")
            # Require explicit mentions_living on every file entry (fail closed!)
            if "mentions_living" not in fe or not _is_mentions_living_val(fe.get("mentions_living")):
                errs.append(
                    f"source {label}.files[{idx}].mentions_living is required and must be true, false, or 'unknown'"
                )
            for pid in fe.get("person_ids") or []:
                if not _check_id_or_temp(pid, PERSON_ID_RE, allow_temp):
                    errs.append(f"source {label}.files[{idx}].person_ids contains invalid id: {pid!r}")

    if allow_temp and "staged_files" in source and source["staged_files"] is not None:
        staged = source["staged_files"]
        if not isinstance(staged, list):
            errs.append(f"source {label}: staged_files must be a list")
        else:
            for idx, sf in enumerate(staged):
                if not isinstance(sf, dict):
                    errs.append(f"source {label}.staged_files[{idx}] must be object")
                    continue
                if not isinstance(sf.get("src"), str) or not sf["src"].strip():
                    errs.append(f"source {label}.staged_files[{idx}].src must be a non-empty path string")
                ok, perr, _ = validate_project_relpath(
                    None, sf.get("target_relpath"), allowed_roots=("sources", "evidence")
                )
                if not ok:
                    errs.append(f"source {label}.staged_files[{idx}].target_relpath invalid: {perr}")
                if "mentions_living" not in sf or not _is_mentions_living_val(sf.get("mentions_living")):
                    errs.append(
                        f"source {label}.staged_files[{idx}].mentions_living is required and must be true, false, or 'unknown'"
                    )
                for pid in sf.get("person_ids") or []:
                    if not _check_id_or_temp(pid, PERSON_ID_RE, allow_temp):
                        errs.append(
                            f"source {label}.staged_files[{idx}].person_ids contains invalid id: {pid!r}"
                        )
    return errs


def validate_claim(claim: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(claim, dict):
        return ["claim must be a JSON object"]
    cid = claim.get("id")
    if not allow_temp:
        if not isinstance(cid, str) or not CLAIM_ID_RE.match(cid):
            errs.append(f"claim.id invalid: {cid!r}")
    elif cid is not None and not _check_id_or_temp(cid, CLAIM_ID_RE, True):
        errs.append(f"claim.id invalid: {cid!r}")

    if not _check_id_or_temp(claim.get("source_id"), SOURCE_ID_RE, allow_temp):
        errs.append(f"claim {cid}: source_id invalid: {claim.get('source_id')!r}")
    if claim.get("person_id") is not None and not _check_id_or_temp(
        claim["person_id"], PERSON_ID_RE, allow_temp
    ):
        errs.append(f"claim {cid}: person_id invalid: {claim.get('person_id')!r}")
    for key in ("persona_name", "field"):
        if not isinstance(claim.get(key), str) or not claim[key].strip():
            errs.append(f"claim {cid}: {key} must be a non-empty string")
    if claim.get("value") is None or (isinstance(claim.get("value"), str) and not claim["value"].strip()):
        errs.append(f"claim {cid}: value must be present and non-empty")
    if claim.get("read_method") not in READ_METHODS:
        errs.append(f"claim {cid}: read_method invalid: {claim.get('read_method')!r}")
    return errs


def validate_decision(decision: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(decision, dict):
        return ["decision must be a JSON object"]
    did = decision.get("id")
    if not allow_temp:
        if not isinstance(did, str) or not DECISION_ID_RE.match(did):
            errs.append(f"decision.id invalid: {did!r}")
    elif did is not None and not _check_id_or_temp(did, DECISION_ID_RE, True):
        errs.append(f"decision.id invalid: {did!r}")

    target = decision.get("target")
    valid_target = isinstance(target, str) and (
        _check_id_or_temp(target, PERSON_ID_RE, allow_temp)
        or _check_id_or_temp(target, FAMILY_ID_RE, allow_temp)
        or bool(EDGE_TARGET_RE.match(target))
    )
    if not valid_target:
        errs.append(f"decision {did}: target invalid: {target!r}")
    if decision.get("ruling") not in DECISION_RULINGS:
        errs.append(f"decision {did}: ruling invalid: {decision.get('ruling')!r}")
    if decision.get("confidence") not in EDGE_CONFIDENCE_VALUES:
        errs.append(f"decision {did}: confidence invalid: {decision.get('confidence')!r}")
    for key in ("supporting_claims", "conflicting_claims"):
        vals = decision.get(key, [])
        if not isinstance(vals, list):
            errs.append(f"decision {did}: {key} must be a list")
        else:
            for c_id in vals:
                if not _check_id_or_temp(c_id, CLAIM_ID_RE, allow_temp):
                    errs.append(f"decision {did}.{key} contains invalid id: {c_id!r}")
    if decision.get("supersedes") is not None and not _check_id_or_temp(
        decision["supersedes"], DECISION_ID_RE, allow_temp
    ):
        errs.append(f"decision {did}: supersedes invalid: {decision.get('supersedes')!r}")
    if not isinstance(decision.get("rationale"), str) or not decision["rationale"].strip():
        errs.append(f"decision {did}: rationale must be a non-empty string")
    if "decided_by" in decision and decision["decided_by"] is not None:
        if decision["decided_by"] not in DECIDED_BY_VALUES:
            errs.append(f"decision {did}: decided_by invalid: {decision.get('decided_by')!r}")
    return errs


def validate_search(search: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(search, dict):
        return ["search must be a JSON object"]
    qid = search.get("id")
    label = qid or search.get("temp_id")
    if not allow_temp:
        if not isinstance(qid, str) or not SEARCH_ID_RE.match(qid):
            errs.append(f"search.id invalid: {qid!r}")
    elif qid is not None and not _check_id_or_temp(qid, SEARCH_ID_RE, True):
        errs.append(f"search.id invalid: {qid!r}")

    tids = search.get("target_ids", [])
    if not isinstance(tids, list):
        errs.append(f"search {label}: target_ids must be a list")
    else:
        for tid in tids:
            if not (
                _check_id_or_temp(tid, PERSON_ID_RE, allow_temp)
                or _check_id_or_temp(tid, FAMILY_ID_RE, allow_temp)
            ):
                errs.append(f"search {label}: target_ids contains invalid id: {tid!r}")
    if not isinstance(search.get("repository"), str) or not search["repository"].strip():
        errs.append(f"search {label}: repository must be a non-empty string")
    if search.get("method") not in SEARCH_METHODS:
        errs.append(f"search {label}: method invalid: {search.get('method')!r}")
    if search.get("outcome") not in SEARCH_OUTCOMES:
        errs.append(f"search {label}: outcome invalid: {search.get('outcome')!r}")
    method = search.get("method")
    outcome = search.get("outcome")
    if outcome in ("blocked", "incomplete"):
        rc = search.get("resume_cursor")
        if not isinstance(rc, str) or not rc.strip():
            errs.append(
                f"search {label}: outcome={outcome!r} requires a non-empty resume_cursor"
            )
    if "supersedes" in search and search["supersedes"] is not None:
        sup = search["supersedes"]
        if not isinstance(sup, list):
            errs.append(f"search {label}: supersedes must be a list of search IDs (e.g. ['Q-0010'])")
        else:
            for sqid in sup:
                if not _check_id_or_temp(sqid, SEARCH_ID_RE, allow_temp):
                    errs.append(f"search {label}: supersedes contains invalid search id: {sqid!r}")
    if isinstance(method, str) and (method == "fast_ocr" or method.startswith("vlm_")):
        mv = search.get("model_version")
        if not isinstance(mv, str) or not mv.strip():
            errs.append(f"search {label}: method {method!r} requires a non-empty model_version")
        if method == "fast_ocr" and outcome == "none":
            errs.append(
                f"search {label}: fast_ocr negative search must use outcome='ocr_only', never 'none'"
            )
    return errs


def validate_associate(assoc: Any, allow_temp: bool = False) -> list[str]:
    errs: list[str] = []
    if not isinstance(assoc, dict):
        return ["associate must be a JSON object"]
    aid = assoc.get("id")
    if not allow_temp:
        if not isinstance(aid, str) or not ASSOCIATE_ID_RE.match(aid):
            errs.append(f"associate.id invalid: {aid!r}")
    elif aid is not None and not _check_id_or_temp(aid, ASSOCIATE_ID_RE, True):
        errs.append(f"associate.id invalid: {aid!r}")

    if not isinstance(assoc.get("associate_name"), str) or not assoc["associate_name"].strip():
        errs.append(f"associate {aid}: associate_name must be a non-empty string")
    if assoc.get("category") not in ASSOCIATE_CATEGORIES:
        errs.append(f"associate {aid}: category invalid: {assoc.get('category')!r}")
    for pid in assoc.get("person_ids") or []:
        if not _check_id_or_temp(pid, PERSON_ID_RE, allow_temp):
            errs.append(f"associate {aid}: person_ids contains invalid id: {pid!r}")
    for sid in assoc.get("source_ids") or []:
        if not _check_id_or_temp(sid, SOURCE_ID_RE, allow_temp):
            errs.append(f"associate {aid}: source_ids contains invalid id: {sid!r}")
    if "mentions_living" in assoc and assoc["mentions_living"] is not None:
        if not _is_mentions_living_val(assoc["mentions_living"]):
            errs.append(f"associate {aid}: mentions_living must be true, false, or 'unknown'")
    return errs


def validate_packet(packet: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(packet, dict):
        return ["finding packet must be a JSON object"]
    if packet.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"packet.schema_version must be {SCHEMA_VERSION}")
    if not isinstance(packet.get("worker_id"), str) or not packet["worker_id"].strip():
        errs.append("packet.worker_id must be a non-empty string")

    list_sections = (
        "new_sources",
        "new_people",
        "new_families",
        "person_updates",
        "family_updates",
        "claims",
        "decisions",
        "searches",
        "associates",
        "merges",
    )
    for sec in list_sections:
        if sec in packet and not isinstance(packet[sec], list):
            errs.append(f"packet.{sec} must be a list")

    seen_temps: set[str] = set()

    def _check_temp(entry: dict[str, Any], sec: str, idx: int, required: bool) -> None:
        tid = entry.get("temp_id")
        if tid is None:
            if required:
                errs.append(f"packet.{sec}[{idx}].temp_id is required")
            return
        if not isinstance(tid, str) or not TEMP_ID_RE.match(tid):
            errs.append(f"packet.{sec}[{idx}].temp_id invalid: {tid!r}")
            return
        if tid in seen_temps:
            errs.append(f"duplicate temp_id in packet: {tid!r}")
        seen_temps.add(tid)

    for idx, src in enumerate(packet.get("new_sources") or []):
        if not isinstance(src, dict):
            errs.append(f"packet.new_sources[{idx}] must be object")
            continue
        _check_temp(src, "new_sources", idx, required=True)
        errs.extend(validate_source(src, allow_temp=True))

    for idx, p in enumerate(packet.get("new_people") or []):
        if not isinstance(p, dict):
            errs.append(f"packet.new_people[{idx}] must be object")
            continue
        _check_temp(p, "new_people", idx, required=True)
        if p.get("merged_into") is not None:
            errs.append(f"packet.new_people[{idx}].merged_into is forbidden (use packet.merges instead)")
        errs.extend(validate_person(p, allow_temp=True))

    for idx, fam in enumerate(packet.get("new_families") or []):
        if not isinstance(fam, dict):
            errs.append(f"packet.new_families[{idx}] must be object")
            continue
        _check_temp(fam, "new_families", idx, required=True)
        errs.extend(validate_family(fam, allow_temp=True))

    for idx, upd in enumerate(packet.get("person_updates") or []):
        if not isinstance(upd, dict):
            errs.append(f"packet.person_updates[{idx}] must be object")
            continue
        if not _check_id_or_temp(upd.get("person_id"), PERSON_ID_RE, allow_temp=True):
            errs.append(f"packet.person_updates[{idx}].person_id invalid: {upd.get('person_id')!r}")
        if "set_status" in upd and upd["set_status"] not in STATUS_VALUES:
            errs.append(f"packet.person_updates[{idx}].set_status invalid: {upd['set_status']!r}")
        if "set_confidence" in upd and upd["set_confidence"] not in CONFIDENCE_VALUES:
            errs.append(f"packet.person_updates[{idx}].set_confidence invalid: {upd['set_confidence']!r}")
        if "set_living" in upd and not isinstance(upd["set_living"], bool):
            errs.append(f"packet.person_updates[{idx}].set_living must be boolean")
        if "set_sex" in upd and upd["set_sex"] not in SEX_VALUES:
            errs.append(f"packet.person_updates[{idx}].set_sex invalid: {upd['set_sex']!r}")
        if "set_profile_path" in upd and upd["set_profile_path"] is not None:
            ok, perr, _ = validate_project_relpath(
                None, upd["set_profile_path"], allowed_roots=("profiles", "reports/profiles")
            )
            if not ok:
                errs.append(f"packet.person_updates[{idx}].set_profile_path invalid: {perr}")
        for eidx, ev in enumerate(upd.get("add_events") or []):
            errs.extend(
                _validate_event(ev, PERSON_EVENT_TYPES, f"packet.person_updates[{idx}].add_events[{eidx}]", True)
            )
        for sid in upd.get("add_source_ids") or []:
            if not _check_id_or_temp(sid, SOURCE_ID_RE, True):
                errs.append(f"packet.person_updates[{idx}].add_source_ids invalid: {sid!r}")
        for pf_key in ("add_parent_families", "update_parent_families"):
            for pfidx, pf in enumerate(upd.get(pf_key) or []):
                if not isinstance(pf, dict):
                    errs.append(f"packet.person_updates[{idx}].{pf_key}[{pfidx}] must be object")
                    continue
                if not _check_id_or_temp(pf.get("family_id"), FAMILY_ID_RE, True):
                    errs.append(
                        f"packet.person_updates[{idx}].{pf_key}[{pfidx}].family_id invalid: {pf.get('family_id')!r}"
                    )
                if "pedigree" in pf and pf["pedigree"] is not None and pf["pedigree"] not in PEDIGREE_VALUES:
                    errs.append(
                        f"packet.person_updates[{idx}].{pf_key}[{pfidx}].pedigree invalid: {pf['pedigree']!r}"
                    )
                if "confidence" in pf and pf["confidence"] is not None and pf["confidence"] not in EDGE_CONFIDENCE_VALUES:
                    errs.append(
                        f"packet.person_updates[{idx}].{pf_key}[{pfidx}].confidence invalid: {pf['confidence']!r}"
                    )
                if pf.get("decision_id") is not None and not _check_id_or_temp(
                    pf["decision_id"], DECISION_ID_RE, True
                ):
                    errs.append(
                        f"packet.person_updates[{idx}].{pf_key}[{pfidx}].decision_id invalid"
                    )
        for fid in upd.get("add_spouse_families") or []:
            if not _check_id_or_temp(fid, FAMILY_ID_RE, True):
                errs.append(f"packet.person_updates[{idx}].add_spouse_families invalid: {fid!r}")

    for idx, fupd in enumerate(packet.get("family_updates") or []):
        if not isinstance(fupd, dict):
            errs.append(f"packet.family_updates[{idx}] must be object")
            continue
        if not _check_id_or_temp(fupd.get("family_id"), FAMILY_ID_RE, True):
            errs.append(f"packet.family_updates[{idx}].family_id invalid: {fupd.get('family_id')!r}")
        for ptidx, pt in enumerate(fupd.get("add_partners") or []):
            if not isinstance(pt, dict):
                errs.append(f"packet.family_updates[{idx}].add_partners[{ptidx}] must be object")
                continue
            if not _check_id_or_temp(pt.get("person_id"), PERSON_ID_RE, True):
                errs.append(f"packet.family_updates[{idx}].add_partners[{ptidx}].person_id invalid")
            if "role" in pt and pt["role"] is not None and pt["role"] not in PARTNER_ROLES:
                errs.append(f"packet.family_updates[{idx}].add_partners[{ptidx}].role invalid: {pt['role']!r}")
        for cidx, ch in enumerate(fupd.get("add_children") or []):
            if not isinstance(ch, dict):
                errs.append(f"packet.family_updates[{idx}].add_children[{cidx}] must be object")
                continue
            if not _check_id_or_temp(ch.get("person_id"), PERSON_ID_RE, True):
                errs.append(f"packet.family_updates[{idx}].add_children[{cidx}].person_id invalid")
            if "pedigree" in ch and ch["pedigree"] is not None and ch["pedigree"] not in PEDIGREE_VALUES:
                errs.append(
                    f"packet.family_updates[{idx}].add_children[{cidx}].pedigree invalid: {ch['pedigree']!r}"
                )
            if "confidence" in ch and ch["confidence"] is not None and ch["confidence"] not in EDGE_CONFIDENCE_VALUES:
                errs.append(
                    f"packet.family_updates[{idx}].add_children[{cidx}].confidence invalid: {ch['confidence']!r}"
                )
        for eidx, ev in enumerate(fupd.get("add_events") or []):
            errs.extend(
                _validate_event(ev, FAMILY_EVENT_TYPES, f"packet.family_updates[{idx}].add_events[{eidx}]", True)
            )
        for sid in fupd.get("add_source_ids") or []:
            if not _check_id_or_temp(sid, SOURCE_ID_RE, True):
                errs.append(f"packet.family_updates[{idx}].add_source_ids invalid: {sid!r}")

    for idx, c in enumerate(packet.get("claims") or []):
        if not isinstance(c, dict):
            errs.append(f"packet.claims[{idx}] must be object")
            continue
        _check_temp(c, "claims", idx, required=False)
        errs.extend(validate_claim(c, allow_temp=True))

    for idx, d in enumerate(packet.get("decisions") or []):
        if not isinstance(d, dict):
            errs.append(f"packet.decisions[{idx}] must be object")
            continue
        _check_temp(d, "decisions", idx, required=False)
        errs.extend(validate_decision(d, allow_temp=True))

    for idx, q in enumerate(packet.get("searches") or []):
        if not isinstance(q, dict):
            errs.append(f"packet.searches[{idx}] must be object")
            continue
        _check_temp(q, "searches", idx, required=False)
        errs.extend(validate_search(q, allow_temp=True))

    for idx, a in enumerate(packet.get("associates") or []):
        if not isinstance(a, dict):
            errs.append(f"packet.associates[{idx}] must be object")
            continue
        _check_temp(a, "associates", idx, required=False)
        errs.extend(validate_associate(a, allow_temp=True))

    for idx, m in enumerate(packet.get("merges") or []):
        if not isinstance(m, dict):
            errs.append(f"packet.merges[{idx}] must be object")
            continue
        if not _check_id_or_temp(m.get("from_id"), PERSON_ID_RE, True):
            errs.append(f"packet.merges[{idx}].from_id invalid: {m.get('from_id')!r}")
        if not _check_id_or_temp(m.get("into_id"), PERSON_ID_RE, True):
            errs.append(f"packet.merges[{idx}].into_id invalid: {m.get('into_id')!r}")
        if not isinstance(m.get("rationale"), str) or not m["rationale"].strip():
            errs.append(f"packet.merges[{idx}].rationale must be a non-empty string")

    return errs


def _ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def relation_label(ahnentafel: int, generation: int, sex: str = "U") -> str:
    if ahnentafel == 1 or generation == 0:
        return "Proband"
    is_father_slot = ahnentafel % 2 == 0
    if generation == 1:
        return "Father" if is_father_slot else "Mother"
    if generation == 2:
        side = "Paternal" if ahnentafel in (4, 5) else "Maternal"
        parent = "Grandfather" if is_father_slot else "Grandmother"
        return f"{side} {parent}"
    parent = "Grandfather" if is_father_slot else "Grandmother"
    if generation == 3:
        return f"Great-{parent}"
    return f"{_ordinal(generation - 2)} Great-{parent}"


def min_edge_confidence(c1: str, c2: str) -> str:
    r1 = EDGE_CONFIDENCE_RANK.get(c1, 1)
    r2 = EDGE_CONFIDENCE_RANK.get(c2, 1)
    return c1 if r1 <= r2 else c2


def active_decisions_by_target(decisions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return latest non-superseded decision per target string."""
    superseded = {
        d["supersedes"]
        for d in decisions
        if isinstance(d, dict) and isinstance(d.get("supersedes"), str)
    }
    latest: dict[str, dict[str, Any]] = {}
    for d in decisions:
        if not isinstance(d, dict):
            continue
        did = d.get("id")
        tgt = d.get("target")
        if not did or not tgt or did in superseded:
            continue
        prev = latest.get(tgt)
        if prev is None:
            latest[tgt] = d
        else:
            prev_ts = str(prev.get("decided_at") or "")
            cur_ts = str(d.get("decided_at") or "")
            if cur_ts >= prev_ts:
                latest[tgt] = d
    return latest


def evaluate_parent_edges(store: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """Evaluate every `(child_id, family_id)` parent link using canonical rules:
    - Exclude any edge whose latest active decision targeting `edge:<child_id>-><family_id>`
      has `ruling == "reject"`.
    - Combined confidence = weakest of:
        (person_pf.confidence or "candidate"),
        (family_child.confidence or "candidate"),
        and latest active `tentative` decision's confidence (if any).
    """
    people: dict[str, dict[str, Any]] = store.people
    families: dict[str, dict[str, Any]] = store.families
    latest_dec = active_decisions_by_target(store.decisions)

    edges: dict[tuple[str, str], dict[str, Any]] = {}

    for pid, p in sorted(people.items()):
        for pf in p.get("parent_families") or []:
            fid = pf.get("family_id")
            if not fid:
                continue
            fam = families.get(fid)
            fc = None
            if fam:
                fc = next((c for c in (fam.get("children") or []) if c.get("person_id") == pid), None)

            pf_conf = pf.get("confidence") if pf.get("confidence") in EDGE_CONFIDENCE_VALUES else "candidate"
            if fc is not None:
                fc_conf = fc.get("confidence") if fc.get("confidence") in EDGE_CONFIDENCE_VALUES else "candidate"
                combined_conf = min_edge_confidence(pf_conf, fc_conf)
            else:
                combined_conf = pf_conf

            target_key = f"edge:{pid}->{fid}"
            dec = latest_dec.get(target_key)
            accepted = True
            decision_id = pf.get("decision_id")
            if dec is not None:
                decision_id = dec.get("id") or decision_id
                if dec.get("ruling") == "reject":
                    accepted = False
                elif dec.get("ruling") == "tentative":
                    dec_conf = (
                        dec.get("confidence") if dec.get("confidence") in EDGE_CONFIDENCE_VALUES else "candidate"
                    )
                    combined_conf = min_edge_confidence(combined_conf, dec_conf)

            edges[(pid, fid)] = {
                "child_id": pid,
                "family_id": fid,
                "pedigree": pf.get("pedigree") or (fc.get("pedigree") if fc else "birth") or "birth",
                "confidence": combined_conf,
                "accepted": accepted,
                "decision_id": decision_id,
                "decision_ruling": dec.get("ruling") if dec else None,
            }

    return edges


def compute_ahnentafel_and_effective_confidence(store: Any) -> dict[str, Any]:
    """Traverse direct-line accepted birth ancestors starting from meta.proband_id.

    - Cycle-safe `merged_into` resolution.
    - Excludes rejected `(child_id, family_id)` edges.
    - Uses combined weakest edge confidence (missing confidence defaults to `"candidate"`).
    - Assigns Ahnentafel `2n`/`2n+1` from ONLY the single highest-confidence accepted `birth`
      parent family per person, reporting competing accepted birth families cleanly.
    """
    proband_id = (store.meta or {}).get("proband_id")
    people: dict[str, dict[str, Any]] = store.people
    families: dict[str, dict[str, Any]] = store.families
    edge_evals = evaluate_parent_edges(store)

    if not proband_id or proband_id not in people:
        return {
            "proband_id": proband_id,
            "by_person": {},
            "tentative_edges": [],
            "tentative_ancestors": {},
            "competing_parent_families": [],
            "edge_evaluations": edge_evals,
        }

    proband_id, _, _ = resolve_merged_person(people, proband_id)

    by_person: dict[str, dict[str, Any]] = {}
    tentative_edge_map: dict[tuple[str, str], dict[str, Any]] = {}
    tentative_ancestors: dict[str, dict[str, Any]] = {}
    competing_parent_families: list[dict[str, Any]] = []
    seen_competing: set[str] = set()

    def _resolve_parents(fam: dict[str, Any]) -> tuple[str | None, str | None]:
        partners = fam.get("partners") or []
        father: str | None = None
        mother: str | None = None
        unassigned: list[str] = []
        for entry in partners:
            raw_pid = entry.get("person_id")
            if not raw_pid or raw_pid not in people:
                continue
            pid, _, _ = resolve_merged_person(people, raw_pid)
            if pid not in people:
                continue
            role = entry.get("role")
            if role == "husband" and father is None:
                father = pid
            elif role == "wife" and mother is None:
                mother = pid
            else:
                unassigned.append(pid)
        for pid in unassigned:
            sex = people[pid].get("sex")
            if sex == "M" and father is None:
                father = pid
            elif sex == "F" and mother is None:
                mother = pid
            elif father is None:
                father = pid
            elif mother is None:
                mother = pid
        return father, mother

    queue: list[tuple[str, int, int, str, tuple[dict[str, Any], ...], frozenset[str]]] = [
        (proband_id, 1, 0, "confirmed", (), frozenset({proband_id}))
    ]

    while queue:
        pid, ahn, gen, eff_conf, blocking_edges, visited = queue.pop(0)
        person = people.get(pid)
        if not person:
            continue

        existing = by_person.get(pid)
        if existing is None:
            by_person[pid] = {
                "person_id": pid,
                "name": (person.get("name") or {}).get("full", ""),
                "ahnentafel": ahn,
                "all_ahnentafel": [ahn],
                "generation": gen,
                "relation": relation_label(ahn, gen, person.get("sex", "U")),
                "effective_confidence": eff_conf,
                "blocking_edges": list(blocking_edges),
            }
        else:
            if ahn not in existing["all_ahnentafel"]:
                existing["all_ahnentafel"].append(ahn)
                existing["all_ahnentafel"].sort()
            if ahn < existing["ahnentafel"]:
                existing["ahnentafel"] = ahn
                existing["generation"] = gen
                existing["relation"] = relation_label(ahn, gen, person.get("sex", "U"))
            if EDGE_CONFIDENCE_RANK[eff_conf] > EDGE_CONFIDENCE_RANK[existing["effective_confidence"]]:
                existing["effective_confidence"] = eff_conf
                existing["blocking_edges"] = list(blocking_edges)

        for bedge in blocking_edges:
            ekey = (bedge["child_id"], bedge["family_id"])
            rec = tentative_edge_map.setdefault(
                ekey,
                {
                    "child_id": bedge["child_id"],
                    "child_name": bedge["child_name"],
                    "family_id": bedge["family_id"],
                    "confidence": bedge["confidence"],
                    "decision_id": bedge["decision_id"],
                    "dependents": set(),
                },
            )
            rec["dependents"].add(pid)

        # Collect accepted birth parent families using unified edge evaluation
        accepted_birth_edges: list[dict[str, Any]] = []
        for pf in person.get("parent_families") or []:
            fid = pf.get("family_id")
            if not fid or fid not in families:
                continue
            ev = edge_evals.get((pid, fid))
            if not ev or not ev["accepted"] or ev["pedigree"] != "birth":
                continue
            accepted_birth_edges.append(ev)

        accepted_birth_edges.sort(
            key=lambda e: (-EDGE_CONFIDENCE_RANK.get(e["confidence"], 1), e["family_id"])
        )

        if len(accepted_birth_edges) > 1 and pid not in seen_competing:
            seen_competing.add(pid)
            competing_parent_families.append(
                {
                    "person_id": pid,
                    "name": (person.get("name") or {}).get("full", ""),
                    "selected_family_id": accepted_birth_edges[0]["family_id"],
                    "competing_family_ids": [e["family_id"] for e in accepted_birth_edges[1:]],
                }
            )

        # Follow ONLY the single highest-confidence accepted birth parent family
        if not accepted_birth_edges:
            continue
        chosen = accepted_birth_edges[0]
        fid = chosen["family_id"]
        fam = families[fid]
        edge_conf = chosen["confidence"]
        next_eff = min_edge_confidence(eff_conf, edge_conf)
        next_blocking = blocking_edges
        if edge_conf in ("probable", "candidate"):
            edge_info = {
                "child_id": pid,
                "child_name": (person.get("name") or {}).get("full", ""),
                "family_id": fid,
                "confidence": edge_conf,
                "decision_id": chosen["decision_id"],
            }
            next_blocking = blocking_edges + (edge_info,)

        father, mother = _resolve_parents(fam)
        for parent_id, next_ahn in ((father, ahn * 2), (mother, ahn * 2 + 1)):
            if parent_id and parent_id not in visited:
                queue.append(
                    (
                        parent_id,
                        next_ahn,
                        gen + 1,
                        next_eff,
                        next_blocking,
                        visited | {parent_id},
                    )
                )

    for pid, info in sorted(by_person.items(), key=lambda kv: kv[1]["ahnentafel"]):
        if info["effective_confidence"] in ("probable", "candidate"):
            tentative_ancestors[pid] = {
                "person_id": pid,
                "name": info["name"],
                "ahnentafel": info["ahnentafel"],
                "generation": info["generation"],
                "effective_confidence": info["effective_confidence"],
                "blocking_edges": info["blocking_edges"],
            }

    tentative_edges: list[dict[str, Any]] = []
    for ekey, rec in sorted(
        tentative_edge_map.items(),
        key=lambda kv: (by_person.get(kv[0][0], {}).get("ahnentafel", 999999), kv[0][1]),
    ):
        deps = sorted(
            rec["dependents"],
            key=lambda p: by_person.get(p, {}).get("ahnentafel", 999999),
        )
        tentative_edges.append(
            {
                "child_id": rec["child_id"],
                "child_name": rec["child_name"],
                "family_id": rec["family_id"],
                "confidence": rec["confidence"],
                "decision_id": rec["decision_id"],
                "dependent_ancestors": deps,
                "dependent_count": len(deps),
            }
        )

    return {
        "proband_id": proband_id,
        "by_person": by_person,
        "tentative_edges": tentative_edges,
        "tentative_ancestors": tentative_ancestors,
        "competing_parent_families": competing_parent_families,
        "edge_evaluations": edge_evals,
    }
