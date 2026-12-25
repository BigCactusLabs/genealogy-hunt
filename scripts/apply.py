#!/usr/bin/env python3
"""Validated finding-packet applier with process locking, typed temp-ID resolution,
duplicate detection, bidirectional link preservation, safe merges, and staged atomic persistence.

Pure Python standard library only.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import schema
import store as store_mod


class DuplicatePersonError(ValueError):
    """Raised when a new person in a finding packet matches an existing person."""

    def __init__(self, message: str, duplicates: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.duplicates = duplicates


class DuplicatePacketError(ValueError):
    """Raised when an identical Finding Packet has already been applied to this project."""

    def __init__(self, message: str, sha256: str, previous: dict[str, Any]) -> None:
        super().__init__(message)
        self.sha256 = sha256
        self.previous = previous


def _packet_canonical_sha256(packet: dict[str, Any]) -> str:
    payload = json.dumps(packet, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _applied_packets_path(root_path: Path) -> Path:
    return root_path / ".gen" / "applied-packets.jsonl"


def _load_applied_packets(root_path: Path) -> dict[str, dict[str, Any]]:
    path = _applied_packets_path(root_path)
    if not path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict) and isinstance(rec.get("sha256"), str):
                out[rec["sha256"]] = rec
        except json.JSONDecodeError:
            continue
    return out


def _record_applied_packets(root_path: Path, entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    path = _applied_packets_path(root_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in entries:
            fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _norm_token(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _first_given(name_dict: dict[str, Any]) -> str:
    given = (name_dict.get("given") or "").strip()
    if not given:
        full = (name_dict.get("full") or "").strip()
        given = full.split()[0] if full else ""
    parts = given.split()
    return _norm_token(parts[0]) if parts else ""


def _surname_candidates(name_dict: dict[str, Any]) -> set[str]:
    cands: set[str] = set()
    for field in ("surname", "maiden"):
        val = _norm_token(name_dict.get(field))
        if val:
            cands.add(val)
    for var in name_dict.get("variants") or []:
        parts = str(var).strip().split()
        if parts:
            v = _norm_token(parts[-1])
            if v:
                cands.add(v)
    return cands


def _entry_birth_year(person: dict[str, Any]) -> int | None:
    by, _ = schema.earliest_birth_year_month(person)
    if by is not None:
        return by
    if isinstance(person.get("birth_year"), int):
        return person["birth_year"]
    return None


def _find_duplicate_matches(
    candidate: dict[str, Any],
    existing_people: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    cand_name = schema.normalize_name_parts(candidate.get("name"))
    cand_first = _first_given(cand_name)
    cand_surnames = _surname_candidates(cand_name)
    cand_full = _norm_token(cand_name.get("full"))
    cand_by = _entry_birth_year(candidate)

    matches: list[dict[str, Any]] = []
    for pid, existing in sorted(existing_people.items()):
        if existing.get("merged_into"):
            continue
        ex_name = schema.normalize_name_parts(existing.get("name"))
        ex_first = _first_given(ex_name)
        ex_surnames = _surname_candidates(ex_name)
        ex_full = _norm_token(ex_name.get("full"))
        ex_by = _entry_birth_year(existing)

        surname_overlap = bool(cand_surnames and ex_surnames and (cand_surnames & ex_surnames))
        given_match = bool(cand_first and ex_first and cand_first == ex_first)

        if not (surname_overlap and given_match):
            continue

        if cand_by is not None and ex_by is not None:
            if abs(cand_by - ex_by) <= 3:
                matches.append(
                    {
                        "existing_id": pid,
                        "existing_name": ex_name["full"],
                        "existing_birth_year": ex_by,
                        "reason": f"matching name and birth year ({cand_by} vs {ex_by}, within ±3)",
                    }
                )
        elif cand_full and cand_full == ex_full:
            matches.append(
                {
                    "existing_id": pid,
                    "existing_name": ex_name["full"],
                    "existing_birth_year": ex_by,
                    "reason": "exact normalized full name match (birth year missing on one or both)",
                }
            )
    return matches


def _resolve_typed(
    val: Any,
    expected_types: tuple[str, ...],
    temp_by_type: dict[str, dict[str, str]],
    all_temp_map: dict[str, str],
    field_ctx: str,
) -> Any:
    """Resolve a single ID or edge target against typed temporary-ID maps."""
    if val is None or not isinstance(val, str):
        return val

    if val.startswith("edge:") and "->" in val:
        if "edge" not in expected_types:
            raise ValueError(f"{field_ctx}: edge target {val!r} not allowed here")
        lhs, rhs = val[5:].split("->", 1)
        rlhs = _resolve_typed(lhs, ("person",), temp_by_type, all_temp_map, f"{field_ctx} (edge person)")
        rrhs = _resolve_typed(rhs, ("family",), temp_by_type, all_temp_map, f"{field_ctx} (edge family)")
        return f"edge:{rlhs}->{rrhs}"

    if val.startswith("$"):
        for t in expected_types:
            if t == "edge":
                continue
            if val in temp_by_type.get(t, {}):
                return temp_by_type[t][val]
        if val in all_temp_map:
            raise ValueError(
                f"{field_ctx}: temp ID {val!r} resolved to {all_temp_map[val]!r}, "
                f"which does not match expected type(s) {expected_types}"
            )
        raise ValueError(f"{field_ctx}: unresolved temporary ID reference {val!r}")

    return val


def _resolve_typed_list(
    values: list[Any] | None,
    expected_types: tuple[str, ...],
    temp_by_type: dict[str, dict[str, str]],
    all_temp_map: dict[str, str],
    field_ctx: str,
) -> list[str]:
    out: list[str] = []
    for v in values or []:
        rv = _resolve_typed(v, expected_types, temp_by_type, all_temp_map, field_ctx)
        if isinstance(rv, str) and rv not in out:
            out.append(rv)
    return out


def _resolve_event_conflicts(
    conflicts: list[Any] | None,
    temp_by_type: dict[str, dict[str, str]],
    all_temp_map: dict[str, str],
    field_ctx: str,
) -> list[Any]:
    out: list[Any] = []
    for item in conflicts or []:
        if isinstance(item, str):
            if item.startswith("$"):
                out.append(_resolve_typed(item, ("claim",), temp_by_type, all_temp_map, field_ctx))
            else:
                out.append(item)
        elif isinstance(item, dict):
            c_copy = copy.deepcopy(item)
            if isinstance(c_copy.get("claim_id"), str) and c_copy["claim_id"].startswith("$"):
                c_copy["claim_id"] = _resolve_typed(
                    c_copy["claim_id"], ("claim",), temp_by_type, all_temp_map, f"{field_ctx}.claim_id"
                )
            if isinstance(c_copy.get("source_id"), str) and c_copy["source_id"].startswith("$"):
                c_copy["source_id"] = _resolve_typed(
                    c_copy["source_id"], ("source",), temp_by_type, all_temp_map, f"{field_ctx}.source_id"
                )
            if isinstance(c_copy.get("claim_ids"), list):
                c_copy["claim_ids"] = _resolve_typed_list(
                    c_copy["claim_ids"], ("claim",), temp_by_type, all_temp_map, f"{field_ctx}.claim_ids"
                )
            out.append(c_copy)
        else:
            out.append(item)
    return out


def _infer_partner_role(person: dict[str, Any]) -> str:
    sex = person.get("sex")
    if sex == "M":
        return "husband"
    if sex == "F":
        return "wife"
    return "partner"


def _ensure_family_partner_link(
    store: store_mod.GenealogyStore,
    fid: str,
    pid: str,
    role: str | None = None,
) -> None:
    fam = store.families.get(fid)
    person = store.people.get(pid)
    if fam is None:
        raise ValueError(f"Referenced family does not exist: {fid}")
    if person is None:
        raise ValueError(f"Referenced person does not exist: {pid}")

    partners = fam.setdefault("partners", [])
    existing_pt = next((p for p in partners if p.get("person_id") == pid), None)
    if existing_pt is None:
        partners.append({"person_id": pid, "role": role or _infer_partner_role(person)})
    elif role is not None:
        existing_pt["role"] = role

    sfs = person.setdefault("spouse_families", [])
    if fid not in sfs:
        sfs.append(fid)


def _ensure_family_child_link(
    store: store_mod.GenealogyStore,
    fid: str,
    pid: str,
    pedigree: str | None = None,
    confidence: str | None = None,
    decision_id: str | None = None,
) -> None:
    """Maintain bidirectional family.children <-> person.parent_families links.

    Preserves existing `pedigree`/`confidence` when updating an existing edge without
    explicitly specifying them; brand-new edges default conservatively to `birth`/`candidate`
    if omitted.
    """
    fam = store.families.get(fid)
    person = store.people.get(pid)
    if fam is None:
        raise ValueError(f"Referenced family does not exist: {fid}")
    if person is None:
        raise ValueError(f"Referenced person does not exist: {pid}")

    children = fam.setdefault("children", [])
    existing_ch = next((c for c in children if c.get("person_id") == pid), None)
    pfs = person.setdefault("parent_families", [])
    existing_pf = next((pf for pf in pfs if pf.get("family_id") == fid), None)

    eff_pedigree = (
        pedigree
        if pedigree is not None
        else (
            (existing_pf.get("pedigree") if existing_pf else None)
            or (existing_ch.get("pedigree") if existing_ch else None)
            or "birth"
        )
    )
    eff_confidence = (
        confidence
        if confidence is not None
        else (
            (existing_pf.get("confidence") if existing_pf else None)
            or (existing_ch.get("confidence") if existing_ch else None)
            or "candidate"
        )
    )

    if existing_ch is None:
        children.append({"person_id": pid, "pedigree": eff_pedigree, "confidence": eff_confidence})
    else:
        existing_ch["pedigree"] = eff_pedigree
        existing_ch["confidence"] = eff_confidence

    if existing_pf is None:
        pfs.append(
            {
                "family_id": fid,
                "pedigree": eff_pedigree,
                "confidence": eff_confidence,
                "decision_id": decision_id,
            }
        )
    else:
        existing_pf["pedigree"] = eff_pedigree
        existing_pf["confidence"] = eff_confidence
        if decision_id is not None:
            existing_pf["decision_id"] = decision_id


def _collect_used_event_ids(store: store_mod.GenealogyStore) -> set[str]:
    used: set[str] = set()
    for p in store.people.values():
        for ev in p.get("events") or []:
            if isinstance(ev.get("id"), str) and ev["id"]:
                used.add(ev["id"])
    for f in store.families.values():
        for ev in f.get("events") or []:
            if isinstance(ev.get("id"), str) and ev["id"]:
                used.add(ev["id"])
    return used


def _normalize_event(
    ev: dict[str, Any],
    store: store_mod.GenealogyStore,
    temp_by_type: dict[str, dict[str, str]],
    all_temp_map: dict[str, str],
    used_event_ids: set[str],
    warnings: list[str],
    ctx: str,
    mint_event_id: bool = True,
) -> dict[str, Any]:
    out = copy.deepcopy(ev)
    raw_eid = out.get("id")
    if mint_event_id:
        if not raw_eid or raw_eid in used_event_ids or (isinstance(raw_eid, str) and raw_eid.startswith("$")):
            new_eid = store.next_id("E")
            if raw_eid and raw_eid in used_event_ids:
                warnings.append(f"{ctx}: remapped colliding event ID {raw_eid!r} -> {new_eid!r}")
            out["id"] = new_eid
        used_event_ids.add(out["id"])
    elif raw_eid:
        if raw_eid in used_event_ids or (isinstance(raw_eid, str) and raw_eid.startswith("$")):
            new_eid = store.next_id("E")
            warnings.append(f"{ctx}: remapped colliding family event ID {raw_eid!r} -> {new_eid!r}")
            out["id"] = new_eid
        used_event_ids.add(out["id"])

    y, m = schema.extract_year_month(out.get("date"), out.get("year"), out.get("month"))
    if out.get("year") is None and y is not None:
        out["year"] = y
    if out.get("month") is None and m is not None:
        out["month"] = m
    out["source_ids"] = _resolve_typed_list(
        out.get("source_ids"), ("source",), temp_by_type, all_temp_map, f"{ctx}.source_ids"
    )
    if "claim_ids" in out or mint_event_id:
        out["claim_ids"] = _resolve_typed_list(
            out.get("claim_ids"), ("claim",), temp_by_type, all_temp_map, f"{ctx}.claim_ids"
        )
    if "conflicts" in out or mint_event_id:
        out["conflicts"] = _resolve_event_conflicts(
            out.get("conflicts"), temp_by_type, all_temp_map, f"{ctx}.conflicts"
        )
    out.setdefault("notes", None)
    return out


def _apply_merge(
    store: store_mod.GenealogyStore,
    from_id: str,
    into_id: str,
    rationale: str,
    decided_by: str = "lead",
    supporting_claims: list[str] | None = None,
    current_year: int | None = None,
) -> dict[str, Any]:
    if from_id == into_id:
        raise ValueError(f"Cannot merge person into self: {from_id}")
    if from_id not in store.people:
        raise ValueError(f"Merge source person not found: {from_id}")
    if into_id not in store.people:
        raise ValueError(f"Merge target person not found: {into_id}")

    src_p = store.people[from_id]
    dst_p = store.people[into_id]
    if src_p.get("merged_into"):
        raise ValueError(f"Person {from_id} is already merged into {src_p['merged_into']}")
    if dst_p.get("merged_into"):
        raise ValueError(f"Merge target {into_id} is itself merged into {dst_p['merged_into']}")

    # Cycle safety check before setting merged_into
    _, dst_chain, has_cyc = schema.resolve_merged_person(store.people, into_id)
    if has_cyc or from_id in dst_chain:
        raise ValueError(f"Merge {from_id} -> {into_id} would create a merge cycle")

    # Reject merging a known-living person with a person who has DEAT/BURI events
    src_known_living = src_p.get("living") is True or src_p.get("status") == "living"
    dst_known_living = dst_p.get("living") is True or dst_p.get("status") == "living"
    src_has_death = schema.has_death_event(src_p)
    dst_has_death = schema.has_death_event(dst_p)
    if (src_known_living and dst_has_death) or (dst_known_living and src_has_death):
        raise ValueError(
            f"Cannot merge living person with a person who has DEAT/BURI events ({from_id} -> {into_id}); "
            "adjudicate death/living status explicitly first."
        )

    cy = current_year if current_year is not None else schema.get_current_year()
    either_living = schema.is_person_living(src_p, cy) or schema.is_person_living(dst_p, cy)

    src_p["merged_into"] = into_id

    if either_living:
        dst_p["living"] = True

    dst_legacy = dst_p.setdefault("legacy_ids", [])
    for lid in [from_id] + list(src_p.get("legacy_ids") or []):
        if lid not in dst_legacy:
            dst_legacy.append(lid)

    dst_sources = dst_p.setdefault("source_ids", [])
    for sid in src_p.get("source_ids") or []:
        if sid not in dst_sources:
            dst_sources.append(sid)

    dst_notes = dst_p.setdefault("notes", [])
    for note in src_p.get("notes") or []:
        if note not in dst_notes:
            dst_notes.append(note)

    dst_events = dst_p.setdefault("events", [])
    existing_by_key: dict[tuple[Any, ...], dict[str, Any]] = {
        (ev.get("type"), ev.get("subtype"), ev.get("date"), ev.get("year"), ev.get("place")): ev
        for ev in dst_events
    }
    for ev in src_p.get("events") or []:
        key = (ev.get("type"), ev.get("subtype"), ev.get("date"), ev.get("year"), ev.get("place"))
        target_ev = existing_by_key.get(key)
        if target_ev is None or (
            ev.get("description")
            and target_ev.get("description")
            and ev.get("description") != target_ev.get("description")
        ):
            ev_copy = copy.deepcopy(ev)
            dst_events.append(ev_copy)
            existing_by_key.setdefault(key, ev_copy)
        else:
            # Merge citations, claims, conflicts, description, and notes so zero evidence is lost
            for sid in ev.get("source_ids") or []:
                if sid not in target_ev.setdefault("source_ids", []):
                    target_ev["source_ids"].append(sid)
            for cid in ev.get("claim_ids") or []:
                if cid not in target_ev.setdefault("claim_ids", []):
                    target_ev["claim_ids"].append(cid)
            for conf_item in ev.get("conflicts") or []:
                if conf_item not in target_ev.setdefault("conflicts", []):
                    target_ev["conflicts"].append(copy.deepcopy(conf_item))
            if ev.get("description") and not target_ev.get("description"):
                target_ev["description"] = ev["description"]
            if ev.get("notes"):
                cur_notes = target_ev.get("notes") or ""
                if ev["notes"] not in cur_notes:
                    target_ev["notes"] = f"{cur_notes}\n{ev['notes']}".strip() if cur_notes else ev["notes"]

    # Clear events on merged source stub so event IDs are never duplicated across stub and survivor
    src_p["events"] = []

    # Rewrite family references
    for fid, fam in store.families.items():
        new_partners: list[dict[str, Any]] = []
        seen_partners: set[str] = set()
        for partner in fam.get("partners") or []:
            pid = into_id if partner.get("person_id") == from_id else partner.get("person_id")
            if pid and pid not in seen_partners:
                seen_partners.add(pid)
                entry = dict(partner)
                entry["person_id"] = pid
                new_partners.append(entry)
        fam["partners"] = new_partners
        if into_id in seen_partners and fid not in dst_p.setdefault("spouse_families", []):
            dst_p["spouse_families"].append(fid)

        new_children: list[dict[str, Any]] = []
        seen_children: set[str] = set()
        for child in fam.get("children") or []:
            pid = into_id if child.get("person_id") == from_id else child.get("person_id")
            if pid and pid not in seen_children:
                seen_children.add(pid)
                entry = dict(child)
                entry["person_id"] = pid
                new_children.append(entry)
                if pid == into_id:
                    _ensure_family_child_link(
                        store,
                        fid,
                        into_id,
                        pedigree=entry.get("pedigree"),
                        confidence=entry.get("confidence"),
                    )
        fam["children"] = new_children

    for spf in src_p.get("parent_families") or []:
        fid = spf.get("family_id")
        if not fid:
            continue
        existing = next((pf for pf in dst_p.get("parent_families") or [] if pf.get("family_id") == fid), None)
        if existing is not None and existing.get("decision_id") is None and spf.get("decision_id"):
            existing["decision_id"] = spf["decision_id"]

    src_p["parent_families"] = []
    src_p["spouse_families"] = []

    for c in store.claims:
        if c.get("person_id") == from_id:
            c["person_id"] = into_id

    for d in store.decisions:
        tgt = d.get("target")
        if tgt == from_id:
            d["target"] = into_id
        elif isinstance(tgt, str) and tgt.startswith(f"edge:{from_id}->"):
            d["target"] = tgt.replace(f"edge:{from_id}->", f"edge:{into_id}->", 1)

    for q in store.searches:
        tids = q.get("target_ids") or []
        if from_id in tids:
            q["target_ids"] = list(dict.fromkeys(into_id if t == from_id else t for t in tids))

    for a in store.associates:
        pids = a.get("person_ids") or []
        if from_id in pids:
            a["person_ids"] = list(dict.fromkeys(into_id if p == from_id else p for p in pids))

    for s in store.sources.values():
        for fe in s.get("files") or []:
            pids = fe.get("person_ids") or []
            if from_id in pids:
                fe["person_ids"] = list(dict.fromkeys(into_id if p == from_id else p for p in pids))

    if store.meta.get("proband_id") == from_id:
        store.meta["proband_id"] = into_id

    decision = {
        "id": store.next_id("D"),
        "target": into_id,
        "ruling": "merge",
        "confidence": "confirmed",
        "supporting_claims": list(supporting_claims or []),
        "conflicting_claims": [],
        "supersedes": None,
        "rationale": f"Merged {from_id} into {into_id}: {rationale}",
        "decided_by": decided_by if decided_by in schema.DECIDED_BY_VALUES else "lead",
        "decided_at": schema.utc_now_iso(),
    }
    store.decisions.append(decision)
    return {
        "from_id": from_id,
        "into_id": into_id,
        "decision_id": decision["id"],
    }


def _validate_proposed_store(store: store_mod.GenealogyStore, current_year: int) -> list[str]:
    """Run complete schema, living-rule, merge-cycle, path-containment, and
    referential-integrity validation on the proposed in-memory store BEFORE saving."""
    errs: list[str] = []
    errs.extend(schema.validate_meta(store.meta))

    people_ids = set(store.people.keys())
    family_ids = set(store.families.keys())
    source_ids = set(store.sources.keys())
    claim_ids = {c.get("id") for c in store.claims if c.get("id")}
    decision_ids = {d.get("id") for d in store.decisions if d.get("id")}

    for cyc in schema.find_merge_cycles(store.people):
        errs.append(f"Merge cycle detected: {' -> '.join(cyc)}")

    if store.meta.get("proband_id") not in people_ids:
        errs.append(f"Dangling meta.proband_id: {store.meta.get('proband_id')!r}")

    seen_event_ids: set[str] = set()

    for pid, p in sorted(store.people.items()):
        errs.extend(schema.validate_person(p, allow_temp=False))
        if not p.get("merged_into") and schema.is_person_living(p, current_year) and p.get("living") is not True:
            errs.append(f"Living privacy rule violation on {pid}: must set living=true")
        if p.get("merged_into") and p["merged_into"] not in people_ids:
            errs.append(f"Dangling merged_into on {pid}: {p['merged_into']}")
        for sid in p.get("source_ids") or []:
            if sid not in source_ids:
                errs.append(f"Dangling source_id on {pid}: {sid}")
        for ev in p.get("events") or []:
            eid = ev.get("id")
            if eid:
                if eid in seen_event_ids:
                    errs.append(f"Duplicate event ID {eid!r} on {pid}")
                seen_event_ids.add(eid)
            for sid in ev.get("source_ids") or []:
                if sid not in source_ids:
                    errs.append(f"Dangling event source_id on {pid}: {sid}")
            for cid in ev.get("claim_ids") or []:
                if cid not in claim_ids:
                    errs.append(f"Dangling event claim_id on {pid}: {cid}")
            for conf_item in ev.get("conflicts") or []:
                if isinstance(conf_item, str) and schema.CLAIM_ID_RE.match(conf_item):
                    if conf_item not in claim_ids:
                        errs.append(f"Dangling event conflict claim_id on {pid}: {conf_item}")
                elif isinstance(conf_item, dict):
                    ccid = conf_item.get("claim_id")
                    if isinstance(ccid, str) and schema.CLAIM_ID_RE.match(ccid) and ccid not in claim_ids:
                        errs.append(f"Dangling event conflict claim_id on {pid}: {ccid}")
        for pf in p.get("parent_families") or []:
            fid = pf.get("family_id")
            if fid not in family_ids:
                errs.append(f"Dangling parent_families ref on {pid}: {fid}")
            else:
                fc = next((c for c in (store.families[fid].get("children") or []) if c.get("person_id") == pid), None)
                if fc is None:
                    errs.append(f"Asymmetric parent_families/children link: {pid} -> {fid}")
                elif fc.get("pedigree") != pf.get("pedigree") or fc.get("confidence") != pf.get("confidence"):
                    errs.append(f"Reciprocal parent/child mismatch between {pid} and {fid}")
            if pf.get("decision_id") and pf["decision_id"] not in decision_ids:
                errs.append(f"Dangling decision_id on {pid}.parent_families: {pf['decision_id']}")
        for fid in p.get("spouse_families") or []:
            if fid not in family_ids:
                errs.append(f"Dangling spouse_families ref on {pid}: {fid}")
            elif not any(pt.get("person_id") == pid for pt in (store.families[fid].get("partners") or [])):
                errs.append(f"Asymmetric spouse_families/partners link: {pid} -> {fid}")

    for fid, f in sorted(store.families.items()):
        errs.extend(schema.validate_family(f, allow_temp=False))
        for pt in f.get("partners") or []:
            ppid = pt.get("person_id")
            if ppid not in people_ids:
                errs.append(f"Dangling partner on {fid}: {ppid}")
        for ch in f.get("children") or []:
            cpid = ch.get("person_id")
            if cpid not in people_ids:
                errs.append(f"Dangling child on {fid}: {cpid}")
        for sid in f.get("source_ids") or []:
            if sid not in source_ids:
                errs.append(f"Dangling source_id on {fid}: {sid}")
        for ev in f.get("events") or []:
            eid = ev.get("id")
            if eid:
                if eid in seen_event_ids:
                    errs.append(f"Duplicate event ID {eid!r} on {fid}")
                seen_event_ids.add(eid)
            for sid in ev.get("source_ids") or []:
                if sid not in source_ids:
                    errs.append(f"Dangling family event source_id on {fid}: {sid}")
            for cid in ev.get("claim_ids") or []:
                if cid not in claim_ids:
                    errs.append(f"Dangling family event claim_id on {fid}: {cid}")

    for sid, s in sorted(store.sources.items()):
        errs.extend(schema.validate_source(s, allow_temp=False))
        for fe in s.get("files") or []:
            ok, perr, _ = schema.validate_project_relpath(
                store.root, fe.get("path"), allowed_roots=("sources", "evidence"), check_exists=True
            )
            if not ok:
                errs.append(f"Invalid file path in {sid}: {perr}")
            for pid in fe.get("person_ids") or []:
                if pid not in people_ids:
                    errs.append(f"Dangling person_id in {sid}.files: {pid}")

    for c in store.claims:
        errs.extend(schema.validate_claim(c, allow_temp=False))
        if c.get("source_id") not in source_ids:
            errs.append(f"Dangling source_id in claim {c.get('id')}: {c.get('source_id')}")
        if c.get("person_id") and c["person_id"] not in people_ids:
            errs.append(f"Dangling person_id in claim {c.get('id')}: {c.get('person_id')}")

    for d in store.decisions:
        errs.extend(schema.validate_decision(d, allow_temp=False))
        tgt = d.get("target")
        if isinstance(tgt, str):
            m = schema.EDGE_TARGET_RE.match(tgt)
            if m:
                if m.group(1) not in people_ids:
                    errs.append(f"Dangling edge person in decision {d.get('id')}: {m.group(1)}")
                if m.group(2) not in family_ids:
                    errs.append(f"Dangling edge family in decision {d.get('id')}: {m.group(2)}")
            elif schema.PERSON_ID_RE.match(tgt) and tgt not in people_ids:
                errs.append(f"Dangling person target in decision {d.get('id')}: {tgt}")
            elif schema.FAMILY_ID_RE.match(tgt) and tgt not in family_ids:
                errs.append(f"Dangling family target in decision {d.get('id')}: {tgt}")
        for cid in (d.get("supporting_claims") or []) + (d.get("conflicting_claims") or []):
            if cid not in claim_ids:
                errs.append(f"Dangling claim ref in decision {d.get('id')}: {cid}")
        if d.get("supersedes") and d["supersedes"] not in decision_ids:
            errs.append(f"Dangling supersedes ref in decision {d.get('id')}: {d['supersedes']}")

    privacy_ctx = schema.build_privacy_context(store, current_year)
    living_ids = privacy_ctx["living_ids"]
    search_ids = {q.get("id") for q in store.searches if q.get("id")}

    for q in store.searches:
        errs.extend(schema.validate_search(q, allow_temp=False))
        for tid in q.get("target_ids") or []:
            if tid not in people_ids and tid not in family_ids:
                errs.append(f"Dangling target_id in search {q.get('id')}: {tid}")
            elif tid in living_ids:
                errs.append(
                    f"Search {q.get('id')} targets living person {tid} (living-person research forbidden)"
                )
        for sup_id in q.get("supersedes") or []:
            if sup_id not in search_ids:
                errs.append(f"Dangling supersedes ref in search {q.get('id')}: {sup_id}")

    for a in store.associates:
        errs.extend(schema.validate_associate(a, allow_temp=False))
        for pid in a.get("person_ids") or []:
            if pid not in people_ids:
                errs.append(f"Dangling person_id in associate {a.get('id')}: {pid}")
        for sid in a.get("source_ids") or []:
            if sid not in source_ids:
                errs.append(f"Dangling source_id in associate {a.get('id')}: {sid}")

    return errs


def apply_packet(
    root: Path | str,
    packet_path: Path | str,
    dry_run: bool = False,
    force: bool = False,
    current_year: int | None = None,
) -> dict[str, Any]:
    """Validate and apply a worker finding packet atomically under an exclusive process lock."""
    res = apply_packets(
        root=root,
        packet_paths=[packet_path],
        dry_run=dry_run,
        force=force,
        current_year=current_year,
    )
    return res["packets"][0]


def apply_packets(
    root: Path | str,
    packet_paths: list[Path | str],
    dry_run: bool = False,
    force: bool = False,
    current_year: int | None = None,
) -> dict[str, Any]:
    """Validate and apply one or more Finding Packets in a single atomic transaction."""
    if not packet_paths:
        raise ValueError("No packet paths provided.")
    root_path = Path(root).resolve()
    loaded: list[tuple[Path, dict[str, Any], str]] = []
    for raw_p in packet_paths:
        pkt_path = Path(raw_p).expanduser().resolve()
        packet = json.loads(pkt_path.read_text(encoding="utf-8"))
        errors = schema.validate_packet(packet)
        if errors:
            raise ValueError(f"Invalid finding packet ({pkt_path.name}):\n  - " + "\n  - ".join(errors))
        loaded.append((pkt_path, packet, _packet_canonical_sha256(packet)))

    gen_dir = root_path / ".gen"
    gen_dir.mkdir(parents=True, exist_ok=True)
    lock_path = gen_dir / "apply.lock"

    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            return _apply_packets_locked(
                root_path=root_path,
                loaded=loaded,
                dry_run=dry_run,
                force=force,
                current_year=current_year,
            )
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def apply_packet_dict(
    root: Path | str,
    packet: dict[str, Any],
    *,
    label: str = "inline.packet.json",
    dry_run: bool = False,
    force: bool = False,
    current_year: int | None = None,
) -> dict[str, Any]:
    """Validate and apply an in-memory Finding Packet dict atomically."""
    root_path = Path(root).resolve()
    errors = schema.validate_packet(packet)
    if errors:
        raise ValueError(f"Invalid finding packet ({label}):\n  - " + "\n  - ".join(errors))
    gen_dir = root_path / ".gen"
    gen_dir.mkdir(parents=True, exist_ok=True)
    lock_path = gen_dir / "apply.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            res = _apply_packets_locked(
                root_path=root_path,
                loaded=[(root_path / label, packet, _packet_canonical_sha256(packet))],
                dry_run=dry_run,
                force=force,
                current_year=current_year,
            )
            return res["packets"][0]
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def record_decision(
    root: Path | str,
    *,
    target: str,
    ruling: str,
    confidence: str,
    rationale: str,
    supporting_claims: list[str] | None = None,
    conflicting_claims: list[str] | None = None,
    supersedes: str | None = None,
    pedigree: str | None = None,
    decided_by: str = "lead",
    sync_edge: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Record a lead/human adjudication decision and atomically sync reciprocal parent/child edges."""
    packet: dict[str, Any] = {
        "schema_version": schema.SCHEMA_VERSION,
        "worker_id": f"gen-decide-{decided_by}",
        "created_at": schema.utc_now_iso(),
        "new_sources": [],
        "new_people": [],
        "new_families": [],
        "person_updates": [],
        "claims": [],
        "decisions": [
            {
                "temp_id": "$d1",
                "target": target,
                "ruling": ruling,
                "confidence": confidence,
                "supporting_claims": list(supporting_claims or []),
                "conflicting_claims": list(conflicting_claims or []),
                "supersedes": supersedes,
                "rationale": rationale,
                "decided_by": decided_by,
            }
        ],
        "searches": [],
        "associates": [],
        "merges": [],
    }
    m = schema.EDGE_TARGET_RE.match(target)
    synced_edge: dict[str, Any] | None = None
    if m and sync_edge and ruling in ("accept", "tentative"):
        child_id, fam_id = m.group(1), m.group(2)
        pf_entry: dict[str, Any] = {
            "family_id": fam_id,
            "confidence": confidence,
            "decision_id": "$d1",
        }
        if pedigree:
            pf_entry["pedigree"] = pedigree
        packet["person_updates"].append(
            {
                "person_id": child_id,
                "update_parent_families": [pf_entry],
            }
        )
        synced_edge = {
            "person_id": child_id,
            "family_id": fam_id,
            "confidence": confidence,
            "pedigree": pedigree,
        }
    summary = apply_packet_dict(
        root,
        packet,
        label=f"decide-{target}.packet.json",
        dry_run=dry_run,
        force=True,
    )
    decision_id = summary["temp_map"]["$d1"]
    return {
        "dry_run": dry_run,
        "decision_id": decision_id,
        "target": target,
        "ruling": ruling,
        "confidence": confidence,
        "synced_edge": synced_edge,
        "updated_people": summary["updated_people"],
        "updated_families": summary["updated_families"],
        "totals": summary["totals"],
    }


