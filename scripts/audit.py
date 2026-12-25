#!/usr/bin/env python3
"""Canonical genealogy integrity, chronology, source-coverage, U.S. census-gap,
claim-conflict, weakest-link, profile-drift, and reopenable-search auditor.

Implements U.S. census-gap and chronology checks, plus structural integrity,
logic onto the canonical `data/` store. Pure Python standard library only.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import schema
import store as store_mod

US_CENSUS_MONTHS = {
    1850: 6,
    1860: 6,
    1870: 6,
    1880: 6,
    1900: 6,
    1910: 4,
    1920: 1,
    1930: 4,
    1940: 4,
    1950: 4,
}

US_PLACE_RE = re.compile(
    r"\b(?:USA|United States|Alabama|Alaska|Arizona|Arkansas|California|Colorado|"
    r"Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|"
    r"Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
    r"Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|"
    r"New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|"
    r"Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|"
    r"Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|"
    r"District of Columbia|"
    r"AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    r"MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|"
    r"WA|WV|WI|WY|DC)\b"
)

CENSUS_TITLE_RE = re.compile(r"\b(18[5-8]0|19[0-5]0)\s+U\.S\.\s+census\b", re.IGNORECASE)
COMPILED_TREE_RE = re.compile(
    r"Geneanet|WikiTree|Find a Grave|FamilySearch.*Compiled|family tree|"
    r"family sheets|family message|compiled burial profile|PeopleLegacy",
    re.IGNORECASE,
)

CITED_ID_RE = re.compile(r"\b((?:P|F|S|C|D)-\d{4,})\b")
MD_LINK_RE = re.compile(r"\]\(([^)]+)\)")

LOCAL_VLM_MODEL_PATTERNS = {
    "kurrent": ("LightOnOCR-3-1B-Historic-German-Handwriting", "kurrent"),
    "heritage": ("LightOnOCR-3-4B-cultural-heritage-eng", "cultural-heritage"),
    "chandra": ("chandra-ocr",),
    "lighton": ("LightOnOCR-3-4B",),
    "glm": ("GLM-OCR",),
}


def detect_installed_vlm_models(hf_cache_dir: Path | None = None) -> set[str]:
    """Detect locally cached historical handwriting VLM models in HF hub and local-ocr/models."""
    hub = hf_cache_dir or (Path.home() / ".cache" / "huggingface" / "hub")
    installed: set[str] = set()
    entries: list[str] = []
    if hub.exists():
        try:
            entries.extend(p.name for p in hub.iterdir() if p.is_dir() and p.name.startswith("models--"))
        except OSError:
            pass
    if hf_cache_dir is None:
        local_models_env = os.environ.get("LOCAL_OCR_MODELS_DIR")
        if local_models_env:
            local_models_dir = Path(local_models_env).expanduser()
        else:
            local_home = Path(os.environ.get("LOCAL_OCR_HOME", str(Path.home() / ".local" / "share" / "local-ocr"))).expanduser()
            local_models_dir = local_home / "models"
        if local_models_dir.exists():
            try:
                entries.extend(p.name for p in local_models_dir.iterdir() if p.is_dir())
            except OSError:
                pass
    for model_key, needles in LOCAL_VLM_MODEL_PATTERNS.items():
        for entry in entries:
            if any(needle in entry for needle in needles):
                if model_key == "lighton" and "cultural-heritage" in entry:
                    continue
                installed.add(model_key)
    return installed


def _parse_iso_epoch(ts: str | None) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc).timestamp()
    except Exception:
        return None


def _source_census_years(src: dict[str, Any]) -> list[int]:
    years: set[int] = set()
    cy = src.get("census_year")
    if isinstance(cy, int) and cy in US_CENSUS_MONTHS:
        years.add(cy)
    title = src.get("title") or ""
    for m in CENSUS_TITLE_RE.findall(title):
        y = int(m)
        if y in US_CENSUS_MONTHS:
            years.add(y)
    return sorted(years)


def _check_integrity(
    st: store_mod.GenealogyStore,
    current_year: int,
) -> tuple[list[str], set[Path]]:
    errors: list[str] = list(st.load_errors)
    referenced_files: set[Path] = set()

    # 1. Schema validation on every entity & ledger record (including empty/missing meta.json)
    errors.extend(schema.validate_meta(st.meta))
    for pid, person in sorted(st.people.items()):
        errors.extend(schema.validate_person(person))
        if person.get("id") != pid:
            errors.append(f"Person filename/ID mismatch: key={pid}, id={person.get('id')!r}")
    for fid, fam in sorted(st.families.items()):
        errors.extend(schema.validate_family(fam))
        if fam.get("id") != fid:
            errors.append(f"Family filename/ID mismatch: key={fid}, id={fam.get('id')!r}")
    for sid, src in sorted(st.sources.items()):
        errors.extend(schema.validate_source(src))
        if src.get("id") != sid:
            errors.append(f"Source filename/ID mismatch: key={sid}, id={src.get('id')!r}")

    # Check duplicate ledger IDs across claims, decisions, searches, associates
    for label, ledger, validator in (
        ("claim", st.claims, schema.validate_claim),
        ("decision", st.decisions, schema.validate_decision),
        ("search", st.searches, schema.validate_search),
        ("associate", st.associates, schema.validate_associate),
    ):
        seen_ids: set[str] = set()
        for rec in ledger:
            errors.extend(validator(rec))
            rid = rec.get("id") if isinstance(rec, dict) else None
            if isinstance(rid, str) and rid:
                if rid in seen_ids:
                    errors.append(f"Duplicate {label} ID in {label}s.jsonl: {rid}")
                seen_ids.add(rid)

    # Check merge cycles
    for cyc in schema.find_merge_cycles(st.people):
        errors.append(f"Merge cycle detected: {' -> '.join(cyc)}")

    people_ids = set(st.people.keys())
    family_ids = set(st.families.keys())
    source_ids = set(st.sources.keys())
    claim_ids = {c["id"] for c in st.claims if isinstance(c, dict) and c.get("id")}
    decision_ids = {d["id"] for d in st.decisions if isinstance(d, dict) and d.get("id")}

    privacy_ctx = schema.build_privacy_context(st, current_year)
    living_ids = privacy_ctx["living_ids"]

    # 2. Dangling IDs, reciprocal mismatch, safe profile paths, and living invariant
    proband_id = st.meta.get("proband_id")
    if proband_id and proband_id not in people_ids:
        errors.append(f"Dangling meta.proband_id: {proband_id}")

    seen_event_ids: set[str] = set()

    for pid, p in sorted(st.people.items()):
        if p.get("merged_into") and p["merged_into"] not in people_ids:
            errors.append(f"Dangling merged_into on {pid}: {p['merged_into']}")

        if not p.get("merged_into"):
            if (pid in living_ids or schema.is_person_living(p, current_year)) and p.get("living") is not True:
                by, _ = schema.earliest_birth_year_month(p)
                errors.append(
                    f"Missing living: true on {pid} {(p.get('name') or {}).get('full', '')} "
                    f"(b. {by or '?'}, status={p.get('status')!r}, matches living/110-year rule)"
                )

        if p.get("profile_path"):
            ok, perr, _ = schema.validate_project_relpath(
                st.root, p["profile_path"], allowed_roots=("profiles", "reports/profiles"), check_exists=True
            )
            if not ok:
                errors.append(f"Invalid profile_path on {pid}: {perr}")

        for pf in p.get("parent_families") or []:
            fid = pf.get("family_id")
            if fid not in family_ids:
                errors.append(f"Dangling parent_families ref on {pid}: {fid}")
            else:
                fc = next((c for c in (st.families[fid].get("children") or []) if c.get("person_id") == pid), None)
                if fc is None:
                    errors.append(f"Asymmetric parent_families/children link: {pid} -> {fid}")
                else:
                    if pf.get("pedigree") != fc.get("pedigree"):
                        errors.append(
                            f"Reciprocal pedigree mismatch between {pid} ({pf.get('pedigree')!r}) "
                            f"and {fid} ({fc.get('pedigree')!r})"
                        )
                    if pf.get("confidence") != fc.get("confidence"):
                        errors.append(
                            f"Reciprocal confidence mismatch between {pid} ({pf.get('confidence')!r}) "
                            f"and {fid} ({fc.get('confidence')!r})"
                        )
            did = pf.get("decision_id")
            if did and did not in decision_ids:
                errors.append(f"Dangling decision_id on {pid}.parent_families ({fid}): {did}")

        for fid in p.get("spouse_families") or []:
            if fid not in family_ids:
                errors.append(f"Dangling spouse_families ref on {pid}: {fid}")
            else:
                fam_partner_ids = {pt.get("person_id") for pt in (st.families[fid].get("partners") or [])}
                if pid not in fam_partner_ids:
                    errors.append(f"Asymmetric spouse_families/partners link: {pid} -> {fid}")

        for sid in p.get("source_ids") or []:
            if sid not in source_ids:
                errors.append(f"Dangling source_id on {pid}: {sid}")

        for ev in p.get("events") or []:
            eid = ev.get("id")
            if eid:
                if eid in seen_event_ids:
                    errors.append(f"Duplicate event ID {eid!r} on {pid}")
                seen_event_ids.add(eid)
            for sid in ev.get("source_ids") or []:
                if sid not in source_ids:
                    errors.append(f"Dangling event source_id on {pid} ({ev.get('type')}): {sid}")
            for cid in ev.get("claim_ids") or []:
                if cid not in claim_ids:
                    errors.append(f"Dangling event claim_id on {pid} ({ev.get('type')}): {cid}")
            for conf_item in ev.get("conflicts") or []:
                if isinstance(conf_item, str) and schema.CLAIM_ID_RE.match(conf_item):
                    if conf_item not in claim_ids:
                        errors.append(f"Dangling event conflict claim_id on {pid} ({ev.get('type')}): {conf_item}")
                elif isinstance(conf_item, dict):
                    ccid = conf_item.get("claim_id")
                    if isinstance(ccid, str) and schema.CLAIM_ID_RE.match(ccid) and ccid not in claim_ids:
                        errors.append(f"Dangling event conflict claim_id on {pid} ({ev.get('type')}): {ccid}")

    for fid, fam in sorted(st.families.items()):
        for pt in fam.get("partners") or []:
            pid = pt.get("person_id")
            if pid not in people_ids:
                errors.append(f"Dangling partner ref on {fid}: {pid}")
            elif fid not in (st.people[pid].get("spouse_families") or []):
                errors.append(f"Asymmetric partners/spouse_families link: {fid} -> {pid}")
        for ch in fam.get("children") or []:
            pid = ch.get("person_id")
            if pid not in people_ids:
                errors.append(f"Dangling child ref on {fid}: {pid}")
            else:
                pf_ids = {pf.get("family_id") for pf in (st.people[pid].get("parent_families") or [])}
                if fid not in pf_ids:
                    errors.append(f"Asymmetric children/parent_families link: {fid} -> {pid}")
        for sid in fam.get("source_ids") or []:
            if sid not in source_ids:
                errors.append(f"Dangling source_id on {fid}: {sid}")
        for ev in fam.get("events") or []:
            eid = ev.get("id")
            if eid:
                if eid in seen_event_ids:
                    errors.append(f"Duplicate event ID {eid!r} on {fid}")
                seen_event_ids.add(eid)
            for sid in ev.get("source_ids") or []:
                if sid not in source_ids:
                    errors.append(f"Dangling event source_id on {fid} ({ev.get('type')}): {sid}")
            for cid in ev.get("claim_ids") or []:
                if cid not in claim_ids:
                    errors.append(f"Dangling family event claim_id on {fid} ({ev.get('type')}): {cid}")

    # 3. Source local files (safe containment + regular file existence) & person_ids
    for sid, src in sorted(st.sources.items()):
        for fe in src.get("files") or []:
            rel_path = fe.get("path")
            if rel_path:
                ok, perr, resolved = schema.validate_project_relpath(
                    st.root, rel_path, allowed_roots=("sources", "evidence"), check_exists=True
                )
                if not ok:
                    errors.append(f"Invalid/missing local file in {sid}: {perr}")
                elif resolved is not None:
                    referenced_files.add(resolved)
            for pid in fe.get("person_ids") or []:
                if pid not in people_ids:
                    errors.append(f"Dangling person_id in {sid}.files ({rel_path}): {pid}")

    # 4. Ledger cross-references & hard search invariants
    for c in st.claims:
        cid = c.get("id")
        if c.get("source_id") and c["source_id"] not in source_ids:
            errors.append(f"Dangling source_id in claim {cid}: {c['source_id']}")
        if c.get("person_id") and c["person_id"] not in people_ids:
            errors.append(f"Dangling person_id in claim {cid}: {c['person_id']}")

    for d in st.decisions:
        did = d.get("id")
        tgt = d.get("target")
        if isinstance(tgt, str):
            m = schema.EDGE_TARGET_RE.match(tgt)
            if m:
                ep, ef = m.group(1), m.group(2)
                if ep not in people_ids:
                    errors.append(f"Dangling edge person in decision {did}: {ep}")
                if ef not in family_ids:
                    errors.append(f"Dangling edge family in decision {did}: {ef}")
            elif schema.PERSON_ID_RE.match(tgt) and tgt not in people_ids:
                errors.append(f"Dangling person target in decision {did}: {tgt}")
            elif schema.FAMILY_ID_RE.match(tgt) and tgt not in family_ids:
                errors.append(f"Dangling family target in decision {did}: {tgt}")
        for cid in d.get("supporting_claims") or []:
            if cid not in claim_ids:
                errors.append(f"Dangling supporting_claim in decision {did}: {cid}")
        for cid in d.get("conflicting_claims") or []:
            if cid not in claim_ids:
                errors.append(f"Dangling conflicting_claim in decision {did}: {cid}")
        if d.get("supersedes") and d["supersedes"] not in decision_ids:
            errors.append(f"Dangling supersedes in decision {did}: {d['supersedes']}")

    for q in st.searches:
        qid = q.get("id")
        for tid in q.get("target_ids") or []:
            if tid not in people_ids and tid not in family_ids:
                errors.append(f"Dangling target_id in search {qid}: {tid}")
            elif tid in living_ids:
                errors.append(f"Search {qid} targets living person {tid} (living-person research forbidden)")
        if q.get("outcome") in ("blocked", "incomplete"):
            rc = q.get("resume_cursor")
            if not isinstance(rc, str) or not rc.strip():
                errors.append(f"Search {qid} with outcome={q['outcome']!r} is missing non-empty resume_cursor")

    for a in st.associates:
        aid = a.get("id")
        for pid in a.get("person_ids") or []:
            if pid not in people_ids:
                errors.append(f"Dangling person_id in associate {aid}: {pid}")
        for sid in a.get("source_ids") or []:
            if sid not in source_ids:
                errors.append(f"Dangling source_id in associate {aid}: {sid}")

    # 5. Broken relative markdown links in profiles/*.md (and reports/profiles/*.md)
    profile_mds = _collect_profile_markdowns(st)
    for md in profile_mds:
        try:
            text = md.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"Unreadable profile {md.relative_to(st.root)}: {exc}")
            continue
        for target in MD_LINK_RE.findall(text):
            if target.startswith(("http://", "https://", "mailto:", "#", "file://")):
                continue
            rel = target.split("#")[0].strip()
            if not rel:
                continue
            resolved = (md.parent / rel).resolve()
            if not resolved.exists() or not resolved.is_relative_to(st.root):
                errors.append(f"Broken or escaped relative link in {md.relative_to(st.root)}: {target}")

    return errors, referenced_files


def _collect_profile_markdowns(st: store_mod.GenealogyStore) -> list[Path]:
    found: dict[Path, Path] = {}
    for base in (st.root / "profiles", st.root / "reports" / "profiles"):
        if base.exists():
            for md in sorted(base.rglob("*.md")):
                if md.is_file():
                    found[md.resolve()] = md
    for p in st.people.values():
        pp = p.get("profile_path")
        if pp:
            ok, _, cand = schema.validate_project_relpath(
                st.root, pp, allowed_roots=("profiles", "reports/profiles"), check_exists=True
            )
            if ok and cand is not None and cand.suffix.lower() == ".md":
                found[cand] = cand
    return sorted(found.values())


def _find_orphaned_source_files(st: store_mod.GenealogyStore, referenced_files: set[Path]) -> list[str]:
    orphans: list[str] = []
    for folder_name in ("sources", "evidence"):
        folder = st.root / folder_name
        if not folder.exists():
            continue
        for f in sorted(folder.rglob("*")):
            if f.is_file() and f.name != ".DS_Store" and f.resolve() not in referenced_files:
                orphans.append(str(f.relative_to(st.root)))
    return orphans


def _analyze_people_and_census(
    st: store_mod.GenealogyStore,
    current_year: int,
) -> dict[str, Any]:
    sours_meta: dict[str, dict[str, Any]] = {}
    for sid, s in st.sources.items():
        has_local = bool(s.get("files"))
        src_class = s.get("source_class", "unknown")
        is_compiled = (src_class == "authored") or (
            src_class not in ("original", "derivative")
            and not has_local
            and bool(COMPILED_TREE_RE.search(s.get("title") or ""))
        )
        sours_meta[sid] = {
            "title": s.get("title") or "",
            "source_class": src_class,
            "has_local": has_local,
            "is_compiled": is_compiled,
            "census_years": _source_census_years(s),
        }

    chronology_issues: list[str] = []
    under_sourced: list[dict[str, Any]] = []
    compiled_only: list[dict[str, Any]] = []
    census_gaps: list[dict[str, Any]] = []
    census_family_only: list[dict[str, Any]] = []

    active_people = {pid: p for pid, p in st.people.items() if not p.get("merged_into")}

    indis: dict[str, dict[str, Any]] = {}
    for pid, p in sorted(active_people.items()):
        name = (p.get("name") or {}).get("full", "(unnamed)")
        living = schema.is_person_living(p, current_year)
        events = p.get("events") or []
        birt_y, birt_m = schema.earliest_birth_year_month(p)
        deat_y, deat_m = schema.earliest_death_year_month(p)
        has_deat = schema.has_death_event(p)

        direct_sours = set(p.get("source_ids") or [])
        for ev in events:
            direct_sours.update(ev.get("source_ids") or [])

        places = " | ".join(ev["place"] for ev in events if ev.get("place"))
        indis[pid] = {
            "name": name,
            "living": living,
            "birt": birt_y,
            "birt_m": birt_m,
            "deat": deat_y,
            "deat_m": deat_m,
            "events": events,
            "sours": sorted(direct_sours),
            "places": places,
            "has_deat_tag": has_deat,
        }

    fam_sours_by_indi: dict[str, set[str]] = {pid: set() for pid in indis}
    fam_cites_by_indi: dict[str, set[tuple[str, str]]] = {pid: set() for pid in indis}
    marr_years_by_indi: dict[str, list[int]] = {pid: [] for pid in indis}

    for fid, fam in sorted(st.families.items()):
        fsours = set(fam.get("source_ids") or [])
        for ev in fam.get("events") or []:
            fsours.update(ev.get("source_ids") or [])

        husbs: list[str] = []
        wives: list[str] = []
        all_partners: list[str] = []
        for pt in fam.get("partners") or []:
            ppid = pt.get("person_id")
            if ppid not in indis:
                continue
            all_partners.append(ppid)
            role = pt.get("role")
            if role == "husband":
                husbs.append(ppid)
            elif role == "wife":
                wives.append(ppid)
            elif st.people[ppid].get("sex") == "M":
                husbs.append(ppid)
            elif st.people[ppid].get("sex") == "F":
                wives.append(ppid)

        chils = [c.get("person_id") for c in (fam.get("children") or []) if c.get("person_id") in indis]
        for member in all_partners + chils:
            fam_sours_by_indi[member].update(fsours)
            fam_cites_by_indi[member].update((fid, s) for s in fsours)

        for p_label, parent_list, min_age, max_age in (
            ("father", husbs, 14, 75),
            ("mother", wives, 14, 52),
        ):
            for p_id in parent_list:
                pb = indis[p_id]["birt"]
                if pb is None:
                    continue
                for c_id in chils:
                    cb = indis[c_id]["birt"]
                    if cb is None:
                        continue
                    age = cb - pb
                    if age < min_age or age > max_age:
                        chronology_issues.append(
                            f"{c_id} {indis[c_id]['name']} (b. {cb}): "
                            f"{p_label} {p_id} {indis[p_id]['name']} (b. {pb}) was age {age}"
                        )

        for ev in fam.get("events") or []:
            if ev.get("type") == "MARR":
                myrs = schema.event_years(ev)
                if not myrs:
                    continue
                my = min(myrs)
                for s_id in all_partners:
                    marr_years_by_indi[s_id].extend(myrs)
                    sb = indis[s_id]["birt"]
                    sd = indis[s_id]["deat"]
                    if sb is not None and my - sb < 14:
                        chronology_issues.append(
                            f"{fid} MARR {my}: {s_id} {indis[s_id]['name']} (b. {sb}) age {my - sb}"
                        )
                    if sd is not None and my > sd + 1:
                        chronology_issues.append(
                            f"{fid} MARR {my}: after {s_id} {indis[s_id]['name']} death ({sd})"
                        )

    for pid, p in sorted(indis.items()):
        all_s = sorted(set(p["sours"]) | fam_sours_by_indi[pid])
        birt_y, deat_y = p["birt"], p["deat"]

        if birt_y is not None and deat_y is not None:
            if deat_y < birt_y:
                chronology_issues.append(f"{pid} {p['name']}: death ({deat_y}) before birth ({birt_y})")
            elif deat_y - birt_y > 115:
                chronology_issues.append(
                    f"{pid} {p['name']}: lifespan {deat_y - birt_y} yrs ({birt_y}–{deat_y})"
                )

        for ev in p["events"]:
            etype = ev.get("type")
            if etype in ("BURI", "DEAT", "BIRT", "CHR", "BAPM"):
                continue
            eyrs = schema.event_years(ev)
            if not eyrs:
                continue
            ey = eyrs[0]
            if birt_y is not None and ey < birt_y - 2:
                chronology_issues.append(f"{pid} {p['name']}: {etype} {ey} before birth ({birt_y})")
            if deat_y is not None and ey > deat_y + 1:
                chronology_issues.append(f"{pid} {p['name']}: {etype} {ey} after death ({deat_y})")

        if p["living"]:
            continue

        if len(all_s) < 2:
            under_sourced.append(
                {
                    "person_id": pid,
                    "name": p["name"],
                    "source_count": len(all_s),
                    "source_ids": all_s,
                }
            )

        if all_s and all(sours_meta.get(s, {}).get("is_compiled", False) for s in all_s):
            compiled_only.append(
                {
                    "person_id": pid,
                    "name": p["name"],
                    "source_ids": all_s,
                }
            )

        known_years = [y for ev in p["events"] for y in schema.event_years(ev)] + marr_years_by_indi[pid]
        span_start = birt_y if birt_y is not None else (min(known_years) if known_years else None)
        span_end = deat_y if deat_y is not None else (max(known_years) if known_years else None)
        maybe_living = not p["has_deat_tag"] and (birt_y is not None) and (current_year - birt_y < 110)

        if span_start is not None and span_end is not None and not maybe_living and US_PLACE_RE.search(p["places"]):
            immi_years = [
                max(schema.event_years(ev))
                for ev in p["events"]
                if ev.get("type") in ("IMMI", "EMIG") and schema.event_years(ev)
            ]
            birt_places = " ".join(
                ev.get("place") or "" for ev in p["events"] if ev.get("type") == "BIRT" and ev.get("place")
            )
            non_us_birth = bool(birt_places and not US_PLACE_RE.search(birt_places))
            us_start = min(immi_years) if (non_us_birth and immi_years) else span_start

            covered_years: set[int] = set()
            for ev in p["events"]:
                etype = ev.get("type")
                eyrs = schema.event_years(ev)
                if etype == "CENS":
                    covered_years.update(eyrs)
                elif etype == "RESI":
                    cited = {
                        cy
                        for s in (ev.get("source_ids") or [])
                        for cy in sours_meta.get(s, {}).get("census_years", [])
                    }
                    covered_years.update(y for y in eyrs if y in cited)

            for s in p["sours"]:
                covered_years.update(sours_meta.get(s, {}).get("census_years", []))

            fam_years: dict[int, list[dict[str, str]]] = {}
            for fid, s in sorted(fam_cites_by_indi[pid]):
                for cy in set(sours_meta.get(s, {}).get("census_years", [])):
                    fam_years.setdefault(cy, []).append({"family_id": fid, "source_id": s})

            missing: list[int] = []
            family_only: dict[int, list[dict[str, str]]] = {}
            for cy, cm in US_CENSUS_MONTHS.items():
                if cy < us_start or cy > span_end or cy in covered_years:
                    continue
                if cy == birt_y and p["birt_m"] is not None and p["birt_m"] > cm:
                    continue
                if cy == deat_y and p["deat_m"] is not None and p["deat_m"] < cm:
                    continue
                if cy in fam_years:
                    family_only[cy] = fam_years[cy]
                else:
                    missing.append(cy)

            span = f"{birt_y or '?'}–{deat_y or '?'}"
            if birt_y is None:
                span += f", first record {span_start}"
            if deat_y is None:
                span += f", last record {span_end}"
            if non_us_birth and not immi_years:
                span += ", non-US birth"

            if missing:
                census_gaps.append(
                    {
                        "person_id": pid,
                        "name": p["name"],
                        "span": span,
                        "missing_years": missing,
                    }
                )
            if family_only:
                census_family_only.append(
                    {
                        "person_id": pid,
                        "name": p["name"],
                        "span": span,
                        "family_only_years": family_only,
                    }
                )

    return {
        "chronology_issues": chronology_issues,
        "under_sourced": under_sourced,
        "compiled_only": compiled_only,
        "census_gaps": census_gaps,
        "census_family_only": census_family_only,
    }


INVARIANT_CONFLICT_FIELD_RE = re.compile(
    r"^(?:(?:birth|death)_?(?:year|date)|(?:birth|death|burial)_?(?:place|location)|"
    r"sex|maiden_?name|father(?:_name|_birthplace)?|mother(?:_name|_maiden_?name|_birthplace)?)$"
)
PLACE_CONFLICT_FIELD_RE = re.compile(r"(?:place|location)$")


def _normalize_conflict_value(field: str, raw_val: str) -> str:
    norm = re.sub(r"\s+", " ", raw_val).strip().lower()
    if PLACE_CONFLICT_FIELD_RE.search(field):
        norm = re.sub(r"\bcounty\b", "co", norm)
        norm = re.sub(r"\bco\.", "co", norm)
        norm = re.sub(r",?\s*\b(?:u\.s\.a\.|usa|united states(?: of america)?)\b\.?$", "", norm)
        norm = re.sub(r"[.,;]+", " ", norm)
        norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def _analyze_claim_conflicts(st: store_mod.GenealogyStore) -> list[dict[str, Any]]:
    """Report people/fields with conflicting claim values across sources.

    Only invariant single-valued identity fields (birth/death year/date/place,
    burial place, sex, parents, maiden name) are compared across sources so
    time-varying assertions (age, occupation, residence, relationship_to_head)
    do not produce false conflicts.

    A conflict is marked `resolved: True` ONLY when an active (non-superseded),
    conclusive (`accept`/`reject`/`merge`/`split`, NOT `tentative`) decision covers
    competing claims from at least two distinct values!
    """
    grouped: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    for c in st.claims:
        pid = c.get("person_id")
        raw_field = (c.get("field") or "").strip().lower()
        norm_field = re.sub(r"[\s-]+", "_", raw_field)
        if not pid or not norm_field:
            continue
        if not INVARIANT_CONFLICT_FIELD_RE.match(norm_field):
            continue
        raw_val = str(c.get("value") or "").strip()
        norm_val = _normalize_conflict_value(norm_field, raw_val)
        grouped.setdefault((pid, norm_field), {}).setdefault(norm_val, []).append(
            {
                "claim_id": c.get("id"),
                "source_id": c.get("source_id"),
                "value": raw_val,
            }
        )

    superseded = {
        d["supersedes"]
        for d in st.decisions
        if isinstance(d, dict) and isinstance(d.get("supersedes"), str)
    }
    conclusive_decisions = [
        d
        for d in st.decisions
        if isinstance(d, dict)
        and d.get("id")
        and d["id"] not in superseded
        and d.get("ruling") in schema.CONCLUSIVE_RULINGS
    ]

    conflicts: list[dict[str, Any]] = []
    for (pid, field), val_map in sorted(grouped.items()):
        if len(val_map) <= 1:
            continue

        claim_to_val = {
            item["claim_id"]: norm_val
            for norm_val, items in val_map.items()
            for item in items
            if item.get("claim_id")
        }

        resolving_decisions: list[str] = []
        for d in conclusive_decisions:
            d_claims = set(d.get("supporting_claims") or []) | set(d.get("conflicting_claims") or [])
            covered_vals = {claim_to_val[cid] for cid in d_claims if cid in claim_to_val}
            if len(covered_vals) >= 2:
                resolving_decisions.append(d["id"])

        resolving_decisions = sorted(set(resolving_decisions))
        person_name = (st.people.get(pid, {}).get("name") or {}).get("full", "")
        conflicts.append(
            {
                "person_id": pid,
                "person_name": person_name,
                "field": field,
                "distinct_values": [
                    {
                        "value": items[0]["value"],
                        "claims": items,
                    }
                    for _, items in sorted(val_map.items())
                ],
                "decision_ids": resolving_decisions,
                "resolved": bool(resolving_decisions),
            }
        )

    for pid, p in sorted(st.people.items()):
        if p.get("merged_into"):
            continue
        for ev in p.get("events") or []:
            ev_conflicts = ev.get("conflicts") or []
            if ev_conflicts:
                conflicts.append(
                    {
                        "person_id": pid,
                        "person_name": (p.get("name") or {}).get("full", ""),
                        "field": f"event:{ev.get('type')}",
                        "distinct_values": [{"value": str(c), "claims": []} for c in ev_conflicts],
                        "decision_ids": [],
                        "resolved": False,
                    }
                )

    return conflicts


def _check_profile_drift(st: store_mod.GenealogyStore) -> list[dict[str, Any]]:
    """Flag profiles whose cited P-/F-/S-/C-/D- records changed after the profile mtime."""
    drift: list[dict[str, Any]] = []
    claims_by_id = {c["id"]: c for c in st.claims if isinstance(c, dict) and c.get("id")}
    decisions_by_id = {d["id"]: d for d in st.decisions if isinstance(d, dict) and d.get("id")}

    claims_path = st.data_dir / "claims.jsonl"
    decisions_path = st.data_dir / "decisions.jsonl"
    claims_file_mtime = claims_path.stat().st_mtime if claims_path.exists() else None
    decisions_file_mtime = decisions_path.stat().st_mtime if decisions_path.exists() else None

    for md in _collect_profile_markdowns(st):
        try:
            md_mtime = md.stat().st_mtime
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        cited_ids = sorted(set(CITED_ID_RE.findall(text)))
        stale_refs: list[dict[str, Any]] = []
        for cid in cited_ids:
            rec_mtime: float | None = None
            if cid.startswith("P-"):
                p = st.people_dir / f"{cid}.json"
                if p.exists():
                    rec_mtime = p.stat().st_mtime
            elif cid.startswith("F-"):
                p = st.families_dir / f"{cid}.json"
                if p.exists():
                    rec_mtime = p.stat().st_mtime
            elif cid.startswith("S-"):
                p = st.sources_dir / f"{cid}.json"
                if p.exists():
                    rec_mtime = p.stat().st_mtime
            elif cid.startswith("C-"):
                rec = claims_by_id.get(cid)
                rec_mtime = _parse_iso_epoch(rec.get("created_at") if rec else None) or claims_file_mtime
            elif cid.startswith("D-"):
                rec = decisions_by_id.get(cid)
                rec_mtime = _parse_iso_epoch(rec.get("decided_at") if rec else None) or decisions_file_mtime

            if rec_mtime is not None and rec_mtime > md_mtime + 1.0:
                stale_refs.append({"id": cid, "record_mtime": rec_mtime, "profile_mtime": md_mtime})

        if stale_refs:
            drift.append(
                {
                    "profile": str(md.relative_to(st.root)),
                    "stale_refs": stale_refs,
                }
            )
    return drift


def _analyze_searches(
    st: store_mod.GenealogyStore,
    installed_models: set[str],
) -> dict[str, Any]:
    reopenable: list[dict[str, Any]] = []
    blocked_or_incomplete: list[dict[str, Any]] = []
    search_warnings: list[str] = []

    has_handwriting_vlm = bool({"kurrent", "heritage"} & installed_models)

    for q in st.searches:
        qid = q.get("id")
        outcome = q.get("outcome")
        method = str(q.get("method") or "")
        reopen_if = (q.get("reopen_if") or "").lower()

        # Warn on fast_ocr / vlm_* negative searches lacking model_version, or fast_ocr outcome=none
        if outcome == "none" and method == "fast_ocr":
            search_warnings.append(
                f"{qid}: fast_ocr negative search (outcome='none') is not authoritative for handwriting"
            )
        if outcome == "none" and (method == "fast_ocr" or method.startswith("vlm_")):
            if not q.get("model_version"):
                search_warnings.append(
                    f"{qid}: {method} negative search (outcome='none') is missing model_version"
                )

        if outcome in ("none", "ocr_only"):
            reasons: list[str] = []
            if method == "fast_ocr" and has_handwriting_vlm:
                avail = sorted({"kurrent", "heritage"} & installed_models)
                reasons.append(f"searched with fast_ocr; local VLM(s) now installed: {', '.join(avail)}")
            elif outcome == "ocr_only" and method not in ("vlm_kurrent", "vlm_heritage") and has_handwriting_vlm:
                avail = sorted({"kurrent", "heritage"} & installed_models)
                reasons.append(f"ocr_only via {method}; upgradeable to {', '.join(avail)}")
            elif reopen_if:
                matched = sorted(m for m in installed_models if m in reopen_if)
                if matched:
                    reasons.append(f"reopen_if satisfied by installed model(s): {', '.join(matched)}")
            elif method in ("vlm_glm", "vlm_chandra") and q.get("model_version") and has_handwriting_vlm:
                avail = sorted({"kurrent", "heritage"} & installed_models)
                reasons.append(
                    f"searched with {method} ({q.get('model_version')}); specialized {', '.join(avail)} installed"
                )

            if reasons:
                reopenable.append(
                    {
                        "id": qid,
                        "target_ids": q.get("target_ids") or [],
                        "repository": q.get("repository"),
                        "collection": q.get("collection"),
                        "method": method,
                        "model_version": q.get("model_version"),
                        "outcome": outcome,
                        "reasons": reasons,
                    }
                )

        if outcome in ("blocked", "incomplete"):
            blocked_or_incomplete.append(
                {
                    "id": qid,
                    "target_ids": q.get("target_ids") or [],
                    "repository": q.get("repository"),
                    "host": q.get("host"),
                    "collection": q.get("collection"),
                    "outcome": outcome,
                    "resume_cursor": q.get("resume_cursor"),
                    "notes": q.get("notes"),
                }
            )

    with_cursor = sum(1 for item in blocked_or_incomplete if item.get("resume_cursor"))
    return {
        "installed_vlm_models": sorted(installed_models),
        "reopenable_negative_searches": reopenable,
        "blocked_or_incomplete": blocked_or_incomplete,
        "blocked_or_incomplete_count": len(blocked_or_incomplete),
        "with_resume_cursor_count": with_cursor,
        "warnings": search_warnings,
    }


def _format_markdown(report: dict[str, Any], strict_check: bool) -> str:
    counts = report["counts"]
    errors = report["integrity_errors"]
    if strict_check:
        if errors:
            lines = [f"audit: {len(errors)} integrity error(s):"]
            lines.extend(f"  - {e}" for e in errors)
            return "\n".join(lines)
        return (
            f"audit: OK ({counts['people']} people, {counts['families']} families, "
            f"{counts['sources']} sources; {len(report['orphaned_files'])} unreferenced source files, "
            f"{len(report['chronology_issues'])} chronology flags)"
        )

    lines: list[str] = [
        f"# Genealogy Audit: {report['title']} ({report['project']})",
        (
            f"{counts['people']} people ({counts['active_people']} active), "
            f"{counts['families']} families, {counts['sources']} sources, "
            f"{counts['claims']} claims, {counts['decisions']} decisions, "
            f"{counts['searches']} searches, {counts['associates']} associates"
        ),
        "",
        f"## Integrity errors ({len(errors)})",
    ]
    lines.extend(f"- {e}" for e in errors) if errors else lines.append("- None.")

    orphans = report["orphaned_files"]
    lines.extend(["", f"## Unreferenced files in sources/ ({len(orphans)})"])
    lines.extend(f"- {o}" for o in orphans) if orphans else lines.append("- None.")

    chron = report["chronology_issues"]
    lines.extend(["", f"## Chronology / plausibility flags ({len(chron)})"])
    lines.extend(f"- {c}" for c in chron) if chron else lines.append("- None.")

    conflicts = report["claim_conflicts"]
    lines.extend(["", f"## Claim conflict spread ({len(conflicts)})"])
    if conflicts:
        for cf in conflicts:
            vals = ", ".join(
                f"{dv['value']!r} ({'/'.join(c['source_id'] for c in dv['claims'] if c.get('source_id')) or 'event'})"
                for dv in cf["distinct_values"]
            )
            status = f"resolved by {', '.join(cf['decision_ids'])}" if cf["resolved"] else "unresolved"
            lines.append(f"- {cf['person_id']} {cf['person_name']} [{cf['field']}]: {vals} ({status})")
    else:
        lines.append("- None.")

    us = report["under_sourced"]
    lines.extend(["", f"## Deceased people with < 2 sources ({len(us)})"])
    if us:
        for item in us:
            slist = ", ".join(item["source_ids"]) or "none"
            lines.append(f"- {item['person_id']} {item['name']}: {item['source_count']} source(s) ({slist})")
    else:
        lines.append("- None.")

    co = report["compiled_only"]
    lines.extend(["", f"## Deceased people backed only by authored/compiled trees ({len(co)})"])
    if co:
        for item in co:
            lines.append(f"- {item['person_id']} {item['name']}: {', '.join(item['source_ids'])}")
    else:
        lines.append("- None.")

    cg = report["census_gaps"]
    lines.extend(["", f"## Missing U.S. census decades, 1850–1950 ({len(cg)} people)"])
    if cg:
        for item in cg:
            yrs = ", ".join(map(str, item["missing_years"]))
            lines.append(f"- {item['person_id']} {item['name']} ({item['span']}): {yrs}")
    else:
        lines.append("- None.")

    cfo = report["census_family_only"]
    lines.extend(
        [
            "",
            f"## U.S. census decades covered only through a family citation ({len(cfo)} people)",
        ]
    )
    if cfo:
        for item in cfo:
            cites = [
                f"{cy} ({', '.join(f'{c['family_id']} {c['source_id']}' for c in clist)})"
                for cy, clist in sorted(item["family_only_years"].items())
            ]
            lines.append(f"- {item['person_id']} {item['name']} ({item['span']}): {', '.join(cites)}")
    else:
        lines.append("- None.")

    tedges = report["weakest_link"]["tentative_edges"]
    lines.extend(["", f"## Weakest-link / tentative parent edges ({len(tedges)})"])
    if tedges:
        for e in tedges:
            dec = f" [{e['decision_id']}]" if e.get("decision_id") else ""
            lines.append(
                f"- {e['child_id']} {e['child_name']} -> {e['family_id']} "
                f"({e['confidence']}{dec}): {e['dependent_count']} upstream ancestor(s) depend on this link"
            )
    else:
        lines.append("- None.")

    comp = report["weakest_link"]["competing_parent_families"]
    if comp:
        lines.extend(["", f"## Competing accepted birth parent families ({len(comp)})"])
        for c in comp:
            lines.append(
                f"- {c['person_id']} {c['name']}: selected {c['selected_family_id']}, "
                f"competing {', '.join(c['competing_family_ids'])}"
            )

    drift = report["profile_drift"]
    lines.extend(["", f"## Profile drift ({len(drift)})"])
    if drift:
        for d in drift:
            ids = ", ".join(r["id"] for r in d["stale_refs"])
            lines.append(f"- {d['profile']}: cited record(s) modified after profile ({ids})")
    else:
        lines.append("- None.")

    sr = report["search_audit"]
    reopen = sr["reopenable_negative_searches"]
    lines.extend(["", f"## Reopenable negative / OCR-only searches ({len(reopen)})"])
    if reopen:
        for r in reopen:
            lines.append(
                f"- {r['id']} ({r['repository']} / {r['method']} -> {r['outcome']}): {'; '.join(r['reasons'])}"
            )
    else:
        lines.append("- None.")

    lines.extend(
        [
            "",
            f"## Blocked / incomplete searches ({sr['blocked_or_incomplete_count']} total, "
            f"{sr['with_resume_cursor_count']} with resume_cursor)",
        ]
    )
    if sr["blocked_or_incomplete"]:
        for b in sr["blocked_or_incomplete"]:
            cur = f" cursor={b['resume_cursor']!r}" if b.get("resume_cursor") else ""
            lines.append(f"- {b['id']} [{b['outcome']}] {b['repository']}{cur}")
    else:
        lines.append("- None.")

    if sr["warnings"]:
        lines.extend(["", f"## Search warnings ({len(sr['warnings'])})"])
        lines.extend(f"- {w}" for w in sr["warnings"])

    return "\n".join(lines) + "\n"


def run_audit(
    root: Path | str,
    strict_check: bool = False,
    current_year: int | None = None,
    installed_models: set[str] | None = None,
) -> tuple[int, dict[str, Any], str]:
    """Run integrity and genealogical quality audits on `<root>`.

    Returns `(exit_code, report_dict, markdown_report)`.
    """
    cy = current_year if current_year is not None else schema.get_current_year()
    st = store_mod.GenealogyStore(root, lenient=True)

    integrity_errors, referenced_files = _check_integrity(st, cy)
    orphaned_files = _find_orphaned_source_files(st, referenced_files)
    people_analysis = _analyze_people_and_census(st, cy)
    claim_conflicts = _analyze_claim_conflicts(st)
    lineage = schema.compute_ahnentafel_and_effective_confidence(st)
    profile_drift = _check_profile_drift(st)
    models = installed_models if installed_models is not None else detect_installed_vlm_models()
    search_audit = _analyze_searches(st, models)

    active_people_count = sum(1 for p in st.people.values() if not p.get("merged_into"))
    report: dict[str, Any] = {
        "project": st.meta.get("project", ""),
        "title": st.meta.get("title", ""),
        "current_year": cy,
        "counts": {
            "people": len(st.people),
            "active_people": active_people_count,
            "families": len(st.families),
            "sources": len(st.sources),
            "claims": len(st.claims),
            "decisions": len(st.decisions),
            "searches": len(st.searches),
            "associates": len(st.associates),
        },
        "integrity_errors": integrity_errors,
        "orphaned_files": orphaned_files,
        "chronology_issues": people_analysis["chronology_issues"],
        "claim_conflicts": claim_conflicts,
        "under_sourced": people_analysis["under_sourced"],
        "compiled_only": people_analysis["compiled_only"],
        "census_gaps": people_analysis["census_gaps"],
        "census_family_only": people_analysis["census_family_only"],
        "weakest_link": {
            "tentative_edges": lineage["tentative_edges"],
            "tentative_ancestors": lineage["tentative_ancestors"],
            "competing_parent_families": lineage["competing_parent_families"],
        },
        "profile_drift": profile_drift,
        "search_audit": search_audit,
    }

    markdown = _format_markdown(report, strict_check=strict_check)
    exit_code = 1 if integrity_errors else 0
    return exit_code, report, markdown
