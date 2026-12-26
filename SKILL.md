---
name: genealogy-hunt
description: Tool-enforced, backward-only genealogy research toolkit with canonical JSON/JSONL records, finding-packet ingestion, rate-limited fetching, census/Soundex scanning, local OCR/HTR guardrails, SQLite/DuckDB auditing, interactive tree site, and GEDCOM 7.0/5.5.1 exports.
---

# genealogy-hunt

Backward-first family-history toolkit for Antigravity, Claude Code, and Codex. One Git-tracked `data/` directory is the single source of truth; views (`tree.html`, `genealogy.md`, `associates.md`, `human-handoff.md`, `exports/`) and `.gen/index.sqlite` are built deterministically. Resolve script and reference paths relative to `<SKILL_DIR>`.

Read before running a research wave:
- `references/schema.md` — canonical entities & Finding Packet contract
- `references/archives.md` — direct APIs, Archive.org/LOC/Google News quirks, regional playbooks
- `references/blocked-hosts.json` — machine-enforced host policies (edit here, not in prose)
- `references/local-ocr.md` — print vs script HTR model matrix (`kurrent`, `heritage`, `chandra`, `fast`)

## Hard Boundaries vs. Tunable Defaults

**Keep strict:**
1. **Strictly backward-first.** Trace ancestors back from the proband. List siblings/children only to reconstruct a parent's household or recover a parent's maiden name/burial lot — never research collateral lines forward.
2. **Separate Claim, Decision, and Conclusion.** Raw assertions go to `claims.jsonl` (source-level); identity/link/merge/split rulings go to `decisions.jsonl` (adjudication-level); accepted state lands in `people/` and `families/` only via `gen apply`.
3. **Two-axis evidence grading.** Record `source_class` (`original|derivative|authored|unknown`), `info_class` (`primary|secondary|indeterminate`), and `read_method` (`image|ocr|text|index|database|oral|unknown`). OCR/HTR is always a locator/draft (`ocr_only`) until confirmed visually on a tight crop.
4. **Living-Person & SSN Firewall.** Any person without `DEAT`/`BURI` whose earliest birth/baptism is within **110 years** (or `status: "living"`) must have `living: true`. Never run web searches on living people, never store private addresses/phones/emails/SSNs, and set `mentions_living: true|false|"unknown"` on every source and file. `--clean` exports physically drop every source/file unless `mentions_living === false`.
5. **Tool-enforced access.** Route archive downloads, JS-rendered discovery, census sweeps, and local OCR through `gen fetch`, `gen browse`, `gen scan`, and `gen ocr` so `by_hand_only`, `api_only`, `robots.txt` (`genealogy-hunt` / `*`), rate gates, challenge stops, SSN redaction, and `--hand print|script` stay enforced.
6. **One writer.** Workers NEVER edit `data/`, create parallel ad-hoc note/tracking folders, or run LLM dossier compilers. Every worker emits **one** Finding Packet JSON (`~/.cache/genealogy/<project>/packets/<task>.packet.json`); only the lead runs `gen apply`.

**Tunable per wave (no need to be rigid when the user wants a bigger sweep):**
- Worker count, `--max-pages`, `--max-requests`, and `--max-host-requests` are starting defaults, not permanent limits. When the user approves a larger wave, pass higher `--max-requests` / `--max-host-requests` on a fresh `--run-id` rather than editing shared defaults under `~/.local/share/genealogy-hunt`.
- Ask before editing files in `~/.local/share/genealogy-hunt` (such as `references/blocked-hosts.json`), since changes there affect every genealogy repo. For machine-local operator host rulings, place overrides in `~/.cache/genealogy/host-overrides.json` (`{"hosts": {...}}`), which `gen fetch` and `gen policy` merge automatically on top of `references/blocked-hosts.json`.

## Workflow

