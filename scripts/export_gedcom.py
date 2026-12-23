#!/usr/bin/env python3
"""Deterministic pure-Python GEDCOM 7.0.18, GEDZip (.gdz), and GEDCOM 5.5.1 exporter
with airtight `--clean` physical redaction, post-render privacy verification,
and strict GEDCOM compliance.

Pure Python standard library only.
"""
from __future__ import annotations

import mimetypes
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import schema
import store as store_mod


class PrivacyError(RuntimeError):
    """Raised if a clean export fails post-render privacy verification (nothing written)."""


GED551_MAX_LINE = 240

MIME_OVERRIDES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/plain",
}

GED551_FORMAT_MAP = {
    ".bmp": "bmp",
    ".gif": "gif",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".ole": "ole",
    ".pcx": "pcx",
    ".tif": "tiff",
    ".tiff": "tiff",
    ".wav": "wav",
}

ASSOCIATE_ROLE_GED7 = {
    "neighbor": ("NGHBR", None),
    "witness": ("WITN", None),
    "informant": ("OTHER", "informant"),
    "burial_lot": ("OTHER", "burial_lot"),
    "military": ("OTHER", "military"),
    "community": ("OTHER", "community"),
    "other": ("OTHER", "other"),
}

PEDI_GED7 = {
    "birth": ("BIRTH", None),
    "adopted": ("ADOPTED", None),
    "foster": ("FOSTER", None),
    "step": ("OTHER", "step"),
}

DUAL_YEAR_FULL_RE = re.compile(
    r"^(?P<prefix>(?:ABT|BEF|AFT|EST|CAL)\s+)?"
    r"(?:(?P<day>\d{1,2})\s+)?"
    r"(?:(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+)?"
    r"(?P<y1>\d{4})/(?P<y2>\d{1,4})$",
    re.IGNORECASE,
)
DUAL_YEAR_INLINE_RE = re.compile(r"\b(\d{4})/(\d{1,4})\b")


def _xref(entity_id: str) -> str:
    return "@" + entity_id.replace("-", "") + "@"


def _sanitize_single_line(val: Any) -> str:
    """Replace CR/LF so no raw value can inject a physical GEDCOM record line."""
    text = str(val or "")
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _quay_value(src: dict[str, Any] | None) -> int:
    if not src:
        return 0
    sc = src.get("source_class", "unknown")
    ic = src.get("info_class", "indeterminate")
    if sc == "original" and ic == "primary":
        return 3
    if (sc == "original" and ic == "secondary") or (sc == "derivative" and ic == "primary"):
        return 2
    if sc in ("original", "derivative"):
        return 1
    return 0


