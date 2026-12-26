#!/usr/bin/env python3
"""Read-only inspection, operational diagnostics, packet validation, and cache hygiene helpers for `gen` CLI.

Pure Python standard library only.
"""
from __future__ import annotations

import collections
import csv
import datetime as dt
import io
import json
import re
import subprocess
import time
import urllib.parse
import urllib.robotparser
from pathlib import Path
from typing import Any

import apply as apply_mod
import archive_fetch
import store as store_mod


def human_bytes(num: int) -> str:
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num} B"


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def _git_summary(root: Path) -> dict[str, Any]:
    if not (root / ".git").exists():
        chk = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, check=False,
        )
        if chk.returncode != 0:
            return {"is_git_repo": False}
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    branch = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    st = subprocess.run(
        ["git", "-C", str(root), "status", "--short"],
        capture_output=True, text=True, check=False,
    ).stdout
    dirty = [ln for ln in st.splitlines() if ln.strip()]
    return {
        "is_git_repo": True,
        "branch": branch or None,
        "head": head or None,
        "clean": len(dirty) == 0,
        "dirty_count": len(dirty),
    }


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 1. Project status dashboard (`gen status`)
# ---------------------------------------------------------------------------

def get_project_status(
    root: Path | str,
    *,
    project: str | None = None,
    cache_root: Path | None = None,
) -> dict[str, Any]:
    root_path = Path(root).resolve()
    st = store_mod.GenealogyStore(root_path)
    proj_slug = project or st.meta.get("project") or root_path.name
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()

    active_people = {pid: p for pid, p in st.people.items() if not p.get("merged_into")}
    merged_count = len(st.people) - len(active_people)
    living_count = sum(1 for p in active_people.values() if p.get("living"))
    deceased_count = len(active_people) - living_count
    status_counts = collections.Counter(str(p.get("status") or "unknown") for p in active_people.values())
    deceased_status_counts = collections.Counter(
        str(p.get("status") or "unknown") for p in active_people.values() if not p.get("living")
    )

    open_leaves = []
    for pid, p in sorted(active_people.items()):
        if not p.get("living") and p.get("status") in ("partial", "low_confidence"):
            open_leaves.append({
                "id": pid,
                "name": (p.get("name") or {}).get("full") or pid,
                "ahnentafel": p.get("ahnentafel"),
                "status": p.get("status"),
                "confidence": p.get("confidence"),
            })
    open_leaves.sort(key=lambda r: (r["ahnentafel"] is None, r["ahnentafel"] or 999999, r["id"]))

    src_living = collections.Counter(str(s.get("mentions_living", "unknown")) for s in st.sources.values())
    dec_rulings = collections.Counter(str(d.get("ruling") or "unknown") for d in st.decisions)
    search_outcomes = collections.Counter(str(q.get("outcome") or "unknown") for q in st.searches)
    handoff_outcomes = ("blocked", "human_only", "incomplete", "ocr_only")
    handoff_count = sum(search_outcomes.get(k, 0) for k in handoff_outcomes)

    runs_info = inspect_runs(project=proj_slug, limit=5, cache_root=croot)
    cache_info = get_cache_status(project=proj_slug, cache_root=croot)

    return {
        "root": str(root_path),
        "project": proj_slug,
        "title": st.meta.get("title"),
        "proband_id": st.meta.get("proband_id"),
        "updated_at": st.meta.get("updated_at"),
        "git": _git_summary(root_path),
        "counts": {
            "people_active": len(active_people),
            "people_merged": merged_count,
            "living": living_count,
            "deceased": deceased_count,
            "people_by_status": dict(sorted(status_counts.items())),
            "deceased_by_status": dict(sorted(deceased_status_counts.items())),
            "families": len(st.families),
            "sources": len(st.sources),
            "sources_mentions_living": dict(sorted(src_living.items())),
            "claims": len(st.claims),
            "decisions": len(st.decisions),
            "decisions_by_ruling": dict(sorted(dec_rulings.items())),
            "searches": len(st.searches),
            "searches_by_outcome": dict(sorted(search_outcomes.items())),
            "handoff_open": handoff_count,
            "associates": len(st.associates),
        },
        "open_leaves_count": len(open_leaves),
        "open_leaves_sample": open_leaves[:10],
        "recent_runs": runs_info["runs"][:5],
        "active_cooldowns": runs_info["active_cooldowns"],
        "cache": cache_info["projects"].get(archive_fetch._sanitize_name(proj_slug), {"total_bytes": 0, "total_human": "0.0 B"}),
    }


