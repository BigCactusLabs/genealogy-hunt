#!/usr/bin/env python3
"""Unified CLI for the `genealogy-hunt` toolkit (v2).

Core inspection & workflow subcommands:
    gen status   [--root <dir>] [--project <slug>] [--json]
    gen orient   [--root <dir>] [--project <slug>] [--max-gen N] [--json]
    gen packets  [packet.json...] [--latest N] [--root <dir>] [--no-validate] [--json]
    gen scaffold <spec.json | -> [--root <dir>] [--overwrite] [--json]
    gen show     <ID...> [--root <dir>] [--json]
    gen find     <pattern> [--root <dir>] [--type ...] [--limit 30] [--json]
    gen query    "<SQL>" [--root <dir>] [--engine auto|duckdb|sqlite] [--format json|table|csv]
    gen validate <packet.json...> [--root <dir>] [--force] [--json]
    gen apply    <packet.json...> [--root <dir>] [--dry-run] [--force] [--rebuild]
    gen rebuild  [--root <dir>] [--clean] [--omit-living] [--out <dir>] [--no-export] [--with-gdz]
    gen audit    [--root <dir>] [--check] [--json]
    gen build    [--root <dir>] [--clean] [--out <dir>]
    gen export   [--root <dir>] [--format ged|ged7|ged551|gdz|all] [--clean] [--omit-living] [--out <dir>]

Archive, imaging, OCR & ops subcommands:
    gen fetch    <url> ...
    gen scan     reels|reel-meta|fetch-leaves|crop|montage|strips|info|soundex|dm-soundex ...
    gen ocr      --hand print|script ...
    gen policy   <host-or-url...> [--json]
    gen runs     [--project <slug>] [--run-id <id>] [--limit 20] [--json]
    gen cache    [status|clean] [--project <slug>] [--derived] [--older-than-days N] [--dry-run] [--json]
    gen doctor   [--root <dir>] [--json]
    gen init     --root <dir> [--project <slug>] --title <title> --proband <name> [--submitter <name>] [--force]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply as apply_mod
import audit as audit_mod
import cli_ops
import export_gedcom as export_mod
import store as store_mod
import wave_ops


_PASSTHROUGH_SCRIPTS = {
    "fetch": "archive_fetch.py",
    "scan": "census_scan.py",
    "ocr": "ocr_guard.py",
}


def _delegate_script(script_name: str, args: list[str]) -> int:
    script_path = SCRIPTS_DIR / script_name
    if not script_path.exists():
        print(
            f"error: delegate script not found: {script_path}",
            file=sys.stderr,
        )
        return 2
    proc = subprocess.run([sys.executable, str(script_path), *args], check=False)
    return proc.returncode


def _check_playwright_core(root: Path | None = None) -> dict[str, Any]:
    node_bin = shutil.which("node")
    if not node_bin:
        return {"available": False, "detail": "node not found"}
    cwd = str(root) if (root and root.exists()) else None
    proc = subprocess.run(
        [
            node_bin,
            "-e",
            "try { console.log(require.resolve('playwright-core')); } catch (e) { process.exit(1); }",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return {"available": True, "path": proc.stdout.strip()}
    candidates: list[Path] = []
    if root:
        candidates.append(root / "node_modules" / "playwright-core")
    candidates.extend([
        Path.home() / ".npm-global" / "lib" / "node_modules" / "playwright-core",
        Path("/opt/homebrew/lib/node_modules/playwright-core"),
        Path("/usr/local/lib/node_modules/playwright-core"),
        Path("/opt/homebrew/lib/node_modules/@playwright/mcp/node_modules/playwright-core"),
    ])
    for cand in candidates:
        if cand.exists():
            return {"available": True, "path": str(cand)}
    return {"available": False, "detail": "playwright-core not resolvable by node"}


def _run_build_site(
    root: Path,
    *,
    clean: bool = False,
    out: Path | None = None,
    capture: bool = False,
) -> tuple[int, Any]:
    root_resolved = root.resolve()
    fwd = ["--root", str(root_resolved)]
    if clean:
        fwd.append("--clean")
    if out:
        fwd.extend(["--out", str(Path(out).resolve())])
    elif clean:
        fwd.extend(["--out", str(root_resolved / "exports" / "clean")])
    script_path = SCRIPTS_DIR / "build_site.py"
    if not script_path.exists():
        print(f"error: delegate script not found: {script_path}", file=sys.stderr)
        return 2, None
    if not capture:
        proc = subprocess.run([sys.executable, str(script_path), *fwd], check=False)
        return proc.returncode, None
    proc = subprocess.run([sys.executable, str(script_path), *fwd], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        if proc.stderr:
            print(proc.stderr, end="", file=sys.stderr)
        elif proc.stdout:
            print(proc.stdout, end="", file=sys.stderr)
        return proc.returncode, None
    out_text = proc.stdout.strip()
    try:
        parsed = json.loads(out_text) if out_text else "ok"
    except json.JSONDecodeError:
        parsed = out_text or "ok"
    return 0, parsed


def _cmd_init(args: argparse.Namespace) -> int:
    root_resolved = Path(args.root).resolve()
    project_slug = args.project or root_resolved.name
    try:
        st = store_mod.init_project(
            root=root_resolved,
            project=project_slug,
            title=args.title,
            proband_name=args.proband,
            submitter=args.submitter or "",
            force=args.force,
        )
    except FileExistsError as exc:
        print(f"init failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "status": "initialized",
                "root": str(st.root),
                "project": st.meta["project"],
                "title": st.meta["title"],
                "proband_id": st.meta["proband_id"],
            },
            indent=2,
        )
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        info = cli_ops.get_project_status(args.root, project=args.project)
    except Exception as exc:
        print(f"status failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
    else:
        print(cli_ops.format_status_text(info))
    return 0


def _cmd_orient(args: argparse.Namespace) -> int:
    try:
        data = wave_ops.build_orient_data(args.root, max_gen=args.max_gen, project=args.project)
    except Exception as exc:
        print(f"orient failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(wave_ops.format_orient(data))
    return 0


def _cmd_packets(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    files = wave_ops.resolve_packet_paths(root, args.packets, latest=args.latest, project=args.project)
    if not files:
        print("No packet files matched. Pass packet paths or --latest N.", file=sys.stderr)
        return 1
    results = []
    for f in files:
        if not f.is_file():
            print(f"error: packet not found: {f}", file=sys.stderr)
            continue
        results.append(wave_ops.summarize_packet_file(f, root, run_validate=not args.no_validate))
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for info in results:
            print(wave_ops.format_packet_summary(info))
            print()
    return 0


def _cmd_scaffold(args: argparse.Namespace) -> int:
    raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
    try:
        spec = json.loads(raw)
        res = wave_ops.scaffold_wave(
            spec,
            args.root,
            overwrite=args.overwrite,
            project_override=args.project,
        )
    except (ValueError, FileExistsError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"Scaffolded {len(res['run_paths'])} legs for {res['project']} in {res['scratchpad']}")
        print("\nManifest batch JSON:")
        print(json.dumps(res["manifest_batch"]))
        print("\nDispatch wave command:")
        print(res["dispatch_command"])
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    try:
        data = cli_ops.show_records(args.root, args.ids)
    except Exception as exc:
        print(f"show failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(cli_ops.format_show_text(data))
    return 0 if data["items"] else 1


def _cmd_find(args: argparse.Namespace) -> int:
    try:
        data = cli_ops.find_records(args.root, args.pattern, kind=args.type, limit=args.limit)
    except Exception as exc:
        print(f"find failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(cli_ops.format_find_text(data))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    rc, report = cli_ops.validate_packets(args.root, args.packets, force=args.force)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for r in report["results"]:
            if r["status"] == "valid":
                minted_s = ", ".join(f"{k}={v}" for k, v in r["minted"].items() if v)
                warn_s = f" ({len(r['warnings'])} warnings)" if r["warnings"] else ""
                print(f"OK   {r['packet']} [{minted_s or 'updates only'}]{warn_s}")
            else:
                print(f"FAIL {r['packet']} ({r['status']}): {r['error']}", file=sys.stderr)
    return rc


def _cmd_apply(args: argparse.Namespace) -> int:
    packets: list[Path] = list(args.packets)
    summaries: list[dict[str, Any]] = []
    for pkt in packets:
        try:
            summary = apply_mod.apply_packet(
                root=args.root,
                packet_path=pkt,
                dry_run=args.dry_run,
                force=args.force,
            )
        except apply_mod.DuplicatePersonError as exc:
            print(f"{pkt}: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"apply failed ({pkt}): {exc}", file=sys.stderr)
            return 1
        summaries.append(summary)

    output: dict[str, Any] = (
        summaries[0]
        if len(summaries) == 1
        else {
            "dry_run": args.dry_run,
            "applied_count": len(summaries),
            "packets": summaries,
            "totals": summaries[-1]["totals"],
        }
    )

    if args.rebuild and not args.dry_run:
        audit_rc, _, audit_md = audit_mod.run_audit(root=args.root, strict_check=True)
        if audit_rc != 0:
            print(audit_md, end="" if audit_md.endswith("\n") else "\n", file=sys.stderr)
            return audit_rc
        build_rc, build_info = _run_build_site(Path(args.root), clean=False, out=None, capture=True)
        if build_rc != 0:
            return build_rc
        exp_res = export_mod.export_gedcom(root=args.root, fmt="ged", clean=False)
        output["rebuild"] = {"audit": "ok", "build": build_info, "export": exp_res["outputs"]}

    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def _cmd_rebuild(args: argparse.Namespace) -> int:
    root_path = Path(args.root).resolve()
    audit_rc, _, audit_md = audit_mod.run_audit(root=root_path, strict_check=True)
    if audit_rc != 0:
        print(audit_md, end="" if audit_md.endswith("\n") else "\n", file=sys.stderr)
        return audit_rc
    if not args.json:
        print(audit_md.strip())

    build_rc, build_info = _run_build_site(root_path, clean=args.clean, out=args.out, capture=args.json)
    if build_rc != 0:
        return build_rc

    exp_res: dict[str, Any] | None = None
    if not args.no_export:
        fmt = "all" if args.with_gdz else "ged"
        try:
            exp_res = export_mod.export_gedcom(
                root=root_path,
                fmt=fmt,
                clean=args.clean,
                omit_living=args.omit_living,
                out_dir=args.out,
            )
        except Exception as exc:
            print(f"export failed: {exc}", file=sys.stderr)
            return 1

    payload = {
        "status": "ok",
        "root": str(root_path),
        "clean": args.clean,
        "audit": "ok",
        "build": build_info if args.json else "ok",
        "export": exp_res["outputs"] if exp_res else None,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif exp_res:
        print("export: " + ", ".join(f"{k}={v}" for k, v in exp_res["outputs"].items()))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    code, report, markdown = audit_mod.run_audit(root=args.root, strict_check=args.check)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        stream = sys.stderr if (args.check and code != 0) else sys.stdout
        print(markdown, end="" if markdown.endswith("\n") else "\n", file=stream)
    return code


def _cmd_export(args: argparse.Namespace) -> int:
    try:
        result = export_mod.export_gedcom(
            root=args.root,
            fmt=args.format,
            clean=args.clean,
            omit_living=args.omit_living,
            out_dir=args.out,
        )
    except Exception as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    rc, _ = _run_build_site(Path(args.root), clean=args.clean, out=args.out)
    return rc


def _cmd_query(args: argparse.Namespace) -> int:
    try:
        rows = store_mod.run_duckdb_query(root=args.root, sql=args.sql, engine=args.engine)
    except Exception as exc:
        print(f"query failed: {exc}", file=sys.stderr)
        return 1
    if args.format == "table":
        print(cli_ops.format_query_table(rows))
    elif args.format == "csv":
        print(cli_ops.format_query_csv(rows), end="")
    else:
        print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    data = cli_ops.inspect_runs(project=args.project, run_id=args.run_id, limit=args.limit)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(cli_ops.format_runs_text(data))
    return 0


def _cmd_policy(args: argparse.Namespace) -> int:
    try:
        data = cli_ops.check_policies(args.targets)
    except Exception as exc:
        print(f"policy check failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(cli_ops.format_policy_text(data))
    return 0 if all(r.get("valid") for r in data["results"]) else 1


def _cmd_cache(args: argparse.Namespace) -> int:
    action = args.action or "status"
    if action == "status":
        info = cli_ops.get_cache_status(project=args.project)
        if args.json:
            print(json.dumps(info, indent=2, ensure_ascii=False))
        else:
            print(cli_ops.format_cache_text(info))
        return 0
    if action == "clean":
        if not args.derived:
            print(
                "error: pass --derived to prune regenerable derived crops/montages/OCR cache "
                "(raw-archive/, packets/, and fetch-log.jsonl are always preserved).",
                file=sys.stderr,
            )
            return 2
        res = cli_ops.clean_derived_cache(
            project=args.project,
            older_than_days=args.older_than_days,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            prefix = "[dry-run] Would remove" if res["dry_run"] else "Removed"
            print(f"{prefix} {res['removed_count']} derived cache file(s), freeing {res['freed_human']} (project={res['project']}).")
        return 0
    print(f"error: unknown cache action {action!r}", file=sys.stderr)
    return 2


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    local_ocr_bin = shutil.which("local-ocr")
    duckdb_bin = store_mod._find_duckdb_bin()
    node_bin = shutil.which("node")
    installed_models = sorted(audit_mod.detect_installed_vlm_models())
    pw = _check_playwright_core(root)

    cache_dir = Path.home() / ".cache" / "genealogy"
    cache_bytes = cli_ops.dir_size_bytes(cache_dir)
    git_status = cli_ops._git_summary(root)

    info = {
        "root": str(root),
        "has_canonical_data": (root / "data" / "meta.json").exists(),
        "tools": {
            "local-ocr": local_ocr_bin,
            "vlm_models": installed_models,
            "kurrent_installed": "kurrent" in installed_models,
            "heritage_installed": "heritage" in installed_models,
            "duckdb": duckdb_bin,
            "node": node_bin,
            "playwright_core": pw,
        },
        "git": git_status,
        "cache": {
            "path": str(cache_dir),
            "exists": cache_dir.exists(),
            "size_bytes": cache_bytes,
            "size_human": cli_ops.human_bytes(cache_bytes),
        },
    }

    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(f"genealogy-hunt doctor ({root})")
        print(f"  canonical data/:  {'present' if info['has_canonical_data'] else 'not initialized'}")
        print(f"  local-ocr:        {local_ocr_bin or 'MISSING'}")
        print(f"  VLM OCR models:   {', '.join(installed_models) if installed_models else 'none detected'}")
        print(f"  duckdb:           {duckdb_bin or 'MISSING (will fall back to sqlite)'}")
        print(f"  node:             {node_bin or 'MISSING'}")
        print(
            f"  playwright-core:  {pw.get('path') if pw['available'] else 'MISSING (' + pw.get('detail', '') + ')'}"
        )
        if git_status["is_git_repo"]:
            state = "clean" if git_status["clean"] else f"{git_status['dirty_count']} modified/untracked"
            print(f"  git status:       {state}")
        else:
            print("  git status:       not a git repository")
        print(f"  cache dir:        {cache_dir} ({info['cache']['size_human']})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gen", description="genealogy-hunt canonical toolkit CLI (v2)")
    sub = ap.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="One-shot project dashboard (counts, open leaves, runs, cache, git)")
    p_status.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_status.add_argument("--project", default=None, help="Override project slug for cache/run lookup")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=_cmd_status)

    p_orient = sub.add_parser("orient", help="Compact (~2-3 KB) wave-planning summary (cooldowns, tentative links, gaps, open cursors)")
    p_orient.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_orient.add_argument("--project", default=None, help="Override project slug")
    p_orient.add_argument("--max-gen", type=int, default=7, help="Highest ancestor generation to list gaps for (default: 7)")
    p_orient.add_argument("--json", action="store_true", help="Emit JSON output")
    p_orient.set_defaults(func=_cmd_orient)

    p_pkts = sub.add_parser("packets", help="Compact (~1-2 KB/packet) Lead triage summary of worker Finding Packets and crop paths")
    p_pkts.add_argument("packets", nargs="*", help="Packet file paths or globs")
    p_pkts.add_argument("--latest", type=int, default=0, help="Summarize the N newest packets in ~/.cache/genealogy/<project>/packets/")
    p_pkts.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_pkts.add_argument("--project", default=None, help="Override project slug for --latest")
    p_pkts.add_argument("--no-validate", action="store_true", help="Skip dry-run validation")
    p_pkts.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pkts.set_defaults(func=_cmd_packets)

    p_scaf = sub.add_parser("scaffold", help="Generate Seatbelt .run.json + standing-clause briefs + manifest batch from a wave spec JSON")
    p_scaf.add_argument("spec", help="Path to wave spec JSON file (or '-' for stdin)")
    p_scaf.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_scaf.add_argument("--project", default=None, help="Override project slug")
    p_scaf.add_argument("--overwrite", action="store_true", help="Overwrite existing brief/run.json files")
    p_scaf.add_argument("--json", action="store_true", help="Emit JSON output")
    p_scaf.set_defaults(func=_cmd_scaffold)

    p_show = sub.add_parser("show", help="Display formatted dossier/record for IDs (P-, F-, S-, Q-, D-, C-, A-)")
    p_show.add_argument("ids", nargs="+", help="Entity IDs or legacy Ahnentafel shorthand (e.g. P-0008, Q-0014, A-8)")
    p_show.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_show.add_argument("--json", action="store_true", help="Emit JSON output")
    p_show.set_defaults(func=_cmd_show)

    p_find = sub.add_parser("find", help="Search people, sources, searches, associates, and decisions")
    p_find.add_argument("pattern", help="Case-insensitive substring or regex pattern")
    p_find.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_find.add_argument(
        "--type",
        choices=["all", "people", "sources", "searches", "associates", "decisions"],
        default="all",
        help="Restrict search to a single entity type",
    )
    p_find.add_argument("--limit", type=int, default=30, help="Max matches to display (default: 30)")
    p_find.add_argument("--json", action="store_true", help="Emit JSON output")
    p_find.set_defaults(func=_cmd_find)

    p_query = sub.add_parser("query", help="Run ad-hoc SQL over data/ views via DuckDB or SQLite")
    p_query.add_argument("sql", help="SQL query (views: people, families, sources, claims, decisions, searches, associates)")
    p_query.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_query.add_argument("--engine", choices=["auto", "duckdb", "sqlite"], default="auto")
    p_query.add_argument("--format", choices=["json", "table", "csv"], default="json", help="Output format (default: json)")
    p_query.set_defaults(func=_cmd_query)

    p_val = sub.add_parser("validate", help="Read-only schema, reference, privacy & duplicate check for Finding Packets")
    p_val.add_argument("packets", nargs="+", type=Path, help="One or more worker Finding Packet JSON paths")
    p_val.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_val.add_argument("--force", action="store_true", help="Ignore potential duplicate new people")
    p_val.add_argument("--json", action="store_true", help="Emit JSON output")
    p_val.set_defaults(func=_cmd_validate)

    p_apply = sub.add_parser("apply", help="Validate and apply one or more Finding Packets to data/")
    p_apply.add_argument("packets", nargs="+", type=Path, help="One or more worker Finding Packet JSON paths")
    p_apply.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_apply.add_argument("--dry-run", action="store_true", help="Validate and report without writing")
    p_apply.add_argument("--force", action="store_true", help="Allow potential duplicate new people")
    p_apply.add_argument("--rebuild", action="store_true", help="Run audit --check, build, and GEDCOM export after applying")
    p_apply.set_defaults(func=_cmd_apply)

    p_reb = sub.add_parser("rebuild", help="Run audit --check, build site/docs, and export text GEDCOMs in one command")
    p_reb.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_reb.add_argument("--clean", action="store_true", help="Build and export clean redacted views to exports/clean/")
    p_reb.add_argument("--omit-living", action="store_true", help="Omit living people from GEDCOM exports")
    p_reb.add_argument("--out", type=Path, default=None, help="Explicit output directory")
    p_reb.add_argument("--no-export", action="store_true", help="Skip GEDCOM export (audit + build only)")
    p_reb.add_argument("--with-gdz", action="store_true", help="Also generate the bundled GEDZip (.gdz) media archive")
    p_reb.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_reb.set_defaults(func=_cmd_rebuild)

    p_audit = sub.add_parser("audit", help="Run integrity, chronology, census-gap, and search audits")
    p_audit.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_audit.add_argument("--check", action="store_true", help="Hard integrity checks only (exit 1 on errors)")
    p_audit.add_argument("--json", action="store_true", help="Emit full audit report as JSON")
    p_audit.set_defaults(func=_cmd_audit)

    p_build = sub.add_parser("build", help="Build interactive tree.html and markdown summaries")
    p_build.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_build.add_argument("--clean", action="store_true", help="Clean public build with physical privacy redaction")
    p_build.add_argument("--out", type=Path, default=None, help="Output directory (defaults to exports/clean/ for --clean)")
    p_build.set_defaults(func=_cmd_build)

    p_export = sub.add_parser("export", help="Export GEDCOM 7.0.18, GEDCOM 5.5.1, and/or GEDZip (.gdz)")
    p_export.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_export.add_argument(
        "--format",
        choices=["ged", "ged7", "ged551", "gdz", "all"],
        default="ged",
        help="Output format (default: ged = tree-ged7.ged + tree-551.ged; use gdz or all to include media zip)",
    )
    p_export.add_argument("--clean", action="store_true", help="Physically redact living people and exclude private media/sources")
    p_export.add_argument("--omit-living", action="store_true", help="Omit living people entirely")
    p_export.add_argument("--out", type=Path, default=None, help="Output directory (defaults to exports/ or exports/clean/ for --clean)")
    p_export.set_defaults(func=_cmd_export)

    p_runs = sub.add_parser("runs", help="Inspect fetch run budgets, fetch-log stats, and active cooldowns")
    p_runs.add_argument("--project", default=None, help="Filter to a single project slug")
    p_runs.add_argument("--run-id", default=None, help="Filter to a specific run_id")
    p_runs.add_argument("--limit", type=int, default=20, help="Max runs to show (default: 20)")
    p_runs.add_argument("--json", action="store_true", help="Emit JSON output")
    p_runs.set_defaults(func=_cmd_runs)

    p_pol = sub.add_parser("policy", help="Check host policy, cached robots.txt, and cooldowns without network calls")
    p_pol.add_argument("targets", nargs="+", help="Hostnames or full URLs to inspect")
    p_pol.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pol.set_defaults(func=_cmd_policy)

    p_cache = sub.add_parser("cache", help="Inspect or safely prune regenerable derived cache under ~/.cache/genealogy/")
    p_cache.add_argument("action", nargs="?", choices=["status", "clean"], default="status")
    p_cache.add_argument("--project", default=None, help="Target a single project slug")
    p_cache.add_argument("--derived", action="store_true", help="Required for clean: remove derived crops/montages/OCR only")
    p_cache.add_argument("--older-than-days", type=float, default=None, help="Only prune derived files older than N days")
    p_cache.add_argument("--dry-run", action="store_true", help="Show what clean would remove without deleting")
    p_cache.add_argument("--json", action="store_true", help="Emit JSON output")
    p_cache.set_defaults(func=_cmd_cache)

    # Passthrough subcommands registered here so `gen --help` documents every command.
    sub.add_parser("fetch", help="Tool-enforced HTTP archive fetcher (see `gen fetch --help`)")
    sub.add_parser("scan", help="Census/Soundex reels, leaves, crops, montages, strips & info (see `gen scan --help`)")
    sub.add_parser("ocr", help="Guardrailed local-ocr print/script HTR with bounded VLM batching (see `gen ocr --help`)")

    p_init = sub.add_parser("init", help="Initialize a new canonical genealogy project")
    p_init.add_argument("--root", type=Path, required=True, help="Project root directory")
    p_init.add_argument("--project", default=None, help="Project slug (defaults to root directory name)")
    p_init.add_argument("--title", required=True, help="Human-readable project title")
    p_init.add_argument("--proband", required=True, help="Proband full name")
    p_init.add_argument("--submitter", default="", help="Submitter name (defaults to proband)")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing initialized project")
    p_init.set_defaults(func=_cmd_init)

    p_doc = sub.add_parser("doctor", help="Inspect local tools, VLM OCR models, playwright-core, git status, and cache")
    p_doc.add_argument("--root", type=Path, default=Path.cwd(), help="Project root directory")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_doc.set_defaults(func=_cmd_doctor)

    return ap


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in _PASSTHROUGH_SCRIPTS:
        return _delegate_script(_PASSTHROUGH_SCRIPTS[raw[0]], raw[1:])

    ap = build_parser()
    args = ap.parse_args(raw)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