def _mime_type(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext in MIME_OVERRIDES:
        return MIME_OVERRIDES[ext]
    guess, _ = mimetypes.guess_type(rel_path)
    return guess or "application/octet-stream"


def _ged551_form(rel_path: str) -> str | None:
    """Map extension strictly to valid GEDCOM 5.5.1 FORM tokens, or None if unsupported."""
    ext = Path(rel_path).suffix.lower()
    return GED551_FORMAT_MAP.get(ext)


def _gedcom_today() -> str:
    return datetime.now(timezone.utc).strftime("%d %b %Y").upper().lstrip("0")


def _escape_ged7_payload(text: str) -> str:
    if text.startswith("@"):
        return "@" + text
    return text


def _emit_single_ged7(lines: list[str], level: int, tag: str, value: Any) -> None:
    clean = _escape_ged7_payload(_sanitize_single_line(value))
    lines.append(f"{level} {tag} {clean}" if clean else f"{level} {tag}")


def _emit_text_ged7(lines: list[str], level: int, tag: str, text: str) -> None:
    """GEDCOM 7 forbids CONC. Only CONT is emitted for embedded newlines; line length is unlimited."""
    parts = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    first = _escape_ged7_payload(parts[0])
    lines.append(f"{level} {tag} {first}" if first else f"{level} {tag}")
    for cont in parts[1:]:
        esc = _escape_ged7_payload(cont)
        lines.append(f"{level + 1} CONT {esc}" if esc else f"{level + 1} CONT")


_MONTH_ABBR_MAP = {
    "jan": "JAN", "january": "JAN",
    "feb": "FEB", "february": "FEB",
    "mar": "MAR", "march": "MAR",
    "apr": "APR", "april": "APR",
    "may": "MAY",
    "jun": "JUN", "june": "JUN",
    "jul": "JUL", "july": "JUL",
    "aug": "AUG", "august": "AUG",
    "sep": "SEP", "sept": "SEP", "september": "SEP",
    "oct": "OCT", "october": "OCT",
    "nov": "NOV", "november": "NOV",
    "dec": "DEC", "december": "DEC",
}
_VALID_GED_DATE_RE = re.compile(
    r"^(?:(?:ABT|CAL|EST|BEF|AFT)\s+)?(?:(?:\d{1,2}\s+)?(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+)?\d{3,4}$"
    r"|^BET\s+(?:(?:\d{1,2}\s+)?(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+)?\d{3,4}"
    r"\s+AND\s+(?:(?:\d{1,2}\s+)?(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+)?\d{3,4}$"
    r"|^FROM\s+.*$|^TO\s+.*$"
)


def _normalize_ged_date(date_val: Any) -> tuple[str, str | None]:
    """Normalize legacy dual-year and prose dates into valid GEDCOM DATE + optional PHRASE."""
    raw = _sanitize_single_line(date_val)
    if not raw:
        return "", None

    def _gregorian_year(y1_s: str, y2_s: str) -> str:
        y1 = int(y1_s)
        if len(y2_s) == 4:
            return y2_s
        prefix_len = 4 - len(y2_s)
        cand = int(y1_s[:prefix_len] + y2_s)
        if cand < y1:
            cand += 10 ** len(y2_s)
        return str(cand)

    m = DUAL_YEAR_FULL_RE.match(raw)
    if m:
        greg = _gregorian_year(m.group("y1"), m.group("y2"))
        parts: list[str] = []
        if m.group("prefix"):
            parts.append(m.group("prefix").strip().upper())
        if m.group("day"):
            parts.append(m.group("day").lstrip("0") or "1")
        if m.group("mon"):
            parts.append(m.group("mon").upper())
        parts.append(greg)
        return " ".join(parts), raw

    if DUAL_YEAR_INLINE_RE.search(raw):
        converted = DUAL_YEAR_INLINE_RE.sub(lambda mm: _gregorian_year(mm.group(1), mm.group(2)), raw)
        return converted, raw

    # Already strict GEDCOM date?
    if _VALID_GED_DATE_RE.match(raw):
        return raw, None

    # Handle "1913 or 1914" / "October 1851 or 1852"
    m_or = re.match(
        r"^(?:(?:about|abt\.?|c\.|circa|probably|prob\.?)\s+)?(?:(?P<mon>[A-Za-z]+)\.?\s+)?(?P<y1>\d{4})\s+or\s+(?P<y2>\d{4})$",
        raw,
        re.I,
    )
    if m_or:
        mon = _MONTH_ABBR_MAP.get((m_or.group("mon") or "").lower())
        d1 = f"{mon} {m_or.group('y1')}" if mon else m_or.group("y1")
        return f"BET {d1} AND {m_or.group('y2')}", raw

    # Handle qualifiers + full/short month names: "before 1958", "by February 1784", "about 1825", "April 1866", "probably 1876"
    m_prose = re.match(
        r"^(?:(?P<qual>about|abt\.?|c\.|ca\.?|circa|probably|prob\.?|before|bef\.?|by|after|aft\.?)\s+)?"
        r"(?:(?P<day>\d{1,2})\s+)?"
        r"(?:(?P<mon>[A-Za-z]+)\.?\s+)?"
        r"(?P<yr>\d{4})s?$",
        raw,
        re.I,
    )
    if m_prose:
        q_raw = (m_prose.group("qual") or "").lower().rstrip(".")
        q_map = {
            "about": "ABT", "abt": "ABT", "c": "ABT", "ca": "ABT", "circa": "ABT",
            "probably": "ABT", "prob": "ABT",
            "before": "BEF", "bef": "BEF", "by": "BEF",
            "after": "AFT", "aft": "AFT",
        }
        q_ged = q_map.get(q_raw)
        mon_raw = (m_prose.group("mon") or "").lower().rstrip(".")
        mon_ged = _MONTH_ABBR_MAP.get(mon_raw) if mon_raw else None
        if not mon_raw or mon_ged:
            parts = []
            if q_ged:
                parts.append(q_ged)
            if m_prose.group("day") and mon_ged:
                parts.append(m_prose.group("day").lstrip("0") or "1")
            if mon_ged:
                parts.append(mon_ged)
            parts.append(m_prose.group("yr"))
            norm = " ".join(parts)
            return norm, (raw if norm != raw else None)

    # Fallback: extract first 4-digit year + preserve full raw phrase (e.g. "will 1820", "living 1798")
    yrs = re.findall(r"\b(\d{4})\b", raw)
    if yrs:
        return yrs[0], raw
    return "", raw


def _convert_ged7_date(date_val: Any) -> tuple[str, str | None]:
    return _normalize_ged_date(date_val)


def _emit_date_ged7(lines: list[str], level: int, ev: dict[str, Any]) -> None:
    if ev.get("date"):
        dstr, phrase = _convert_ged7_date(ev["date"])
        if dstr:
            _emit_single_ged7(lines, level, "DATE", dstr)
            if phrase:
                _emit_single_ged7(lines, level + 1, "PHRASE", phrase)
        elif phrase:
            lines.append(f"{level} DATE")
            _emit_single_ged7(lines, level + 1, "PHRASE", phrase)
    elif isinstance(ev.get("year"), int):
        lines.append(f"{level} DATE {ev['year']}")


def _split_conc_chunk(seg: str, max_len: int) -> tuple[str, str]:
    """Split `seg` into `(head, rest)` with `len(head) <= max_len` without splitting
    at or adjacent to whitespace (GEDCOM 5.5.1 CONC whitespace rule)."""
    if len(seg) <= max_len:
        return seg, ""
    cut = max_len
    # Move left until neither side of the split boundary is whitespace
    while cut > 1 and (seg[cut - 1].isspace() or seg[cut].isspace()):
        cut -= 1
    if cut <= 1 or seg[cut - 1].isspace() or seg[cut].isspace():
        # Fallback: scan rightward within segment if entire prefix was whitespace
        cut = max_len
        while cut < len(seg) and (seg[cut - 1].isspace() or seg[cut].isspace()):
            cut += 1
        if cut >= len(seg):
            return seg, ""
    return seg[:cut], seg[cut:]


def _emit_single_ged551(lines: list[str], level: int, tag: str, value: Any) -> None:
    """Emit structured single-line 5.5.1 tags (`DATE`, `NAME`, `FILE`, etc.) without CONC,
    enforcing the 255-byte GEDCOM 5.5.1 physical line limit."""
    clean = _sanitize_single_line(value)
    if not clean:
        lines.append(f"{level} {tag}")
        return
    prefix = f"{level} {tag} "
    max_bytes = 253 - len(prefix.encode("utf-8"))
    raw_bytes = clean.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        clean = raw_bytes[:max_bytes].decode("utf-8", errors="ignore").rstrip()
    lines.append(f"{prefix}{clean}")


def _emit_text_ged551(lines: list[str], level: int, tag: str, text: str) -> None:
    """GEDCOM 5.5.1 wrapping via CONT for newlines and whitespace-safe CONC <= 240 chars."""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for idx, seg in enumerate(raw_lines):
        cur_level = level if idx == 0 else level + 1
        cur_tag = tag if idx == 0 else "CONT"
        prefix = f"{cur_level} {cur_tag} "
        max_payload = GED551_MAX_LINE - len(prefix)
        if not seg:
            lines.append(f"{cur_level} {cur_tag}")
            continue
        if len(seg) <= max_payload:
            lines.append(f"{prefix}{seg}")
            continue

        head, rest = _split_conc_chunk(seg, max_payload)
        lines.append(f"{prefix}{head}")
        conc_prefix = f"{level + 1} CONC "
        conc_max = GED551_MAX_LINE - len(conc_prefix)
        while rest:
            chunk, rest = _split_conc_chunk(rest, conc_max)
            lines.append(f"{conc_prefix}{chunk}")


def _gedcom_name(person: dict[str, Any]) -> str:
    name = schema.normalize_name_parts(person.get("name"))
    given = _sanitize_single_line(name.get("given") or "")
    surname = _sanitize_single_line(name.get("surname") or "")
    if surname:
        return f"{given} /{surname}/".strip()
    return _sanitize_single_line(name.get("full") or "Unknown")


def _assign_partner_slots(
    partners: list[dict[str, Any]],
    active_people: dict[str, dict[str, Any]],
) -> list[tuple[str, str]]:
    """Assign at most one `HUSB` and one `WIFE` per FAM (never duplicate HUSB/WIFE)."""
    husb: str | None = None
    wife: str | None = None
    unassigned: list[str] = []

    for pt in partners:
        pid = pt.get("person_id")
        if not pid or pid not in active_people:
            continue
        if pid in (husb, wife) or pid in unassigned:
            continue
        role = pt.get("role")
        if role == "husband" and husb is None:
            husb = pid
        elif role == "wife" and wife is None:
            wife = pid
        else:
            unassigned.append(pid)

    for pid in unassigned:
        sex = active_people[pid].get("sex")
        if sex == "M" and husb is None:
            husb = pid
        elif sex == "F" and wife is None:
            wife = pid
        elif husb is None:
            husb = pid
        elif wife is None:
            wife = pid

    slots: list[tuple[str, str]] = []
    if husb:
        slots.append(("HUSB", husb))
    if wife:
        slots.append(("WIFE", wife))
    assigned = {pid for _, pid in slots}
    overflow = [
        pt.get("person_id")
        for pt in partners
        if pt.get("person_id") in active_people and pt.get("person_id") not in assigned
    ]
    if overflow:
        raise ValueError(
            f"GEDCOM FAM cannot represent more than 2 partners without data loss: overflow={overflow}"
        )
    return slots


def _safe_clean_title(meta: dict[str, Any], privacy_ctx: dict[str, Any]) -> str:
    cand = _sanitize_single_line(meta.get("clean_title") or "")
    if cand and not schema.text_matches_living_or_private(
        cand, privacy_ctx["living_name_patterns"], privacy_ctx["private_rel_paths"]
    ):
        return cand
    return "Family History Export (Living Redacted)"


def _normalize_gdz_arcname(rel_path: str) -> str:
    clean = rel_path.strip().replace("\\", "/").lstrip("/")
    return f"media/{clean}"


def _prepare_export_context(
    st: store_mod.GenealogyStore,
    clean: bool,
    omit_living: bool,
    current_year: int,
    for_gedzip: bool = False,
) -> dict[str, Any]:
    privacy_ctx = schema.build_privacy_context(st, current_year)
    edge_evals = schema.evaluate_parent_edges(st)

    active_people = {pid: p for pid, p in sorted(st.people.items()) if not p.get("merged_into")}
    living_ids = privacy_ctx["living_ids"]
    living_partner_families = privacy_ctx["living_partner_families"]
    private_paths = privacy_ctx["private_paths"]
    private_source_ids = privacy_ctx["private_source_ids"]
    private_associate_ids = privacy_ctx["private_associate_ids"]

    omitted_people: set[str] = set(living_ids) if omit_living else set()

    # Determine included sources & preflighted media objects
    included_sources: dict[str, dict[str, Any]] = {}
    media_records: list[dict[str, Any]] = []
    source_media_xrefs: dict[str, list[str]] = {}
    seen_media_by_resolved: dict[Path, str] = {}
    media_seq = 0

    for sid, src in sorted(st.sources.items()):
        if clean and sid in private_source_ids:
            continue
        included_sources[sid] = src

        for fe in src.get("files") or []:
            rel_path = str(fe.get("path") or "").strip().replace("\\", "/")
            if not rel_path:
                continue
            ok, perr, resolved = schema.validate_project_relpath(
                st.root,
                rel_path,
                allowed_roots=("sources", "evidence"),
                check_exists=for_gedzip,
            )
            if not ok or resolved is None:
                if for_gedzip:
                    raise ValueError(f"GEDZip media preflight failed for {sid} ({rel_path}): {perr}")
                continue
            if clean:
                if resolved in private_paths or schema.is_media_private(src, fe, current_year):
                    continue
                fe_pids = {
                    privacy_ctx["merge_survivor"].get(p, p) for p in (fe.get("person_ids") or [])
                } | set(fe.get("person_ids") or [])
                if fe_pids & living_ids:
                    continue

            if resolved in seen_media_by_resolved:
                oxref = seen_media_by_resolved[resolved]
                if oxref not in source_media_xrefs.setdefault(sid, []):
                    source_media_xrefs[sid].append(oxref)
                continue

            media_seq += 1
            oxref = f"@O{media_seq:04d}@"
            seen_media_by_resolved[resolved] = oxref
            arcname = _normalize_gdz_arcname(rel_path)
            media_records.append(
                {
                    "xref": oxref,
                    "source_id": sid,
                    "path": arcname if for_gedzip else rel_path,
                    "rel_path": rel_path,
                    "arcname": arcname,
                    "resolved_path": resolved,
                    "caption": "" if clean else (fe.get("caption") or ""),
                    "kind": fe.get("kind") or "",
                }
            )
            source_media_xrefs.setdefault(sid, []).append(oxref)

    # Filter associates (exclude entire row if mentions_living !== false or any participant is living)
    associates_by_person: dict[str, list[dict[str, Any]]] = {}
    for assoc in st.associates:
        aid = assoc.get("id")
        if clean and (aid in private_associate_ids or assoc.get("mentions_living") is not False):
            continue
        for pid in assoc.get("person_ids") or []:
            if pid not in active_people or pid in omitted_people:
                continue
            if clean and pid in living_ids:
                continue
            associates_by_person.setdefault(pid, []).append(assoc)

    # Compute included families using accepted edges and original partner lists
    included_families: dict[str, dict[str, Any]] = {}
    for fid, fam in sorted(st.families.items()):
        has_living_partner = fid in living_partner_families
        partners_visible = [
            pt
            for pt in (fam.get("partners") or [])
            if pt.get("person_id") in active_people and pt.get("person_id") not in omitted_people
        ]
        # Suppress living-spouse relationship structure in --clean mode.
        if clean and has_living_partner:
            partners_visible = []

        children_visible = [
            ch
            for ch in (fam.get("children") or [])
            if ch.get("person_id") in active_people
            and ch.get("person_id") not in omitted_people
            and edge_evals.get((ch["person_id"], fid), {}).get("accepted", True)
        ]

        if not partners_visible and not children_visible:
            if omit_living or (clean and has_living_partner):
                continue

        included_families[fid] = {
            "family": fam,
            "has_living_partner": has_living_partner,
            "partners_visible": partners_visible,
            "children_visible": children_visible,
        }

    return {
        "privacy_ctx": privacy_ctx,
        "edge_evals": edge_evals,
        "active_people": active_people,
        "living_ids": living_ids,
        "living_partner_families": living_partner_families,
        "omitted_people": omitted_people,
        "included_sources": included_sources,
        "included_families": included_families,
        "media_records": media_records,
        "source_media_xrefs": source_media_xrefs,
        "associates_by_person": associates_by_person,
    }


def _emit_source_citations(
    lines: list[str],
    level: int,
    source_ids: list[str],
    included_sources: dict[str, dict[str, Any]],
) -> None:
    for sid in source_ids:
        if sid not in included_sources:
            continue
        lines.append(f"{level} SOUR {_xref(sid)}")
        lines.append(f"{level + 1} QUAY {_quay_value(included_sources[sid])}")


def verify_clean_export(
    gedcom_text: str,
    privacy_ctx: dict[str, Any],
    zip_members: list[str] | None = None,
    media_records: list[dict[str, Any]] | None = None,
) -> None:
    """Post-render physical privacy verifier. Raises `PrivacyError` before anything is written."""
    violations: list[str] = []
    hits = schema.text_matches_living_or_private(
        gedcom_text,
        privacy_ctx["living_name_patterns"],
        privacy_ctx["private_rel_paths"],
    )
    violations.extend(hits)

    if media_records:
        for med in media_records:
            rp = med.get("resolved_path")
            if rp is not None and rp in privacy_ctx["private_paths"]:
                violations.append(f"private media path survived in media_records: {med.get('rel_path')!r}")

    if zip_members:
        priv_rels = {p.lower() for p in privacy_ctx["private_rel_paths"]}
        for member in zip_members:
            if member == "gedcom.ged":
                continue
            low = member.lower()
            stripped = low[len("media/"):] if low.startswith("media/") else low
            if stripped in priv_rels or low in priv_rels:
                violations.append(f"private media file survived in GEDZip: {member!r}")

    if violations:
        raise PrivacyError(
            "Clean export blocked by post-render privacy verifier:\n  - " + "\n  - ".join(violations)
        )


def render_gedcom_7(
    st: store_mod.GenealogyStore,
    clean: bool = False,
    omit_living: bool = False,
    current_year: int | None = None,
    for_gedzip: bool = False,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Render deterministic GEDCOM 7.0.18 text and return `(gedcom_text, media_records, ctx)`."""
    cy = current_year if current_year is not None else schema.get_current_year()
    ctx = _prepare_export_context(
        st, clean=clean, omit_living=omit_living, current_year=cy, for_gedzip=for_gedzip
    )

    privacy_ctx = ctx["privacy_ctx"]
    edge_evals = ctx["edge_evals"]
    active_people = ctx["active_people"]
    living_ids = ctx["living_ids"]
    living_partner_families = ctx["living_partner_families"]
    omitted_people = ctx["omitted_people"]
    included_sources = ctx["included_sources"]
    included_families = ctx["included_families"]
    media_records = ctx["media_records"]
    source_media_xrefs = ctx["source_media_xrefs"]
    associates_by_person = ctx["associates_by_person"]

    lines: list[str] = [
        "0 HEAD",
        "1 GEDC",
        "2 VERS 7.0.18",
        "1 SOUR GENEALOGY_HUNT",
        "2 NAME genealogy-hunt",
        "2 VERS 1.0",
        "1 SUBM @SUBM1@",
        f"1 DATE {_gedcom_today()}",
    ]
    if clean:
        _emit_text_ged7(lines, 1, "NOTE", _safe_clean_title(st.meta, privacy_ctx))
    elif st.meta.get("title"):
        _emit_text_ged7(lines, 1, "NOTE", str(st.meta["title"]))

    submitter = "Private Submitter" if clean else (st.meta.get("submitter") or st.meta.get("project") or "Submitter")
    lines.append("0 @SUBM1@ SUBM")
    _emit_single_ged7(lines, 1, "NAME", submitter)

    # INDI records
    for pid, p in active_people.items():
        if pid in omitted_people:
            continue
        lines.append(f"0 {_xref(pid)} INDI")

        if clean and pid in living_ids:
            # Physical redaction: ONLY NAME Living, SEX, RESN PRIVACY, plus accepted FAMC pointers (NO FAMS!)
            lines.append("1 NAME Living")
            lines.append(f"1 SEX {p.get('sex') or 'U'}")
            lines.append("1 RESN PRIVACY")
            for pf in p.get("parent_families") or []:
                fid = pf.get("family_id")
                if fid in included_families and edge_evals.get((pid, fid), {}).get("accepted", True):
                    lines.append(f"1 FAMC {_xref(fid)}")
            continue

        name = schema.normalize_name_parts(p.get("name"))
        _emit_single_ged7(lines, 1, "NAME", _gedcom_name(p))
        if name.get("given"):
            _emit_single_ged7(lines, 2, "GIVN", name["given"])
        if name.get("surname"):
            _emit_single_ged7(lines, 2, "SURN", name["surname"])
        for nick in name.get("nicknames") or []:
            _emit_single_ged7(lines, 2, "NICK", nick)

        lines.append(f"1 SEX {p.get('sex') or 'U'}")
        if pid in living_ids:
            lines.append("1 RESN PRIVACY")

        for ev in p.get("events") or []:
            etype = ev.get("type") or "EVEN"
            if etype == "MIL":
                lines.append("1 EVEN")
                _emit_single_ged7(lines, 2, "TYPE", ev.get("subtype") or "Military")
            elif etype == "OCCU" and ev.get("description") and not clean:
                _emit_text_ged7(lines, 1, "OCCU", str(ev["description"]))
            else:
                lines.append(f"1 {etype}")
                if etype == "EVEN" and ev.get("subtype"):
                    _emit_single_ged7(lines, 2, "TYPE", ev["subtype"])
            _emit_date_ged7(lines, 2, ev)
            if ev.get("place"):
                _emit_single_ged7(lines, 2, "PLAC", ev["place"])
            if not clean:
                if ev.get("description") and etype != "OCCU":
                    _emit_text_ged7(lines, 2, "NOTE", str(ev["description"]))
                if ev.get("notes"):
                    _emit_text_ged7(lines, 2, "NOTE", str(ev["notes"]))
            _emit_source_citations(lines, 2, ev.get("source_ids") or [], included_sources)

        for pf in p.get("parent_families") or []:
            fid = pf.get("family_id")
            if fid not in included_families:
                continue
            ev_edge = edge_evals.get((pid, fid))
            if ev_edge and not ev_edge["accepted"]:
                continue
            lines.append(f"1 FAMC {_xref(fid)}")
            pedi_val = (ev_edge["pedigree"] if ev_edge else pf.get("pedigree")) or "birth"
            pedi_enum, pedi_phrase = PEDI_GED7.get(pedi_val, ("OTHER", str(pedi_val)))
            lines.append(f"2 PEDI {pedi_enum}")
            if pedi_phrase:
                _emit_single_ged7(lines, 3, "PHRASE", pedi_phrase)
            edge_conf = (ev_edge["confidence"] if ev_edge else pf.get("confidence")) or "candidate"
            if edge_conf in ("probable", "candidate"):
                lines.append("2 STAT CHALLENGED")
                if not clean:
                    dec = f" (decision {ev_edge['decision_id']})" if (ev_edge and ev_edge.get("decision_id")) else ""
                    _emit_text_ged7(lines, 2, "NOTE", f"Tentative parent link: {edge_conf}{dec}")
            else:
                lines.append("2 STAT PROVEN")

        for fid in p.get("spouse_families") or []:
            if fid not in included_families:
                continue
            # Suppress FAMS for any family with a living partner in --clean mode.
            if clean and fid in living_partner_families:
                continue
            lines.append(f"1 FAMS {_xref(fid)}")

        # FAN associates as ASSO + ROLE
        for assoc in associates_by_person.get(pid, []):
            lines.append("1 ASSO @VOID@")
            _emit_single_ged7(lines, 2, "PHRASE", assoc["associate_name"])
            role_enum, role_phrase = ASSOCIATE_ROLE_GED7.get(
                assoc.get("category", "other"), ("OTHER", str(assoc.get("category", "other")))
            )
            _emit_single_ged7(lines, 2, "ROLE", role_enum)
            if role_phrase:
                _emit_single_ged7(lines, 3, "PHRASE", role_phrase)
            if not clean:
                note_bits = [
                    b for b in (assoc.get("event_context"), assoc.get("location"), assoc.get("relationship_status")) if b
                ]
                if note_bits:
                    _emit_text_ged7(lines, 2, "NOTE", " | ".join(str(b) for b in note_bits))
            _emit_source_citations(lines, 2, assoc.get("source_ids") or [], included_sources)

        _emit_source_citations(lines, 1, p.get("source_ids") or [], included_sources)

        if not clean:
            for note in p.get("notes") or []:
                _emit_text_ged7(lines, 1, "NOTE", str(note))

    # FAM records
    for fid, finfo in included_families.items():
        fam = finfo["family"]
        has_living_partner = finfo["has_living_partner"]
        lines.append(f"0 {_xref(fid)} FAM")

        for tag, ppid in _assign_partner_slots(finfo["partners_visible"], active_people):
            lines.append(f"1 {tag} {_xref(ppid)}")

        for ch in finfo["children_visible"]:
            lines.append(f"1 CHIL {_xref(ch['person_id'])}")

        if clean and has_living_partner:
            continue

        for ev in fam.get("events") or []:
            etype = ev.get("type") or "EVEN"
            lines.append(f"1 {etype}")
            _emit_date_ged7(lines, 2, ev)
            if ev.get("place"):
                _emit_single_ged7(lines, 2, "PLAC", ev["place"])
            if not clean and ev.get("notes"):
                _emit_text_ged7(lines, 2, "NOTE", str(ev["notes"]))
            _emit_source_citations(lines, 2, ev.get("source_ids") or [], included_sources)

        _emit_source_citations(lines, 1, fam.get("source_ids") or [], included_sources)
        if not clean:
            for note in fam.get("notes") or []:
                _emit_text_ged7(lines, 1, "NOTE", str(note))

    # SOUR records
    for sid, src in included_sources.items():
        lines.append(f"0 {_xref(sid)} SOUR")
        _emit_single_ged7(lines, 1, "TITL", src.get("title") or sid)
        if src.get("citation") and not clean:
            _emit_text_ged7(lines, 1, "TEXT", str(src["citation"]))
        if src.get("repository"):
            _emit_text_ged7(lines, 1, "PUBL", str(src["repository"]))
        if not clean:
            if src.get("url"):
                _emit_text_ged7(lines, 1, "NOTE", f"URL: {src['url']}")
            for note in src.get("notes") or []:
                _emit_text_ged7(lines, 1, "NOTE", str(note))
        for oxref in source_media_xrefs.get(sid, []):
            lines.append(f"1 OBJE {oxref}")

    # OBJE media records
    for med in media_records:
        lines.append(f"0 {med['xref']} OBJE")
        _emit_single_ged7(lines, 1, "FILE", med["path"])
        lines.append(f"2 FORM {_mime_type(med['rel_path'])}")
        if med["caption"] and not clean:
            _emit_single_ged7(lines, 2, "TITL", med["caption"])

    lines.append("0 TRLR")
    ged_text = "\n".join(lines) + "\n"

    if clean:
        verify_clean_export(ged_text, privacy_ctx, media_records=media_records)

    return ged_text, media_records, ctx


def render_gedcom_551(
    st: store_mod.GenealogyStore,
    clean: bool = False,
    omit_living: bool = False,
    current_year: int | None = None,
) -> tuple[str, list[str]]:
    """Render deterministic GEDCOM 5.5.1 text and return `(gedcom_text, omitted_media_paths)`."""
    cy = current_year if current_year is not None else schema.get_current_year()
    ctx = _prepare_export_context(
        st, clean=clean, omit_living=omit_living, current_year=cy, for_gedzip=False
    )

    privacy_ctx = ctx["privacy_ctx"]
    edge_evals = ctx["edge_evals"]
    active_people = ctx["active_people"]
    living_ids = ctx["living_ids"]
    living_partner_families = ctx["living_partner_families"]
    omitted_people = ctx["omitted_people"]
    included_sources = ctx["included_sources"]
    included_families = ctx["included_families"]

    # Filter media strictly to valid GEDCOM 5.5.1 FORM types.
    supported_media: list[dict[str, Any]] = []
    supported_xrefs: set[str] = set()
    omitted_551_media: list[str] = []
    for med in ctx["media_records"]:
        form = _ged551_form(med["rel_path"])
        if form is None:
            omitted_551_media.append(med["rel_path"])
            continue
        m_copy = dict(med)
        m_copy["form_551"] = form
        supported_media.append(m_copy)
        supported_xrefs.add(med["xref"])

    source_media_xrefs = {
        sid: [ox for ox in oxs if ox in supported_xrefs]
        for sid, oxs in ctx["source_media_xrefs"].items()
    }

    lines: list[str] = [
        "0 HEAD",
        "1 SOUR GENEALOGY_HUNT",
        "2 NAME genealogy-hunt",
        "2 VERS 1.0",
        "1 GEDC",
        "2 VERS 5.5.1",
        "2 FORM LINEAGE-LINKED",
        "1 CHAR UTF-8",
        "1 SUBM @SUBM1@",
        f"1 DATE {_gedcom_today()}",
    ]
    if clean:
        _emit_text_ged551(lines, 1, "NOTE", _safe_clean_title(st.meta, privacy_ctx))
    elif st.meta.get("title"):
        _emit_text_ged551(lines, 1, "NOTE", str(st.meta["title"]))

    submitter = "Private Submitter" if clean else (st.meta.get("submitter") or st.meta.get("project") or "Submitter")
    lines.append("0 @SUBM1@ SUBM")
    _emit_single_ged551(lines, 1, "NAME", submitter)

    # INDI records
    for pid, p in active_people.items():
        if pid in omitted_people:
            continue
        lines.append(f"0 {_xref(pid)} INDI")

        if clean and pid in living_ids:
            lines.append("1 NAME Living")
            lines.append(f"1 SEX {p.get('sex') or 'U'}")
            lines.append("1 RESN privacy")
            for pf in p.get("parent_families") or []:
                fid = pf.get("family_id")
                if fid in included_families and edge_evals.get((pid, fid), {}).get("accepted", True):
                    lines.append(f"1 FAMC {_xref(fid)}")
            continue

        name = schema.normalize_name_parts(p.get("name"))
        _emit_single_ged551(lines, 1, "NAME", _gedcom_name(p))
        if name.get("given"):
            _emit_single_ged551(lines, 2, "GIVN", name["given"])
        if name.get("surname"):
            _emit_single_ged551(lines, 2, "SURN", name["surname"])
        for nick in name.get("nicknames") or []:
            _emit_single_ged551(lines, 2, "NICK", nick)

        lines.append(f"1 SEX {p.get('sex') or 'U'}")
        if pid in living_ids:
            lines.append("1 RESN privacy")

        for ev in p.get("events") or []:
            etype = ev.get("type") or "EVEN"
            if etype == "MIL":
                lines.append("1 EVEN")
                _emit_single_ged551(lines, 2, "TYPE", ev.get("subtype") or "Military")
            elif etype == "OCCU" and ev.get("description") and not clean:
                _emit_text_ged551(lines, 1, "OCCU", str(ev["description"]))
            else:
                lines.append(f"1 {etype}")
                if etype == "EVEN" and ev.get("subtype"):
                    _emit_single_ged551(lines, 2, "TYPE", ev["subtype"])
            if ev.get("date"):
                d551, p551 = _normalize_ged_date(ev["date"])
                if d551:
                    _emit_single_ged551(lines, 2, "DATE", d551)
                elif p551:
                    _emit_single_ged551(lines, 2, "DATE", f"({p551})")
            elif isinstance(ev.get("year"), int):
                lines.append(f"2 DATE {ev['year']}")
            if ev.get("place"):
                _emit_single_ged551(lines, 2, "PLAC", ev["place"])
            if not clean:
                if ev.get("description") and etype != "OCCU":
                    _emit_text_ged551(lines, 2, "NOTE", str(ev["description"]))
                if ev.get("notes"):
                    _emit_text_ged551(lines, 2, "NOTE", str(ev["notes"]))
            _emit_source_citations(lines, 2, ev.get("source_ids") or [], included_sources)

        for pf in p.get("parent_families") or []:
            fid = pf.get("family_id")
            if fid not in included_families:
                continue
            ev_edge = edge_evals.get((pid, fid))
            if ev_edge and not ev_edge["accepted"]:
                continue
            lines.append(f"1 FAMC {_xref(fid)}")
            pedi = (ev_edge["pedigree"] if ev_edge else pf.get("pedigree")) or "birth"
            if pedi in ("birth", "adopted", "foster"):
                lines.append(f"2 PEDI {pedi}")
            edge_conf = (ev_edge["confidence"] if ev_edge else pf.get("confidence")) or "candidate"
            if edge_conf in ("probable", "candidate"):
                dec = f" (decision {ev_edge['decision_id']})" if (ev_edge and ev_edge.get("decision_id") and not clean) else ""
                _emit_text_ged551(lines, 2, "NOTE", f"Tentative parent link ({edge_conf}){dec}")

        for fid in p.get("spouse_families") or []:
            if fid not in included_families:
                continue
            if clean and fid in living_partner_families:
                continue
            lines.append(f"1 FAMS {_xref(fid)}")

        _emit_source_citations(lines, 1, p.get("source_ids") or [], included_sources)
        if not clean:
            for note in p.get("notes") or []:
                _emit_text_ged551(lines, 1, "NOTE", str(note))

    # FAM records
    for fid, finfo in included_families.items():
        fam = finfo["family"]
        has_living_partner = finfo["has_living_partner"]
        lines.append(f"0 {_xref(fid)} FAM")

        for tag, ppid in _assign_partner_slots(finfo["partners_visible"], active_people):
            lines.append(f"1 {tag} {_xref(ppid)}")

        for ch in finfo["children_visible"]:
            lines.append(f"1 CHIL {_xref(ch['person_id'])}")

        if clean and has_living_partner:
            continue

        for ev in fam.get("events") or []:
            etype = ev.get("type") or "EVEN"
            lines.append(f"1 {etype}")
            if ev.get("date"):
                d551, p551 = _normalize_ged_date(ev["date"])
                if d551:
                    _emit_single_ged551(lines, 2, "DATE", d551)
                elif p551:
                    _emit_single_ged551(lines, 2, "DATE", f"({p551})")
            elif isinstance(ev.get("year"), int):
                lines.append(f"2 DATE {ev['year']}")
            if ev.get("place"):
                _emit_single_ged551(lines, 2, "PLAC", ev["place"])
            if not clean and ev.get("notes"):
                _emit_text_ged551(lines, 2, "NOTE", str(ev["notes"]))
            _emit_source_citations(lines, 2, ev.get("source_ids") or [], included_sources)

        _emit_source_citations(lines, 1, fam.get("source_ids") or [], included_sources)
        if not clean:
            for note in fam.get("notes") or []:
                _emit_text_ged551(lines, 1, "NOTE", str(note))

    # SOUR records
    for sid, src in included_sources.items():
        lines.append(f"0 {_xref(sid)} SOUR")
        _emit_text_ged551(lines, 1, "TITL", _sanitize_single_line(src.get("title") or sid))
        if src.get("citation") and not clean:
            _emit_text_ged551(lines, 1, "TEXT", str(src["citation"]))
        if src.get("repository"):
            _emit_text_ged551(lines, 1, "PUBL", str(src["repository"]))
        if not clean:
            if src.get("url"):
                _emit_text_ged551(lines, 1, "NOTE", f"URL: {src['url']}")
            for note in src.get("notes") or []:
                _emit_text_ged551(lines, 1, "NOTE", str(note))
        for oxref in source_media_xrefs.get(sid, []):
            lines.append(f"1 OBJE {oxref}")

    # OBJE media records (5.5.1-supported formats only)
    for med in supported_media:
        lines.append(f"0 {med['xref']} OBJE")
        _emit_single_ged551(lines, 1, "FILE", med["rel_path"])
        lines.append(f"2 FORM {med['form_551']}")
        if med["caption"] and not clean:
            _emit_single_ged551(lines, 2, "TITL", med["caption"])

    lines.append("0 TRLR")
    ged_text = "\n".join(lines) + "\n"

    if clean:
        verify_clean_export(ged_text, privacy_ctx, media_records=supported_media)

    return ged_text, omitted_551_media


def write_gedzip(
    st: store_mod.GenealogyStore,
    ged7_text: str,
    media_records: list[dict[str, Any]],
    out_path: Path,
    clean: bool = False,
    privacy_ctx: dict[str, Any] | None = None,
) -> list[str]:
    """Bundle `gedcom.ged` + all preflighted local media files into a GEDZip `.gdz` archive.

    Asserts 1:1 membership between `1 FILE` entries in `gedcom.ged` and archive media entries.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Extract FILE lines from ged7_text to verify 1:1 match
    referenced_in_ged = [
        line[len("1 FILE "):].strip()
        for line in ged7_text.splitlines()
        if line.startswith("1 FILE ")
    ]

    bundled: list[str] = []
    seen_arcnames: set[str] = set()
    to_bundle: list[tuple[Path, str]] = []

    for med in media_records:
        arcname = med["arcname"]
        if arcname in seen_arcnames:
            continue
        abs_path: Path = med["resolved_path"]
        if not abs_path.exists() or not abs_path.is_file():
            raise ValueError(f"GEDZip media missing or not a file: {med['rel_path']}")
        seen_arcnames.add(arcname)
        to_bundle.append((abs_path, arcname))
        bundled.append(arcname)

    if set(referenced_in_ged) != set(bundled):
        raise ValueError(
            f"GEDZip FILE/archive mismatch: gedcom.ged refs={sorted(set(referenced_in_ged))}, "
            f"archive entries={sorted(set(bundled))}"
        )

    if clean and privacy_ctx is not None:
        verify_clean_export(
            ged7_text,
            privacy_ctx,
            zip_members=["gedcom.ged", *bundled],
            media_records=media_records,
        )

    tmp_path = out_path.parent / f".{out_path.name}.tmp.{os.getpid()}"
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("gedcom.ged", ged7_text.encode("utf-8"))
            for abs_path, arcname in to_bundle:
                zf.write(abs_path, arcname=arcname)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return bundled


def export_gedcom(
    root: Path | str,
    fmt: str = "all",
    clean: bool = False,
    omit_living: bool = False,
    out_dir: Path | str | None = None,
    current_year: int | None = None,
) -> dict[str, Any]:
    """Export GEDCOM 7.0.18, GEDZip `.gdz`, and/or GEDCOM 5.5.1 from `<root>/data/`.

    When `clean=True` and `out_dir` is None, isolates clean outputs into `<root>/exports/clean/`
    via staged temp directory + atomic file replacement.
    """
    st = store_mod.GenealogyStore(root)
    if out_dir is not None:
        target_dir = Path(out_dir).resolve()
    else:
        target_dir = (st.root / "exports" / "clean") if clean else (st.root / "exports")

    outputs: dict[str, str] = {}
    bundled_media: list[str] = []
    omitted_551_media: list[str] = []

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".export-stage-", dir=str(target_dir.parent)))
    staged_files: list[tuple[str, Path, Path]] = []

    try:
        if fmt in ("ged7", "ged", "all"):
            ged7_text, _, _ = render_gedcom_7(
                st, clean=clean, omit_living=omit_living, current_year=current_year, for_gedzip=False
            )
            p_stage = stage_dir / "tree-ged7.ged"
            store_mod.atomic_write_text(p_stage, ged7_text)
            staged_files.append(("ged7", p_stage, target_dir / "tree-ged7.ged"))

        if fmt in ("gdz", "all"):
            ged7_gdz_text, gdz_media, gdz_ctx = render_gedcom_7(
                st, clean=clean, omit_living=omit_living, current_year=current_year, for_gedzip=True
            )
            p_stage = stage_dir / "tree-ged7.gdz"
            bundled_media = write_gedzip(
                st,
                ged7_gdz_text,
                gdz_media,
                p_stage,
                clean=clean,
                privacy_ctx=gdz_ctx["privacy_ctx"],
            )
            staged_files.append(("gdz", p_stage, target_dir / "tree-ged7.gdz"))

        if fmt in ("ged551", "ged", "all"):
            ged551_text, omitted_551_media = render_gedcom_551(
                st, clean=clean, omit_living=omit_living, current_year=current_year
            )
            p_stage = stage_dir / "tree-551.ged"
            store_mod.atomic_write_text(p_stage, ged551_text)
            staged_files.append(("ged551", p_stage, target_dir / "tree-551.ged"))

        target_dir.mkdir(parents=True, exist_ok=True)
        produced_names = {dst_p.name for _, _, dst_p in staged_files}
        if clean:
            # Remove unselected stale export formats in clean output directories so private artifacts cannot linger
            for stale_name in ("tree-ged7.ged", "tree-ged7.gdz", "tree-551.ged"):
                if stale_name not in produced_names:
                    stale_path = target_dir / stale_name
                    if stale_path.exists():
                        stale_path.unlink()
        for key, src_p, dst_p in staged_files:
            os.replace(src_p, dst_p)
            outputs[key] = str(dst_p)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        "format": fmt,
        "clean": clean,
        "omit_living": omit_living,
        "out_dir": str(target_dir),
        "outputs": outputs,
        "bundled_media_count": len(bundled_media),
        "bundled_media": bundled_media,
        "omitted_551_media_count": len(omitted_551_media),
        "omitted_551_media": omitted_551_media,
    }