def format_status_text(info: dict[str, Any]) -> str:
    c = info["counts"]
    g = info["git"]
    git_str = (
        f"{g.get('branch')}@{g.get('head')} ({'clean' if g.get('clean') else str(g.get('dirty_count')) + ' dirty'})"
        if g.get("is_git_repo")
        else "not a git repo"
    )
    lines = [
        f"{info.get('title') or info['project']} ({info['project']})",
        f"  root:       {info['root']}",
        f"  git:        {git_str}",
        f"  people:     {c['people_active']} active ({c['deceased']} deceased, {c['living']} living"
        + (f", {c['people_merged']} merged" if c["people_merged"] else "")
        + ")",
        f"  by status:  {', '.join(f'{k}={v}' for k, v in c['deceased_by_status'].items()) or 'none'} (deceased)",
        f"  entities:   {c['families']} families | {c['sources']} sources | {c['claims']} claims | {c['decisions']} decisions | {c['associates']} associates",
        f"  decisions:  {', '.join(f'{k}={v}' for k, v in c['decisions_by_ruling'].items()) or 'none'}",
        f"  searches:   {c['searches']} total ({', '.join(f'{k}={v}' for k, v in c['searches_by_outcome'].items()) or 'none'}) | {c['handoff_open']} open/blocked",
        f"  cache:      {info['cache'].get('total_human', '0.0 B')} (~/.cache/genealogy/{info['project']})",
    ]
    if info["active_cooldowns"]:
        cd = ", ".join(f"{x['host']} until {x['cooldown_until']}" for x in info["active_cooldowns"])
        lines.append(f"  cooldowns:  {cd}")
    if info["recent_runs"]:
        lines.append("  recent runs:")
        for r in info["recent_runs"][:5]:
            hosts_s = ", ".join(f"{h}:{n}" for h, n in sorted((r.get("by_host") or {}).items()))
            lines.append(f"    - {r['run_id']}: {r.get('total', 0)}/{r.get('cap', '?')} reqs [{hosts_s}] ({r.get('updated_at', '')})")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. Entity inspection (`gen show`)
# ---------------------------------------------------------------------------

def _person_label(st: store_mod.GenealogyStore, pid: str | None) -> str:
    if not pid:
        return "unknown"
    p = st.people.get(pid)
    if not p:
        return pid
    name = (p.get("name") or {}).get("full") or pid
    return f"{pid} ({name})"


def _resolve_entity(st: store_mod.GenealogyStore, raw_id: str) -> tuple[str, str, dict[str, Any]] | None:
    key = raw_id.strip()
    up = key.upper()
    if up in st.people:
        return "person", up, st.people[up]
    if up in st.families:
        return "family", up, st.families[up]
    if up in st.sources:
        return "source", up, st.sources[up]
    for q in st.searches:
        if str(q.get("id", "")).upper() == up:
            return "search", q["id"], q
    for d in st.decisions:
        if str(d.get("id", "")).upper() == up:
            return "decision", d["id"], d
    for c in st.claims:
        if str(c.get("id", "")).upper() == up:
            return "claim", c["id"], c
    for a in st.associates:
        if str(a.get("id", "")).upper() == up:
            return "associate", a["id"], a

    # Fallback: legacy Ahnentafel / legacy_ids shorthand (e.g. A-8 or ahn:8)
    m_ahn = re.fullmatch(r"(?:A-|AHN:)(\d+)", up)
    if m_ahn:
        num = int(m_ahn.group(1))
        for pid, p in sorted(st.people.items()):
            if p.get("merged_into"):
                continue
            leg_ids = [str(x).upper() for x in (p.get("legacy_ids") or [])]
            if p.get("ahnentafel") == num or up in leg_ids:
                return "person", pid, p
    for pid, p in sorted(st.people.items()):
        leg_ids = [str(x).upper() for x in (p.get("legacy_ids") or [])]
        if up in leg_ids:
            return "person", pid, p
    return None


def _edge_person_id(edge: Any) -> str | None:
    if isinstance(edge, str):
        return edge
    if isinstance(edge, dict):
        return edge.get("person_id")
    return None


def show_records(root: Path | str, identifiers: list[str]) -> dict[str, Any]:
    st = store_mod.GenealogyStore(Path(root).resolve())
    items: list[dict[str, Any]] = []
    missing: list[str] = []

    for raw in identifiers:
        found = _resolve_entity(st, raw)
        if not found:
            missing.append(raw)
            continue
        kind, eid, rec = found
        entry: dict[str, Any] = {"query": raw, "kind": kind, "id": eid, "record": rec}
        if kind == "person":
            parent_fams = []
            for pf in rec.get("parent_families") or []:
                fid = pf.get("family_id") if isinstance(pf, dict) else str(pf)
                fam = st.families.get(fid)
                if fam:
                    partners = []
                    for pt in fam.get("partners") or []:
                        pid = _edge_person_id(pt)
                        role = pt.get("role") if isinstance(pt, dict) else None
                        lbl = _person_label(st, pid)
                        partners.append(f"{lbl} ({role})" if role else lbl)
                    parent_fams.append({
                        "id": fid,
                        "partners": partners,
                        "confidence": pf.get("confidence") if isinstance(pf, dict) else None,
                        "pedigree": pf.get("pedigree") if isinstance(pf, dict) else None,
                        "decision_id": pf.get("decision_id") if isinstance(pf, dict) else None,
                    })
            spouse_fams = []
            for sf in rec.get("spouse_families") or []:
                fid = sf.get("family_id") if isinstance(sf, dict) else str(sf)
                fam = st.families.get(fid)
                if fam:
                    partners = [_person_label(st, _edge_person_id(pt)) for pt in (fam.get("partners") or [])]
                    children = []
                    for ch in fam.get("children") or []:
                        cid = _edge_person_id(ch)
                        conf = ch.get("confidence") if isinstance(ch, dict) else None
                        lbl = _person_label(st, cid)
                        children.append(f"{lbl} [{conf}]" if conf and conf != "confirmed" else lbl)
                    spouse_fams.append({
                        "id": fid,
                        "partners": partners,
                        "children": children,
                    })
            linked_searches = [q for q in st.searches if eid in (q.get("target_ids") or [])]
            linked_decisions = [
                d for d in st.decisions
                if eid in str(d.get("target", "")) or eid in (d.get("person_ids") or [])
            ]
            linked_claims = [c for c in st.claims if c.get("person_id") == eid]
            linked_associates = [a for a in st.associates if eid in (a.get("person_ids") or [])]
            src_ids: set[str] = set()
            for ev in rec.get("events") or []:
                for sid in ev.get("source_ids") or []:
                    if isinstance(sid, str):
                        src_ids.add(sid)
            for sid in rec.get("source_ids") or []:
                src_ids.add(sid)
            linked_sources = [
                {
                    "id": sid,
                    "title": (st.sources.get(sid) or {}).get("title"),
                    "source_class": (st.sources.get(sid) or {}).get("source_class"),
                    "read_method": (st.sources.get(sid) or {}).get("read_method"),
                    "mentions_living": (st.sources.get(sid) or {}).get("mentions_living"),
                }
                for sid in sorted(src_ids)
                if sid in st.sources
            ]
            entry["context"] = {
                "parent_families": parent_fams,
                "spouse_families": spouse_fams,
                "searches": linked_searches,
                "decisions": linked_decisions,
                "claims": linked_claims,
                "associates": linked_associates,
                "sources": linked_sources,
            }
        elif kind == "family":
            entry["context"] = {
                "partners": [_person_label(st, _edge_person_id(pt)) for pt in (rec.get("partners") or [])],
                "children": [_person_label(st, _edge_person_id(ch)) for ch in (rec.get("children") or [])],
            }
        elif kind == "search":
            entry["context"] = {
                "targets": [_person_label(st, pid) for pid in rec.get("target_ids") or []],
            }
        elif kind == "associate":
            entry["context"] = {
                "people": [_person_label(st, pid) for pid in rec.get("person_ids") or []],
            }
        items.append(entry)

    return {"items": items, "missing": missing}