1. **Orient in one call (stay under ~10K context):** `gen orient --root <proj> [--max-incomplete 25] [--branch P-XXXX|A-N]` prints a compact (~2–3 KB) wave-planning sheet (latest commit/log, counts, active cooldowns, direct-line tentative links, partial/low-source/census-gap ancestors, and non-superseded actionable `incomplete` cursors; pass `--max-incomplete 0` for the full list) — do NOT read huge `README.md` / `human-handoff.md` files in full just to plan a wave. Use `gen status --root <proj>` for run/cache summaries, `gen show P-0008 Q-0014` (or `A-8`) for targeted dossiers, `gen find "<term>"` to search, `gen policy <url-or-host> [--clear-cooldown]` to check host rules or clear stale cooldowns, and `gen runs --project <slug>` for fetch budgets.
2. **Bootstrap (new projects):** `gen init --root <proj> --project <slug> --title "..." --proband "..."` — creates `data/`, `sources/`, `exports/`, `research-logs/`, and `.gitignore`. External raw downloads and derived OCR/montages stay in `~/.cache/genealogy/<project>/`.
3. **Bounded Research Waves (2–3 concurrent workers by default):** Partition by distinct archive/host seam. Give each worker a task-typed cap (e.g., `--max-requests 80`, `--max-pages 30`, tight `--region` crops; override per-host defaults with `--max-host-requests <N>` on a fresh `--run-id` when approved) and require a `resume_cursor` on any `blocked` or `incomplete` search (enforced on apply).
   - Fetch URLs: `gen fetch "<url>" --project <slug> --run-id <id> --max-requests 150 [--max-host-requests <H>] [-o <file>] [--deceased-verified | --person-id P-XXXX --root <proj>]` (exit `3` = blocked/human handoff or sandbox proxy denial, `4` = budget cap; checks `genealogy-hunt`/`*` in `robots.txt`, treats non-challenge `/robots.txt` 403/HTML fallbacks politely without 24h lockouts, uses 5m soft cooldown on `http_403` and 1h cooldown on bot/challenge pages, enforces `allowed_path_prefixes`, and skips shard-wide bans on single Archive.org item 403s).
   - Browse JS-rendered archives & discovery portals: `gen browse [markdown|text|links|tables|extract|html|metadata|screenshot|eval|render|pdf] "<url>" --project <slug> --run-id <id> [--wait-for "<css>"] [--selector "<css>"] [--delay-ms N] [-o <file>]` (runs Blood Browser with `--block image,font,media` by default in text/discovery modes, permits `human_browser_only` portals, refuses `by_hand_only` & challenge pages, redacts SSNs, and works under Seatbelt `allow_local_binding: false`; use public read-only archives and local `tree.html` QA only — never pass credentials/logins to Blood Browser).
   - Scan census/Soundex: `gen scan reels|reel-meta|fetch-leaves|crop|montage|strips|info|soundex|dm-soundex` (prefix/exact queries in `reels` — no leading wildcards `*...*`; `fetch-leaves` accepts positional `<id>` or `--item <id>` at default `--width 2000` or `--width 1600` for Soundex, and `--full` ONLY for confirmed hits; `--enhance` contrast-stretches faint ink; Lead can pass `--allow-project-out` on `crop` for direct verified crops).
   - Local OCR/HTR: `gen ocr --hand print|script [-m fast|text|glm|tesseract|kurrent|heritage|chandra] (--region x0,y0,x1,y1 | --pre-cropped) --project <slug> <file1> [file2 ...]` (VLM mode accepts bounded explicit batches up to `--max-batch 20`; inside Seatbelt worker sandboxes, MLX Metal and Apple Vision are restricted — use `-m tesseract` for print OCR inside Seatbelt and run VLM HTR outside Seatbelt).
   - Scaffold a sandboxed wave: `gen scaffold <spec.json | -> --root <proj>` generates standardized worker `.run.json` files (`workspace: ~/.cache/genealogy`, `require_worktree: false`, `additional_dirs: [<proj>, <resolved_skill_dir>]`, pinned model IDs, tight `allowed_domains`), standing-clause briefs, `derived/` dirs, and batch metadata.
   - Worker self-check: `gen validate <packet.json> --root <proj>` (read-only schema, reference, privacy, staged-file & duplicate validation before returning). Workers keep `new_sources[].files: []` and may populate `new_sources[].staged_files` (`src`, `target_relpath`, `mentions_living`, `person_ids`) alongside `claims[].crop_path` and `searches[].supersedes`.
4. **Lead Adjudication, Stage, Apply & Rebuild:** Triage finished worker packets without loading raw 50 KB JSONs via `gen packets --latest <N> --root <proj>`. After visually verifying crops:
   - Stage verified crops cleanly without ad-hoc Python scripts: `gen stage <p1.json> [p2.json ...] --root <proj> [--in-place | --out-dir <dir>]` (copies `staged_files[]` into `sources/` or `evidence/`, populates `new_sources[].files[]`, rewrites matching `claims[].crop_path`, and runs `gen validate`).
   - Apply transactionally & rebuild: `gen apply <p1.staged.packet.json> ... --root <proj> --rebuild [--summary]` (single-lock batch validation + idempotency digest guard in `.gen/applied-packets.jsonl` so re-applying fails closed exit 2, then `audit --check`, site build, and text GEDCOM export).
   - Record standalone Lead/human identity or parent-edge rulings directly: `gen decide --root <proj> --target edge:P-XXXX->F-YYYY --ruling accept --confidence confirmed --rationale "..." [--supporting C-XXXX] [--rebuild]` (mints `D-XXXX` and reciprocally syncs `P-XXXX` and `F-YYYY` edge confidence).
   - Or run `gen rebuild --root <proj> [--clean] [--with-gdz]` directly (`audit --check` + `build` + text GEDCOM export; pass `--with-gdz` or `gen export --format all` only when you want the bundled `.gdz` media zip).
   - Log narrative takeaways in a dated immutable `research-logs/YYYY-MM-DD-<topic>.md`. Prune regenerable derived crops/montages anytime with `gen cache clean --derived [--project <slug>] [--dry-run]`.