def _apply_packets_locked(
    root_path: Path,
    loaded: list[tuple[Path, dict[str, Any], str]],
    dry_run: bool,
    force: bool,
    current_year: int | None,
) -> dict[str, Any]:
    cy = current_year if current_year is not None else schema.get_current_year()
    store = store_mod.GenealogyStore(root_path)
    already_applied = _load_applied_packets(root_path)
    batch_digests: set[str] = set()

    summaries: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []

    for pkt_path, packet, digest in loaded:
        warnings: list[str] = []
        if digest in already_applied or digest in batch_digests:
            prev = already_applied.get(digest) or {"packet": str(pkt_path.name), "applied_at": "same batch"}
            msg = (
                f"Packet {pkt_path.name} (sha256={digest[:12]}) was already applied "
                f"(previous={prev.get('packet')} at {prev.get('applied_at')}); "
                "pass --force only if you intentionally want to re-apply it."
            )
            if not dry_run and not force:
                raise DuplicatePacketError(msg, digest, prev)
            warnings.append(msg)
        batch_digests.add(digest)

        summary = _mutate_store_for_packet(
            store=store,
            packet=packet,
            dry_run=dry_run,
            force=force,
            cy=cy,
            warnings=warnings,
        )
        summary["packet"] = str(pkt_path)
        summary["sha256"] = digest
        summaries.append(summary)
        receipts.append(
            {
                "sha256": digest,
                "packet": pkt_path.name,
                "worker_id": packet.get("worker_id"),
                "applied_at": schema.utc_now_iso(),
                "minted": {k: len(v) for k, v in summary["minted"].items() if v},
            }
        )

    # Complete pre-save validation of the entire proposed store BEFORE writing anything
    store_errors = _validate_proposed_store(store, cy)
    if store_errors:
        raise ValueError(
            "Proposed store failed pre-save integrity validation:\n  - " + "\n  - ".join(store_errors)
        )

    # Stage SQLite index BEFORE writing files so any index/FK/duplicate-event failure aborts cleanly
    if not dry_run:
        staged_db = store_mod.stage_sqlite_index(store)
        try:
            store.save_all()
            os.replace(staged_db, root_path / ".gen" / "index.sqlite")
            _record_applied_packets(root_path, receipts)
        except Exception:
            staged_db.unlink(missing_ok=True)
            raise

    totals = {
        "people": len(store.people),
        "families": len(store.families),
        "sources": len(store.sources),
        "claims": len(store.claims),
        "decisions": len(store.decisions),
        "searches": len(store.searches),
        "associates": len(store.associates),
    }
    for s in summaries:
        s["totals"] = totals

    return {
        "dry_run": dry_run,
        "applied_count": len(summaries),
        "packets": summaries,
        "totals": totals,
    }