def format_show_text(data: dict[str, Any]) -> str:
    blocks: list[str] = []
    for item in data["items"]:
        kind = item["kind"]
        eid = item["id"]
        rec = item["record"]
        ctx = item.get("context") or {}
        if kind == "person":
            name = (rec.get("name") or {}).get("full") or eid
            variants = (rec.get("name") or {}).get("variants") or []
            meta_bits = [
                f"status={rec.get('status')}",
                f"confidence={rec.get('confidence')}",
                f"living={rec.get('living')}",
            ]
            if rec.get("ahnentafel"):
                meta_bits.append(f"ahn={rec['ahnentafel']}")
            if rec.get("legacy_ids"):
                meta_bits.append(f"legacy={','.join(str(x) for x in rec['legacy_ids'])}")
            if rec.get("merged_into"):
                meta_bits.append(f"MERGED_INTO={rec['merged_into']}")
            lines = [f"=== {eid}: {name} ===", "  " + " | ".join(meta_bits)]
            if variants:
                lines.append(f"  variants: {', '.join(str(v) for v in variants)}")
            if ctx.get("parent_families"):
                for pf in ctx["parent_families"]:
                    extra = ", ".join(x for x in (pf.get("confidence"), pf.get("decision_id")) if x)
                    tag = f" ({pf['id']}" + (f", {extra}" if extra else "") + ")"
                    lines.append(f"  parents{tag}: {', '.join(pf['partners']) or 'unknown'}")
            if ctx.get("spouse_families"):
                for sf in ctx["spouse_families"]:
                    lines.append(f"  family ({sf['id']}): {', '.join(sf['partners'])}")
                    if sf["children"]:
                        lines.append(f"    children: {', '.join(sf['children'])}")
            events = rec.get("events") or []
            if events:
                lines.append("  events:")
                for ev in events:
                    cits = [str(s) for s in (ev.get("source_ids") or [])]
                    cit_s = f" [{', '.join(cits)}]" if cits else ""
                    date_s = ev.get("date") or (str(ev.get("year")) if ev.get("year") else "")
                    place_s = ev.get("place") or ""
                    val_s = ev.get("description") or ""
                    body = " — ".join(x for x in (date_s, place_s, val_s) if x)
                    lines.append(f"    - {ev.get('type')}: {body}{cit_s}")
            if ctx.get("decisions"):
                lines.append(f"  decisions ({len(ctx['decisions'])}):")
                for d in ctx["decisions"][:8]:
                    lines.append(f"    - {d['id']} [{d.get('ruling')}/{d.get('confidence')}] {d.get('target')}: {str(d.get('rationale', ''))[:140]}")
            if ctx.get("searches"):
                lines.append(f"  searches ({len(ctx['searches'])}):")
                for q in ctx["searches"]:
                    cur = f" | resume: {str(q.get('resume_cursor'))[:90]}" if q.get("resume_cursor") else ""
                    lines.append(f"    - {q['id']} [{q.get('outcome')}] {q.get('repository')} / {q.get('collection')}{cur}")
            if ctx.get("associates"):
                lines.append(f"  associates ({len(ctx['associates'])}):")
                for a in ctx["associates"][:8]:
                    lines.append(f"    - {a['id']} {a.get('associate_name')} ({a.get('category')}, {a.get('location') or ''})")
            if ctx.get("sources"):
                lines.append(f"  sources ({len(ctx['sources'])}):")
                for s in ctx["sources"][:10]:
                    lines.append(f"    - {s['id']} [{s.get('source_class')}/{s.get('read_method')}, living={s.get('mentions_living')}] {s.get('title')}")
                if len(ctx["sources"]) > 10:
                    lines.append(f"    ... +{len(ctx['sources']) - 10} more sources")
            summary = rec.get("legacy_summary") or rec.get("notes")
            if summary:
                text = summary if isinstance(summary, str) else " ".join(str(x) for x in summary)
                lines.append(f"  summary: {text[:400]}{'...' if len(text) > 400 else ''}")
            blocks.append("\n".join(lines))
        else:
            header = f"=== {eid} ({kind}) ==="
            body = json.dumps(rec, indent=2, ensure_ascii=False)
            extra = f"\nContext: {json.dumps(ctx, ensure_ascii=False)}" if ctx else ""
            blocks.append(f"{header}\n{body}{extra}")

    if data["missing"]:
        blocks.append("Not found: " + ", ".join(data["missing"]))
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# 3. Fast search across canonical store (`gen find`)
# ---------------------------------------------------------------------------