5. **Human Handoff:** Put FamilySearch Full-Text Search, Matricula, Opava/Zamrsk, library visits, vital-record orders, and user-approved no-login browser lookups into `human-handoff.md` with exact URLs, call numbers, and target names. Never start automated browser sessions on logged-in accounts without explicit per-site approval.

## Worker Brief Template (Max 30 Lines)

```text
TASK: <one narrow target question, e.g. 1900 ED 25 household for John Example>
PROJECT: <slug> | RUN_ID: <id> | OUTPUT_PACKET: ~/.cache/genealogy/<slug>/packets/<task>.packet.json
CAPS: max_requests=<N> | max_pages=<M> | max_images_viewed=<K> | stop immediately on exit 3/4
TOOLS ONLY:
- Check host before fetching: gen policy "<url-or-host>"
- Fetch: gen fetch "<url>" --project <slug> --run-id <id> --max-requests <N> [--max-host-requests <H>] [--deceased-verified]
- Browse JS portals: gen browse markdown "<url>" --wait-for "<css>" --project <slug> --run-id <id> [--selector "<css>"] [-o <file>]
- Census/Soundex: gen scan reels|reel-meta|fetch-leaves|crop|montage|strips|info|soundex|dm-soundex [--enhance]
- OCR/HTR: gen ocr --hand print|script [-m kurrent|heritage|chandra] (--region x0,y0,x1,y1 | --pre-cropped) --project <slug> <file1> [file2 ...]  (batch up to 20 explicit files per VLM call)
- Validate packet before returning: gen validate ~/.cache/genealogy/<slug>/packets/<task>.packet.json --root <proj>
RULES:
- Backward-only: do not chase descendants or collateral lines forward.
- Living/SSN firewall: deceased only; never search living persons; set mentions_living on every source/file.
- Read references/archives.md section <region> before fetching. Do NOT touch blocked hosts (exit 3 -> log outcome:"blocked").
- Sweep leaves at default --width 2000 (1600 for Soundex) and re-fetch ONLY confirmed hits with --full; never use leading wildcards (*...*) in gen scan reels --query.
- Wait for gen scan fetch-leaves to exit (or check with test -f) before reading JPGs — never poll missing leaf files with Read. Use montages/strips first; inspect only tight crops.
- Keep single-value claim fields (birthplace, sex, father, mother, birth_year) atomic; put verbatim wording in quote and extra facts in separate claims.
- OCR misses are outcome:"ocr_only" (never "none"). Record exact model_version + coverage + resume_cursor.
- Save NO drafts inside <proj>/sources/ and do NOT edit <proj>/data/ or ad-hoc working note folders.
OUTPUT: Write ONE valid Finding Packet JSON (references/schema.md) using $p/$f/$s/$c/$d temp IDs:
  new_sources, new_people, new_families, person_updates, claims, decisions (proposed),
  searches (include found|none|blocked|ocr_only|incomplete|human_only + resume_cursor), associates, merges=[].
Return a 5-line summary with packet path, records found, blockers, and exact resume_cursor.
```

## DuckDB Zero-ETL Queries (`gen query`)

Pre-registered views: `people_flat`, `sources_flat`, `people`, `families`, `sources`, `claims`, `decisions`, `searches`, `associates` (inspect exact columns anytime with `gen query --schema --root <proj>`; pass `--format table|csv|json`; run one SQL statement per call).

```sql
-- Open leaves and last search outcomes (using people_flat)
SELECT p.id, p.full_name, p.birth_year, p.status, q.outcome, q.coverage, q.resume_cursor
FROM people_flat p
LEFT JOIN searches q ON list_contains(q.target_ids, p.id)
WHERE p.status IN ('partial', 'low_confidence', 'cold') AND NOT p.living;

-- OCR-only misses reopenable after a model upgrade
SELECT id, repository, collection, query, method, model_version, resume_cursor
FROM searches WHERE outcome = 'ocr_only';

-- FAN-club associates shared across branches
SELECT associate_name, category, location, list_distinct(person_ids) AS people
FROM associates ORDER BY location, associate_name;
```

Or run directly via `gen query --root <proj> --format table "<SQL>"`.