def _mutate_store_for_packet(
    *,
    store: store_mod.GenealogyStore,
    packet: dict[str, Any],
    dry_run: bool,
    force: bool,
    cy: int,
    warnings: list[str],
) -> dict[str, Any]:
    # 1. Duplicate-person check before minting any new person
    duplicate_blocks: list[dict[str, Any]] = []
    simulated_people = dict(store.people)
    for entry in packet.get("new_people") or []:
        matches = _find_duplicate_matches(entry, simulated_people)
        if matches:
            dup_info = {
                "temp_id": entry.get("temp_id"),
                "name": schema.normalize_name_parts(entry.get("name"))["full"],
                "matches": matches,
            }
            if force or entry.get("allow_duplicate") is True:
                warnings.append(
                    f"Allowed potential duplicate for {dup_info['temp_id']} ({dup_info['name']}): "
                    + ", ".join(m["existing_id"] for m in matches)
                )
            else:
                duplicate_blocks.append(dup_info)
        simulated_people[entry["temp_id"]] = entry

    if duplicate_blocks:
        lines = ["Potential duplicate person(s) detected (pass --force or set allow_duplicate=true to override):"]
        for d in duplicate_blocks:
            match_str = "; ".join(f"{m['existing_id']} ({m['existing_name']}: {m['reason']})" for m in d["matches"])
            lines.append(f"  - {d['temp_id']} {d['name']!r} matches {match_str}")
        raise DuplicatePersonError("\n".join(lines), duplicate_blocks)

    # 2. Mint real IDs into typed temp maps in deterministic order
    temp_by_type: dict[str, dict[str, str]] = {
        "source": {},
        "person": {},
        "family": {},
        "claim": {},
        "decision": {},
        "search": {},
        "associate": {},
    }
    temp_map: dict[str, str] = {}
    minted: dict[str, list[str]] = {
        "sources": [],
        "people": [],
        "families": [],
        "claims": [],
        "decisions": [],
        "searches": [],
        "associates": [],
    }

    for entry in packet.get("new_sources") or []:
        sid = store.next_id("S")
        temp_by_type["source"][entry["temp_id"]] = sid
        temp_map[entry["temp_id"]] = sid
        minted["sources"].append(sid)

    for entry in packet.get("new_people") or []:
        pid = store.next_id("P")
        temp_by_type["person"][entry["temp_id"]] = pid
        temp_map[entry["temp_id"]] = pid
        minted["people"].append(pid)

    for entry in packet.get("new_families") or []:
        fid = store.next_id("F")
        temp_by_type["family"][entry["temp_id"]] = fid
        temp_map[entry["temp_id"]] = fid
        minted["families"].append(fid)

    claim_ids: list[str] = []
    for entry in packet.get("claims") or []:
        cid = store.next_id("C")
        if entry.get("temp_id"):
            temp_by_type["claim"][entry["temp_id"]] = cid
            temp_map[entry["temp_id"]] = cid
        claim_ids.append(cid)
        minted["claims"].append(cid)

    decision_ids: list[str] = []
    for entry in packet.get("decisions") or []:
        did = store.next_id("D")
        if entry.get("temp_id"):
            temp_by_type["decision"][entry["temp_id"]] = did
            temp_map[entry["temp_id"]] = did
        decision_ids.append(did)
        minted["decisions"].append(did)

    search_ids: list[str] = []
    for entry in packet.get("searches") or []:
        qid = store.next_id("Q")
        if entry.get("temp_id"):
            temp_by_type["search"][entry["temp_id"]] = qid
            temp_map[entry["temp_id"]] = qid
        search_ids.append(qid)
        minted["searches"].append(qid)

    associate_ids: list[str] = []
    for entry in packet.get("associates") or []:
        aid = store.next_id("AS")
        if entry.get("temp_id"):
            temp_by_type["associate"][entry["temp_id"]] = aid
            temp_map[entry["temp_id"]] = aid
        associate_ids.append(aid)
        minted["associates"].append(aid)

    used_event_ids = _collect_used_event_ids(store)

    # 3. Insert new sources
    for entry in packet.get("new_sources") or []:
        sid = temp_by_type["source"][entry["temp_id"]]
        files_out: list[dict[str, Any]] = []
        for fe in entry.get("files") or []:
            fe_copy = copy.deepcopy(fe)
            fe_copy["person_ids"] = _resolve_typed_list(
                fe_copy.get("person_ids"), ("person",), temp_by_type, temp_map, f"{sid}.files.person_ids"
            )
            files_out.append(fe_copy)
        store.sources[sid] = {
            "id": sid,
            "legacy_ids": list(entry.get("legacy_ids") or []),
            "title": entry["title"],
            "source_class": entry["source_class"],
            "info_class": entry["info_class"],
            "read_method": entry["read_method"],
            "repository": entry.get("repository"),
            "url": entry.get("url"),
            "citation": entry.get("citation"),
            "census_year": entry.get("census_year"),
            "year": entry.get("year"),
            "mentions_living": entry["mentions_living"],
            "files": files_out,
            "notes": list(entry.get("notes") or []),
        }

    # 4. Insert new people
    pending_person_links: list[tuple[str, list[dict[str, Any]], list[str]]] = []
    for entry in packet.get("new_people") or []:
        pid = temp_by_type["person"][entry["temp_id"]]
        events = [
            _normalize_event(
                ev, store, temp_by_type, temp_map, used_event_ids, warnings, f"{pid}.events[{i}]", mint_event_id=True
            )
            for i, ev in enumerate(entry.get("events") or [])
        ]
        living = bool(entry["living"])
        if entry.get("status") == "living":
            living = True
        store.people[pid] = {
            "id": pid,
            "legacy_ids": list(entry.get("legacy_ids") or []),
            "ahnentafel": entry.get("ahnentafel"),
            "merged_into": None,
            "name": schema.normalize_name_parts(entry.get("name")),
            "sex": entry["sex"],
            "living": living,
            "status": entry["status"],
            "confidence": entry["confidence"],
            "events": events,
            "parent_families": [],
            "spouse_families": [],
            "source_ids": _resolve_typed_list(
                entry.get("source_ids"), ("source",), temp_by_type, temp_map, f"{pid}.source_ids"
            ),
            "warm_with": entry.get("warm_with"),
            "profile_path": entry.get("profile_path"),
            "legacy_summary": entry.get("legacy_summary"),
            "notes": list(entry.get("notes") or []),
        }
        if entry.get("parent_families") or entry.get("spouse_families"):
            pending_person_links.append(
                (pid, list(entry.get("parent_families") or []), list(entry.get("spouse_families") or []))
            )

    # 5. Insert new families and enforce bidirectional links
    for entry in packet.get("new_families") or []:
        fid = temp_by_type["family"][entry["temp_id"]]
        fam_events = [
            _normalize_event(
                ev, store, temp_by_type, temp_map, used_event_ids, warnings, f"{fid}.events[{i}]", mint_event_id=False
            )
            for i, ev in enumerate(entry.get("events") or [])
        ]
        store.families[fid] = {
            "id": fid,
            "legacy_ids": list(entry.get("legacy_ids") or []),
            "partners": [],
            "children": [],
            "events": fam_events,
            "source_ids": _resolve_typed_list(
                entry.get("source_ids"), ("source",), temp_by_type, temp_map, f"{fid}.source_ids"
            ),
            "notes": list(entry.get("notes") or []),
        }
        for partner in entry.get("partners") or []:
            ppid = _resolve_typed(
                partner["person_id"], ("person",), temp_by_type, temp_map, f"{fid}.partners.person_id"
            )
            _ensure_family_partner_link(store, fid, ppid, role=partner.get("role"))
        for child in entry.get("children") or []:
            cpid = _resolve_typed(
                child["person_id"], ("person",), temp_by_type, temp_map, f"{fid}.children.person_id"
            )
            _ensure_family_child_link(
                store,
                fid,
                cpid,
                pedigree=child.get("pedigree"),
                confidence=child.get("confidence"),
            )

    for pid, pfs, sfs in pending_person_links:
        for pf in pfs:
            fid = _resolve_typed(pf["family_id"], ("family",), temp_by_type, temp_map, f"{pid}.parent_families")
            did = _resolve_typed(
                pf.get("decision_id"), ("decision",), temp_by_type, temp_map, f"{pid}.parent_families.decision_id"
            )
            _ensure_family_child_link(
                store,
                fid,
                pid,
                pedigree=pf.get("pedigree"),
                confidence=pf.get("confidence"),
                decision_id=did,
            )
        for sf in sfs:
            fid = _resolve_typed(sf, ("family",), temp_by_type, temp_map, f"{pid}.spouse_families")
            _ensure_family_partner_link(store, fid, pid)

    # 6. Apply person_updates
    updated_people: list[str] = []
    for idx, upd in enumerate(packet.get("person_updates") or []):
        pid = _resolve_typed(
            upd["person_id"], ("person",), temp_by_type, temp_map, f"person_updates[{idx}].person_id"
        )
        if pid not in store.people:
            raise ValueError(f"person_updates target not found: {pid}")
        person = store.people[pid]

        for eidx, ev in enumerate(upd.get("add_events") or []):
            person.setdefault("events", []).append(
                _normalize_event(
                    ev,
                    store,
                    temp_by_type,
                    temp_map,
                    used_event_ids,
                    warnings,
                    f"person_updates[{idx}].add_events[{eidx}]",
                    mint_event_id=True,
                )
            )

        for sid in _resolve_typed_list(
            upd.get("add_source_ids"), ("source",), temp_by_type, temp_map, f"person_updates[{idx}].add_source_ids"
        ):
            if sid not in person.setdefault("source_ids", []):
                person["source_ids"].append(sid)

        for pf_key in ("add_parent_families", "update_parent_families"):
            for pf in upd.get(pf_key) or []:
                fid = _resolve_typed(
                    pf["family_id"], ("family",), temp_by_type, temp_map, f"person_updates[{idx}].{pf_key}"
                )
                did = _resolve_typed(
                    pf.get("decision_id"),
                    ("decision",),
                    temp_by_type,
                    temp_map,
                    f"person_updates[{idx}].{pf_key}.decision_id",
                )
                _ensure_family_child_link(
                    store,
                    fid,
                    pid,
                    pedigree=pf.get("pedigree"),
                    confidence=pf.get("confidence"),
                    decision_id=did,
                )

        for sf in upd.get("add_spouse_families") or []:
            fid = _resolve_typed(
                sf, ("family",), temp_by_type, temp_map, f"person_updates[{idx}].add_spouse_families"
            )
            _ensure_family_partner_link(store, fid, pid)

        for note in upd.get("add_notes") or []:
            if note not in person.setdefault("notes", []):
                person["notes"].append(note)

        scalar_map = {
            "set_warm_with": "warm_with",
            "set_status": "status",
            "set_confidence": "confidence",
            "set_living": "living",
            "set_sex": "sex",
            "set_profile_path": "profile_path",
            "set_legacy_summary": "legacy_summary",
        }
        for key, field in scalar_map.items():
            if key in upd:
                person[field] = upd[key]

        if "set_name" in upd or "update_name" in upd:
            patch = upd.get("set_name") or upd.get("update_name")
            if isinstance(patch, dict):
                merged_name = dict(person.get("name") or {})
                merged_name.update(patch)
                person["name"] = schema.normalize_name_parts(merged_name)
            elif isinstance(patch, str):
                person["name"] = schema.normalize_name_parts(patch)

        if pid not in updated_people:
            updated_people.append(pid)

    # 7. Apply optional family_updates
    updated_families: list[str] = []
    for idx, fupd in enumerate(packet.get("family_updates") or []):
        fid = _resolve_typed(
            fupd["family_id"], ("family",), temp_by_type, temp_map, f"family_updates[{idx}].family_id"
        )
        if fid not in store.families:
            raise ValueError(f"family_updates target not found: {fid}")
        fam = store.families[fid]
        for partner in fupd.get("add_partners") or []:
            ppid = _resolve_typed(
                partner["person_id"], ("person",), temp_by_type, temp_map, f"family_updates[{idx}].add_partners"
            )
            _ensure_family_partner_link(store, fid, ppid, role=partner.get("role"))
        for child in fupd.get("add_children") or []:
            cpid = _resolve_typed(
                child["person_id"], ("person",), temp_by_type, temp_map, f"family_updates[{idx}].add_children"
            )
            _ensure_family_child_link(
                store,
                fid,
                cpid,
                pedigree=child.get("pedigree"),
                confidence=child.get("confidence"),
            )
        for eidx, ev in enumerate(fupd.get("add_events") or []):
            fam.setdefault("events", []).append(
                _normalize_event(
                    ev,
                    store,
                    temp_by_type,
                    temp_map,
                    used_event_ids,
                    warnings,
                    f"family_updates[{idx}].add_events[{eidx}]",
                    mint_event_id=False,
                )
            )
        for sid in _resolve_typed_list(
            fupd.get("add_source_ids"), ("source",), temp_by_type, temp_map, f"family_updates[{idx}].add_source_ids"
        ):
            if sid not in fam.setdefault("source_ids", []):
                fam["source_ids"].append(sid)
        for note in fupd.get("add_notes") or []:
            if note not in fam.setdefault("notes", []):
                fam["notes"].append(note)
        if fid not in updated_families:
            updated_families.append(fid)

    now = schema.utc_now_iso()

    # 8. Append ledgers with typed resolution
    atomic_field_re = re.compile(
        r"^(?:(?:birth|death|burial)_?(?:place|location)|(?:birth|death)_?year|sex|father|mother)$"
    )
    compound_val_re = re.compile(r";|\b(?:estimated|from age|father\s+\w+|mother\s+\w+)\b", re.I)
    for entry, cid in zip(packet.get("claims") or [], claim_ids):
        norm_field = re.sub(r"[\s-]+", "_", str(entry["field"]).strip().lower())
        val_str = str(entry["value"]).strip()
        if atomic_field_re.match(norm_field) and (
            ";" in val_str or len(val_str) > 60 or compound_val_re.search(val_str)
        ):
            warnings.append(
                f"claim {cid} ({entry['field']}): keep single-value claim 'value' atomic "
                f"(got {val_str!r}); put verbatim wording in 'quote' and extra facts in separate claims to avoid false conflicts."
            )
        store.claims.append(
            {
                "id": cid,
                "source_id": _resolve_typed(
                    entry["source_id"], ("source",), temp_by_type, temp_map, f"claim {cid}.source_id"
                ),
                "persona_name": entry["persona_name"],
                "person_id": _resolve_typed(
                    entry.get("person_id"), ("person",), temp_by_type, temp_map, f"claim {cid}.person_id"
                ),
                "field": entry["field"],
                "value": str(entry["value"]),
                "quote": entry.get("quote"),
                "read_method": entry["read_method"],
                "model_version": entry.get("model_version"),
                "crop_path": entry.get("crop_path"),
                "created_at": entry.get("created_at") or now,
            }
        )

    for entry, did in zip(packet.get("decisions") or [], decision_ids):
        store.decisions.append(
            {
                "id": did,
                "target": _resolve_typed(
                    entry["target"], ("person", "family", "edge"), temp_by_type, temp_map, f"decision {did}.target"
                ),
                "ruling": entry["ruling"],
                "confidence": entry["confidence"],
                "supporting_claims": _resolve_typed_list(
                    entry.get("supporting_claims"),
                    ("claim",),
                    temp_by_type,
                    temp_map,
                    f"decision {did}.supporting_claims",
                ),
                "conflicting_claims": _resolve_typed_list(
                    entry.get("conflicting_claims"),
                    ("claim",),
                    temp_by_type,
                    temp_map,
                    f"decision {did}.conflicting_claims",
                ),
                "supersedes": _resolve_typed(
                    entry.get("supersedes"), ("decision",), temp_by_type, temp_map, f"decision {did}.supersedes"
                ),
                "rationale": entry["rationale"],
                "decided_by": entry.get("decided_by") or "lead",
                "decided_at": entry.get("decided_at") or now,
            }
        )

    for entry, qid in zip(packet.get("searches") or [], search_ids):
        sup_ids = _resolve_typed_list(
            entry.get("supersedes"),
            ("search",),
            temp_by_type,
            temp_map,
            f"search {qid}.supersedes",
        )
        search_rec: dict[str, Any] = {
            "id": qid,
            "target_ids": _resolve_typed_list(
                entry.get("target_ids"),
                ("person", "family"),
                temp_by_type,
                temp_map,
                f"search {qid}.target_ids",
            ),
            "repository": entry["repository"],
            "host": entry.get("host"),
            "collection": entry.get("collection"),
            "query": entry.get("query"),
            "method": entry["method"],
            "model_version": entry.get("model_version"),
            "coverage": entry.get("coverage"),
            "outcome": entry["outcome"],
            "resume_cursor": entry.get("resume_cursor"),
            "reopen_if": entry.get("reopen_if"),
            "notes": entry.get("notes"),
            "recorded_at": entry.get("recorded_at") or now,
        }
        if sup_ids:
            search_rec["supersedes"] = sup_ids
        store.searches.append(search_rec)

    for entry, aid in zip(packet.get("associates") or [], associate_ids):
        store.associates.append(
            {
                "id": aid,
                "associate_name": entry["associate_name"],
                "category": entry["category"],
                "event_context": entry.get("event_context"),
                "location": entry.get("location"),
                "person_ids": _resolve_typed_list(
                    entry.get("person_ids"), ("person",), temp_by_type, temp_map, f"associate {aid}.person_ids"
                ),
                "branch": entry.get("branch"),
                "relationship_status": entry.get("relationship_status"),
                "source_ids": _resolve_typed_list(
                    entry.get("source_ids"), ("source",), temp_by_type, temp_map, f"associate {aid}.source_ids"
                ),
                "mentions_living": entry.get("mentions_living", "unknown"),
            }
        )

    # 9. Apply merges
    applied_merges: list[dict[str, Any]] = []
    for merge in packet.get("merges") or []:
        from_id = _resolve_typed(merge["from_id"], ("person",), temp_by_type, temp_map, "merges.from_id")
        into_id = _resolve_typed(merge["into_id"], ("person",), temp_by_type, temp_map, "merges.into_id")
        res = _apply_merge(
            store,
            from_id=from_id,
            into_id=into_id,
            rationale=merge["rationale"],
            decided_by=merge.get("decided_by") or "lead",
            supporting_claims=_resolve_typed_list(
                merge.get("supporting_claims"), ("claim",), temp_by_type, temp_map, "merges.supporting_claims"
            ),
            current_year=cy,
        )
        applied_merges.append(res)
        minted["decisions"].append(res["decision_id"])

    # 10. Sync direct-line Ahnentafel numbers from proband (unified accepted-edge traversal)
    lineage = schema.compute_ahnentafel_and_effective_confidence(store)
    for pid, info in lineage["by_person"].items():
        if pid in store.people and not store.people[pid].get("merged_into"):
            store.people[pid]["ahnentafel"] = info["ahnentafel"]

    return {
        "dry_run": dry_run,
        "worker_id": packet.get("worker_id"),
        "temp_map": temp_map,
        "minted": minted,
        "updated_people": updated_people,
        "updated_families": updated_families,
        "merges": applied_merges,
        "warnings": warnings,
    }