def find_records(
    root: Path | str,
    pattern: str,
    *,
    kind: str = "all",
    limit: int = 30,
) -> dict[str, Any]:
    st = store_mod.GenealogyStore(Path(root).resolve())
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)

    hits: list[dict[str, Any]] = []

    def _match_text(blob: str) -> str | None:
        m = rx.search(blob)
        if not m:
            return None
        start = max(0, m.start() - 30)
        end = min(len(blob), m.end() + 50)
        return blob[start:end].replace("\n", " ").strip()

    if kind in ("all", "people"):
        for pid, p in sorted(st.people.items()):
            if p.get("merged_into"):
                continue
            name_obj = p.get("name") or {}
            parts = [
                pid,
                " ".join(str(x) for x in (p.get("legacy_ids") or [])),
                str(name_obj.get("full") or ""),
                " ".join(str(v) for v in (name_obj.get("variants") or [])),
                " ".join(f"{e.get('type')} {e.get('date') or ''} {e.get('place') or ''} {e.get('description') or ''} {e.get('notes') or ''}" for e in (p.get("events") or [])),
                str(p.get("legacy_summary") or ""),
                str(p.get("notes") or ""),
            ]
            snip = _match_text(" | ".join(parts))
            if snip:
                hits.append({
                    "kind": "person",
                    "id": pid,
                    "label": name_obj.get("full") or pid,
                    "meta": f"status={p.get('status')}, living={p.get('living')}" + (f", ahn={p['ahnentafel']}" if p.get("ahnentafel") else ""),
                    "snippet": snip,
                })

    if kind in ("all", "sources"):
        for sid, s in sorted(st.sources.items()):
            blob = " | ".join(str(s.get(k) or "") for k in ("id", "title", "repository", "citation", "url", "notes"))
            snip = _match_text(blob)
            if snip:
                hits.append({
                    "kind": "source",
                    "id": sid,
                    "label": s.get("title") or sid,
                    "meta": f"{s.get('source_class')}/{s.get('read_method')}, living={s.get('mentions_living')}",
                    "snippet": snip,
                })

    if kind in ("all", "searches"):
        for q in st.searches:
            blob = " | ".join(str(q.get(k) or "") for k in ("id", "repository", "collection", "query", "coverage", "resume_cursor", "notes"))
            snip = _match_text(blob)
            if snip:
                hits.append({
                    "kind": "search",
                    "id": q.get("id"),
                    "label": f"{q.get('repository')} — {q.get('collection')}",
                    "meta": f"outcome={q.get('outcome')}",
                    "snippet": snip,
                })

    if kind in ("all", "associates"):
        for a in st.associates:
            blob = " | ".join(str(a.get(k) or "") for k in ("id", "associate_name", "category", "location", "event_context", "branch"))
            snip = _match_text(blob)
            if snip:
                hits.append({
                    "kind": "associate",
                    "id": a.get("id"),
                    "label": a.get("associate_name") or a.get("id"),
                    "meta": f"{a.get('category')}, {a.get('location') or ''}",
                    "snippet": snip,
                })

    if kind in ("all", "decisions"):
        for d in st.decisions:
            blob = " | ".join(str(d.get(k) or "") for k in ("id", "target", "ruling", "rationale"))
            snip = _match_text(blob)
            if snip:
                hits.append({
                    "kind": "decision",
                    "id": d.get("id"),
                    "label": f"{d.get('target')} ({d.get('ruling')})",
                    "meta": f"confidence={d.get('confidence')}",
                    "snippet": snip,
                })

    return {
        "pattern": pattern,
        "kind": kind,
        "total_matches": len(hits),
        "shown": min(len(hits), limit),
        "hits": hits[:limit],
    }


def format_find_text(data: dict[str, Any]) -> str:
    if not data["hits"]:
        return f"No matches for {data['pattern']!r} (type={data['kind']})."
    lines = [f"Matches for {data['pattern']!r}: {data['shown']} of {data['total_matches']}"]
    for h in data["hits"]:
        lines.append(f"  [{h['kind']:9s}] {h['id']} — {h['label']} ({h['meta']})")
        lines.append(f"              ...{h['snippet']}...")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. Run budgets, fetch logs & cooldowns (`gen runs`)
# ---------------------------------------------------------------------------

def inspect_runs(
    *,
    project: str | None = None,
    run_id: str | None = None,
    limit: int = 20,
    cache_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    now = now_ts if now_ts is not None else time.time()

    # Aggregate fetch-log.jsonl entries
    log_paths: list[Path] = []
    if project:
        lp = croot / archive_fetch._sanitize_name(project) / "derived" / "fetch-log.jsonl"
        if lp.exists():
            log_paths.append(lp)
    elif croot.exists():
        for child in sorted(croot.iterdir()):
            lp = child / "derived" / "fetch-log.jsonl"
            if lp.exists():
                log_paths.append(lp)

    log_by_run: dict[str, dict[str, Any]] = {}
    for lp in log_paths:
        for line in lp.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            rid = str(ev.get("run_id") or "default")
            if run_id and rid != run_id:
                continue
            rec = log_by_run.setdefault(
                rid,
                {
                    "project": ev.get("project"),
                    "logged_calls": 0,
                    "cached_hits": 0,
                    "statuses": collections.Counter(),
                    "hosts": collections.Counter(),
                    "last_timestamp": "",
                    "last_issue": None,
                },
            )
            rec["logged_calls"] += 1
            if ev.get("cached"):
                rec["cached_hits"] += 1
            st_val = str(ev.get("status") or "unknown")
            rec["statuses"][st_val] += 1
            if ev.get("host"):
                rec["hosts"][ev["host"]] += 1
            ts = str(ev.get("timestamp") or "")
            if ts > rec["last_timestamp"]:
                rec["last_timestamp"] = ts
            if st_val != "ok":
                rec["last_issue"] = {
                    "status": st_val,
                    "host": ev.get("host"),
                    "reason": ev.get("reason"),
                    "timestamp": ts,
                }

    # Read run budget state files
    runs_dir = croot / "runs"
    runs_map: dict[str, dict[str, Any]] = {}
    if runs_dir.exists():
        for rf in sorted(runs_dir.glob("*.json")):
            data = _read_json_safe(rf)
            if not data:
                continue
            rid = str(data.get("run_id") or rf.stem)
            if run_id and rid != run_id:
                continue
            if project and log_by_run and rid not in log_by_run:
                continue
            runs_map[rid] = {
                "run_id": rid,
                "total": data.get("total", 0),
                "cap": data.get("cap"),
                "by_host": data.get("by_host") or {},
                "host_caps": data.get("host_caps") or {},
                "updated_at": data.get("updated_at") or "",
            }

    for rid, lrec in log_by_run.items():
        entry = runs_map.setdefault(
            rid,
            {"run_id": rid, "total": 0, "cap": None, "by_host": {}, "host_caps": {}, "updated_at": lrec["last_timestamp"]},
        )
        entry["project"] = lrec["project"]
        entry["logged_calls"] = lrec["logged_calls"]
        entry["cached_hits"] = lrec["cached_hits"]
        entry["statuses"] = dict(lrec["statuses"])
        entry["logged_hosts"] = dict(lrec["hosts"])
        entry["last_issue"] = lrec["last_issue"]
        if lrec["last_timestamp"] > (entry.get("updated_at") or ""):
            entry["updated_at"] = lrec["last_timestamp"]

    runs_sorted = sorted(runs_map.values(), key=lambda x: x.get("updated_at") or "", reverse=True)[:limit]

    # Active cooldowns
    cooldowns: list[dict[str, Any]] = []
    locks_dir = croot / "locks"
    if locks_dir.exists():
        for lf in sorted(locks_dir.glob("*.state.json")):
            data = _read_json_safe(lf)
            if not data:
                continue
            until = float(data.get("cooldown_until_ts", 0.0) or 0.0)
            if until > now:
                host = lf.name[: -len(".state.json")]
                until_iso = dt.datetime.fromtimestamp(until, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                cooldowns.append({
                    "host": host,
                    "cooldown_until": until_iso,
                    "remaining_sec": int(round(until - now)),
                    "reason": data.get("cooldown_reason"),
                })

    return {
        "project": project,
        "run_count": len(runs_sorted),
        "runs": runs_sorted,
        "active_cooldowns": cooldowns,
    }


def format_runs_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    if data["active_cooldowns"]:
        lines.append("Active host cooldowns:")
        for cd in data["active_cooldowns"]:
            lines.append(f"  - {cd['host']}: {cd['remaining_sec']}s left (until {cd['cooldown_until']}, reason={cd.get('reason')})")
    if not data["runs"]:
        lines.append("No fetch runs recorded.")
        return "\n".join(lines)
    lines.append(f"Fetch runs ({data['run_count']} shown):")
    for r in data["runs"]:
        cap_s = f"{r.get('total', 0)}/{r['cap']}" if r.get("cap") is not None else f"{r.get('total', 0)}/?"
        proj_s = f" [{r['project']}]" if r.get("project") else ""
        st_s = ", ".join(f"{k}={v}" for k, v in sorted((r.get("statuses") or {}).items()))
        hosts_s = ", ".join(f"{h}:{n}" for h, n in sorted((r.get("by_host") or {}).items()))
        lines.append(f"  - {r['run_id']}{proj_s}: budget {cap_s} | {r.get('updated_at', '')}")
        if hosts_s:
            lines.append(f"      hosts: {hosts_s}")
        if st_s:
            lines.append(f"      log:   {st_s} (cached={r.get('cached_hits', 0)})")
        if r.get("last_issue"):
            iss = r["last_issue"]
            lines.append(f"      last issue: [{iss['status']}] {iss.get('host')}: {iss.get('reason')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 5. Local policy & cached robots check (`gen policy`)
# ---------------------------------------------------------------------------

def check_policies(
    targets: list[str],
    *,
    blocked_hosts_path: Path | None = None,
    cache_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    config = archive_fetch.load_blocked_hosts(blocked_hosts_path, cache_root=croot)
    default_delay = float(config.get("default_min_delay_sec", archive_fetch.DEFAULT_MIN_DELAY_SEC))
    now = now_ts if now_ts is not None else time.time()

    results: list[dict[str, Any]] = []
    for raw in targets:
        has_scheme = "://" in raw
        has_path = has_scheme or ("/" in raw.strip().lstrip("/"))
        probe_url = raw if has_scheme else f"https://{raw.strip().lstrip('/')}"
        try:
            canon_url, scheme, host, port, parsed = archive_fetch.canonicalize_url(probe_url)
        except ValueError as exc:
            results.append({"input": raw, "valid": False, "error": str(exc)})
            continue

        matched_key, host_cfg = archive_fetch.match_host_policy(host, config)
        policy = host_cfg.get("policy", "allow") if host_cfg else "unknown"
        min_delay = float(host_cfg.get("min_delay_sec", default_delay)) if host_cfg else default_delay
        max_per_run = host_cfg.get("max_per_run") if host_cfg else None
        skip_robots = bool(host_cfg and host_cfg.get("skip_robots") is True)
        allowed_qs = host_cfg.get("allowed_query_substring") if host_cfg else None
        allowed_paths = host_cfg.get("allowed_path_prefixes") if host_cfg else None
        disallowed_paths = host_cfg.get("disallowed_path_prefixes") if host_cfg else None

        api_query_ok: bool | None = None
        if policy == "api_only" and has_scheme and allowed_qs:
            req_k, req_v = archive_fetch._parse_required_query_pair(allowed_qs, matched_key or host)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            api_query_ok = qs.get(req_k) == [req_v]

        path_policy_ok: bool | None = None
        path_policy_reason: str | None = None
        if has_path and (allowed_paths or disallowed_paths):
            path_policy_ok, path_policy_reason = archive_fetch.check_path_policy(parsed.path, host_cfg)

        robots_path = archive_fetch._robots_cache_path(scheme, host, port, croot)
        robots_info: dict[str, Any] = {"cached": False}
        if robots_path.exists():
            age_sec = max(0.0, now - robots_path.stat().st_mtime)
            text = robots_path.read_text(encoding="utf-8", errors="replace")
            if archive_fetch._is_html_response("", text.encode("utf-8", errors="replace")):
                robots_info = {"cached": True, "valid": False, "allowed": True, "age_hours": round(age_sec / 3600, 1)}
            else:
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(text.splitlines())
                allowed = all(rp.can_fetch(ua, canon_url) for ua in archive_fetch.ROBOTS_UAS)
                robots_info = {
                    "cached": True,
                    "valid": True,
                    "allowed": allowed,
                    "age_hours": round(age_sec / 3600, 1),
                    "fresh": age_sec < archive_fetch.ROBOTS_TTL_SEC,
                }

        _, state_path = archive_fetch._host_lock_paths(host, croot)
        cooldown_until = None
        if state_path.exists():
            st_data = _read_json_safe(state_path)
            if st_data:
                until = float(st_data.get("cooldown_until_ts", 0.0) or 0.0)
                if until > now:
                    cooldown_until = dt.datetime.fromtimestamp(until, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

        would_fetch = policy not in ("by_hand_only", "human_browser_only")
        would_browse = policy != "by_hand_only"
        if api_query_ok is False:
            would_fetch = False
            would_browse = False
        if path_policy_ok is False:
            would_fetch = False
            would_browse = False
        if not skip_robots and robots_info.get("cached") and robots_info.get("allowed") is False:
            would_fetch = False
            would_browse = False
        if cooldown_until is not None:
            would_fetch = False
            would_browse = False

        results.append({
            "input": raw,
            "valid": True,
            "host": host,
            "matched_host": matched_key,
            "policy": policy,
            "would_allow_fetch": would_fetch,
            "would_allow_browse": would_browse,
            "min_delay_sec": min_delay,
            "max_per_run": max_per_run,
            "skip_robots": skip_robots,
            "allowed_query_substring": allowed_qs,
            "api_query_ok": api_query_ok,
            "allowed_path_prefixes": allowed_paths,
            "disallowed_path_prefixes": disallowed_paths,
            "path_policy_ok": path_policy_ok,
            "path_policy_reason": path_policy_reason,
            "deceased_only": bool(host_cfg and host_cfg.get("deceased_only")),
            "strip_ssn": bool(host_cfg and host_cfg.get("strip_ssn")),
            "robots": robots_info,
            "cooldown_until": cooldown_until,
            "reason": (host_cfg or {}).get("reason"),
        })

    return {"results": results, "overrides_path": config.get("overrides_path")}


def clear_cooldowns(
    targets: list[str],
    *,
    cache_root: Path | None = None,
) -> dict[str, Any]:
    """Clear active host cooldowns for one or more hostnames or URLs."""
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    results: list[dict[str, Any]] = []
    for raw in targets:
        probe_url = raw if "://" in raw else f"https://{raw.strip().lstrip('/')}"
        try:
            _, _, host, _, _ = archive_fetch.canonicalize_url(probe_url)
        except ValueError as exc:
            results.append({"input": raw, "valid": False, "error": str(exc)})
            continue
        res = archive_fetch.clear_host_cooldown(host, cache_root=croot)
        results.append({"input": raw, "valid": True, **res})
    return {"results": results}


def format_policy_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    for r in data["results"]:
        if not r.get("valid"):
            lines.append(f"{r['input']}: INVALID ({r.get('error')})")
            continue
        if r["would_allow_fetch"]:
            verdict = "ALLOW"
        elif r.get("would_allow_browse"):
            verdict = "BROWSE_ONLY"
        else:
            verdict = "BLOCK"
        cap_s = f"max_per_run={r['max_per_run']}" if r.get("max_per_run") is not None else "no host cap"
        flags = []
        if r["deceased_only"]:
            flags.append("deceased_only")
        if r["strip_ssn"]:
            flags.append("strip_ssn")
        if r["skip_robots"]:
            flags.append("skip_robots")
        if r["allowed_query_substring"]:
            flags.append(f"requires:{r['allowed_query_substring']}")
        if r.get("allowed_path_prefixes"):
            flags.append("paths:" + ",".join(r["allowed_path_prefixes"]))
        if r.get("disallowed_path_prefixes"):
            flags.append("deny_paths:" + ",".join(r["disallowed_path_prefixes"]))
        flag_s = f" [{', '.join(flags)}]" if flags else ""
        lines.append(f"{r['host']} -> {verdict} (policy={r['policy']}, delay={r['min_delay_sec']}s, {cap_s}){flag_s}")
        if r["api_query_ok"] is False:
            lines.append(f"  query check: MISSING required {r['allowed_query_substring']}")
        if r.get("path_policy_ok") is False:
            lines.append(f"  path check:  BLOCKED ({r.get('path_policy_reason')})")
        rob = r["robots"]
        if rob.get("cached"):
            lines.append(f"  robots.txt:  cached ({rob.get('age_hours')}h old) -> {'allowed' if rob.get('allowed') else 'DISALLOWED'}")
        elif not r["skip_robots"] and r["policy"] not in ("by_hand_only", "human_browser_only"):
            lines.append("  robots.txt:  not cached yet (will check on first fetch)")
        if r["cooldown_until"]:
            lines.append(f"  cooldown:    active until {r['cooldown_until']}")
        if r.get("reason"):
            lines.append(f"  note:        {r['reason']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 6. Packet validation (`gen validate`)
# ---------------------------------------------------------------------------

def validate_packets(
    root: Path | str,
    packets: list[Path | str],
    *,
    force: bool = False,
) -> tuple[int, dict[str, Any]]:
    root_path = Path(root).resolve()
    results: list[dict[str, Any]] = []
    worst_rc = 0
    for pkt in packets:
        pkt_path = Path(pkt).expanduser().resolve()
        try:
            summary = apply_mod.apply_packet(
                root=root_path,
                packet_path=pkt_path,
                dry_run=True,
                force=force,
            )
            # Also verify any staged_files[].src exist and have valid image/PDF magic bytes.
            pkt_raw = json.loads(pkt_path.read_text(encoding="utf-8"))
            staged_errs: list[str] = []
            valid_media = {"jpg", "png", "gif", "webp", "tif", "bmp", "pdf"}
            for s in pkt_raw.get("new_sources") or []:
                if not isinstance(s, dict):
                    continue
                for idx, sf in enumerate(s.get("staged_files") or []):
                    if not isinstance(sf, dict):
                        continue
                    sp = Path(str(sf.get("src") or "")).expanduser()
                    if not sp.is_file():
                        staged_errs.append(f"staged_files[{idx}].src missing: {sp}")
                        continue
                    mk = archive_fetch.detect_media_kind(sp.read_bytes()[:2048])
                    if mk not in valid_media:
                        staged_errs.append(f"staged_files[{idx}].src invalid media ({mk or 'unknown'}): {sp}")
            if staged_errs:
                raise ValueError("; ".join(staged_errs))

            results.append({
                "packet": str(pkt_path),
                "status": "valid",
                "worker_id": summary.get("worker_id"),
                "minted": {k: len(v) for k, v in (summary.get("minted") or {}).items()},
                "updated_people": len(summary.get("updated_people") or []),
                "updated_families": len(summary.get("updated_families") or []),
                "merges": len(summary.get("merges") or []),
                "warnings": summary.get("warnings") or [],
            })
        except apply_mod.DuplicatePersonError as exc:
            worst_rc = max(worst_rc, 2)
            results.append({
                "packet": str(pkt_path),
                "status": "duplicate",
                "error": str(exc),
                "duplicates": exc.duplicates,
            })
        except Exception as exc:
            worst_rc = 1 if worst_rc == 0 else worst_rc
            results.append({
                "packet": str(pkt_path),
                "status": "invalid",
                "error": str(exc),
            })
    return worst_rc, {
        "valid_count": sum(1 for r in results if r["status"] == "valid"),
        "total_count": len(results),
        "results": results,
    }


# ---------------------------------------------------------------------------
# 7. Cache inspection & safe derived cleanup (`gen cache`)
# ---------------------------------------------------------------------------

def get_cache_status(
    *,
    project: str | None = None,
    cache_root: Path | None = None,
) -> dict[str, Any]:
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    global_dirs = {}
    for name in ("runs", "robots", "locks"):
        b = dir_size_bytes(croot / name)
        global_dirs[name] = {"bytes": b, "human": human_bytes(b)}

    projects: dict[str, dict[str, Any]] = {}
    if croot.exists():
        wanted = archive_fetch._sanitize_name(project) if project else None
        for child in sorted(croot.iterdir()):
            if not child.is_dir() or child.name in ("runs", "robots", "locks"):
                continue
            if wanted and child.name != wanted:
                continue
            raw_b = dir_size_bytes(child / "raw-archive")
            der_b = dir_size_bytes(child / "derived")
            pkt_b = dir_size_bytes(child / "packets")
            tot_b = dir_size_bytes(child)
            projects[child.name] = {
                "path": str(child),
                "total_bytes": tot_b,
                "total_human": human_bytes(tot_b),
                "raw_archive_bytes": raw_b,
                "raw_archive_human": human_bytes(raw_b),
                "derived_bytes": der_b,
                "derived_human": human_bytes(der_b),
                "packets_bytes": pkt_b,
                "packets_human": human_bytes(pkt_b),
            }

    total_bytes = dir_size_bytes(croot)
    return {
        "cache_root": str(croot),
        "exists": croot.exists(),
        "total_bytes": total_bytes,
        "total_human": human_bytes(total_bytes),
        "global": global_dirs,
        "projects": projects,
    }


def clean_derived_cache(
    *,
    project: str | None = None,
    older_than_days: float | None = None,
    dry_run: bool = False,
    cache_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Prune ONLY regenerable files under <cache_root>/<project>/derived/ (preserves fetch-log.jsonl)."""
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    now = now_ts if now_ts is not None else time.time()
    cutoff = (now - older_than_days * 86400.0) if older_than_days is not None else None

    targets: list[Path] = []
    if croot.exists():
        wanted = archive_fetch._sanitize_name(project) if project else None
        for child in sorted(croot.iterdir()):
            if not child.is_dir() or child.name in ("runs", "robots", "locks"):
                continue
            if wanted and child.name != wanted:
                continue
            der = child / "derived"
            if not der.exists():
                continue
            for f in sorted(der.rglob("*")):
                if not f.is_file():
                    continue
                if f.name == "fetch-log.jsonl":
                    continue
                if cutoff is not None and f.stat().st_mtime > cutoff:
                    continue
                targets.append(f)

    freed_bytes = 0
    removed: list[str] = []
    for f in targets:
        try:
            sz = f.stat().st_size
            if not dry_run:
                f.unlink()
            freed_bytes += sz
            removed.append(str(f))
        except OSError:
            pass

    if not dry_run and croot.exists():
        # Clean empty subdirectories inside derived/
        wanted = archive_fetch._sanitize_name(project) if project else None
        for child in sorted(croot.iterdir()):
            if not child.is_dir() or child.name in ("runs", "robots", "locks"):
                continue
            if wanted and child.name != wanted:
                continue
            der = child / "derived"
            if der.exists():
                for d in sorted((p for p in der.rglob("*") if p.is_dir()), reverse=True):
                    try:
                        d.rmdir()
                    except OSError:
                        pass

    return {
        "dry_run": dry_run,
        "project": project or "all",
        "older_than_days": older_than_days,
        "removed_count": len(removed),
        "freed_bytes": freed_bytes,
        "freed_human": human_bytes(freed_bytes),
    }


def format_cache_text(info: dict[str, Any]) -> str:
    lines = [f"Cache root: {info['cache_root']} ({info['total_human']})"]
    g = info["global"]
    lines.append(
        f"  global: runs={g['runs']['human']}, robots={g['robots']['human']}, locks={g['locks']['human']}"
    )
    if not info["projects"]:
        lines.append("  projects: none")
    else:
        for slug, p in sorted(info["projects"].items()):
            lines.append(
                f"  {slug}: {p['total_human']} (raw={p['raw_archive_human']}, derived={p['derived_human']}, packets={p['packets_human']})"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 8. Query output formatters (`gen query --format table|csv`)
# ---------------------------------------------------------------------------

def format_query_table(rows: list[dict[str, Any]], max_col_width: int = 72) -> str:
    if not rows:
        return "(0 rows)"
    cols: list[str] = []
    seen: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                cols.append(k)

    def _cell(val: Any) -> str:
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            s = json.dumps(val, ensure_ascii=False)
        else:
            s = str(val)
        s = s.replace("\n", " ")
        if len(s) > max_col_width:
            s = s[: max_col_width - 1] + "…"
        return s

    grid = [[_cell(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), max((len(row[i]) for row in grid), default=0)) for i, c in enumerate(cols)]
    hdr = " | ".join(c.ljust(widths[i]) for i, c in enumerate(cols))
    sep = "-+-".join("-" * widths[i] for i in range(len(cols)))
    body = [" | ".join(row[i].ljust(widths[i]) for i in range(len(cols))) for row in grid]
    return "\n".join([hdr, sep, *body, f"({len(rows)} row{'s' if len(rows) != 1 else ''})"])


def format_query_csv(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    cols: list[str] = []
    seen: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                cols.append(k)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        flat = {
            c: (json.dumps(r.get(c), ensure_ascii=False) if isinstance(r.get(c), (dict, list)) else r.get(c))
            for c in cols
        }
        w.writerow(flat)
    return buf.getvalue()
