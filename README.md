# genealogy-hunt

Backward-first family-history research skill and `gen` CLI for terminal coding agents (Claude Code, Codex, and Google Antigravity).

Designed to be paired with the companion starter prompt at [bigcactuslabs.xyz/prompts/family-history/](https://bigcactuslabs.xyz/prompts/family-history/).

## What it does

- **Single Git-tracked source of truth (`data/`):** canonical JSON records (`people/`, `families/`, `sources/`) plus append-only JSONL ledgers (`claims.jsonl`, `decisions.jsonl`, `searches.jsonl`, `associates.jsonl`).
- **Separated Claim, Decision, and Conclusion:** workers never mutate `data/` directly; each emits a Finding Packet JSON validated with `gen validate` and applied through `gen apply`.
- **Two-axis evidence grading:** tracks `source_class` (`original|derivative|authored|unknown`), `info_class` (`primary|secondary|indeterminate`), and `read_method` (`image|ocr|text|index|database|oral|unknown`).
- **Living-person and SSN firewall:** enforces a 110-year living threshold without a death/burial record, strips SSNs at fetch and OCR boundaries, and supports `--clean` builds and exports that physically omit living-person records and private media.
- **Tool-enforced archive access (`gen fetch`, `gen browse`, `gen scan`, `gen policy`):** enforces `references/blocked-hosts.json`, `robots.txt` (`genealogy-hunt` / `*`), per-host rate locks, per-run request budgets, Blood Browser headless discovery/extraction (`gen browse`), and Archive.org census/Soundex leaf fetching, cropping, montages, and contrast-stretched strips.
- **Local OCR/HTR guardrails (`gen ocr`):** requires `--hand print|script`, refuses directories and multi-page files in VLM mode, batches explicit crops (`--max-batch 20`), and keeps OCR misses reopenable as `outcome: "ocr_only"`.
- **Deterministic outputs (`gen rebuild`):** runs `gen audit --check`, builds an interactive standalone `tree.html`, generates `genealogy.md`, `associates.md`, and `human-handoff.md`, updates `.gen/index.sqlite`, and exports GEDCOM 7.0 (`tree-ged7.ged`), GEDCOM 5.5.1 (`tree-551.ged`), and optional GEDZip (`--with-gdz`).
- **Zero-ETL SQL (`gen query`):** queries `people_flat`, `sources_flat`, `people`, `families`, `sources`, `claims`, `decisions`, `searches`, and `associates` via DuckDB (with SQLite fallback and `--schema` inspection).

## Quick install

Clone the toolkit once into `~/.local/share/genealogy-hunt`, link `gen` onto your `PATH`, and expose the skill under `.agents/skills/genealogy-hunt` (primary, agent-neutral) with an optional `.claude/skills/genealogy-hunt` compatibility symlink for Claude Code:

```sh
git clone https://github.com/BigCactusLabs/genealogy-hunt ~/.local/share/genealogy-hunt
mkdir -p ~/.local/bin ~/.agents/skills .agents/skills .claude/skills
ln -sf ~/.local/share/genealogy-hunt/scripts/gen.py ~/.local/bin/gen
# Primary skill link (project-local and/or global ~/.agents/skills)
ln -sfn ~/.local/share/genealogy-hunt .agents/skills/genealogy-hunt
ln -sfn ../../.agents/skills/genealogy-hunt .claude/skills/genealogy-hunt
```

Make sure `~/.local/bin` is on your `PATH`, then verify your setup from inside your empty project folder:

```sh
gen doctor --root .
```

Optional: on Apple Silicon macOS, install the bundled two-tier local OCR/HTR CLI (Apple Vision + MLX handwriting models):

```sh
~/.local/share/genealogy-hunt/local-ocr/install.sh
```

To start a session with a coding agent, copy the prompt from [bigcactuslabs.xyz/prompts/family-history/](https://bigcactuslabs.xyz/prompts/family-history/) (or hand your agent `https://bigcactuslabs.xyz/prompts/family-history.md`).

## Requirements

- **Required:** Python 3.10+ (the core CLI, canonical store, audit, site builder, and GEDCOM exporter use only the Python standard library).
- **Optional:**
  - `Pillow` — enables `gen scan crop`, `montage`, `strips`, `--enhance`, and `info`.
  - `duckdb` — faster zero-ETL SQL in `gen query` (falls back to built-in SQLite automatically).
  - `local-ocr` — bundled under [`local-ocr/`](local-ocr/README.md) for Apple Silicon macOS (Apple Vision fast print sweeps + MLX historical handwriting models `kurrent`, `heritage`, `chandra`); install with `~/.local/share/genealogy-hunt/local-ocr/install.sh`. Optional `tesseract` (`brew install tesseract`) provides a CPU print-OCR fallback (`gen ocr --hand print -m tesseract`) inside Seatbelt sandboxes. Every other `gen` command works without it.
  - `blood-browser` — lightweight (~24 MB) headless browser powering `gen browse` for open JS-rendered archives, SPAs, and local `tree.html` checks (`curl -fsSL https://raw.githubusercontent.com/context-dot-dev/blood-browser/main/install.sh | sh`).
  - `node` + `playwright-core` — optional interactive browser/CDP automation and smoke checks.

## CLI reference

```text
Inspection & querying
  gen status   [--root <dir>] [--project <slug>] [--json]
  gen orient   [--root <dir>] [--project <slug>] [--max-gen N] [--max-incomplete N] [--branch P-XXXX|A-N] [--json]
  gen packets  [packet.json...] [--latest N] [--root <dir>] [--no-validate] [--json]
  gen stage    <packet.json...> [--root <dir>] [--out-dir <dir> | --in-place] [--dry-run] [--force] [--json]
  gen scaffold <spec.json | -> [--root <dir>] [--overwrite] [--json]
  gen show     <ID...> [--root <dir>] [--json]
  gen find     <pattern> [--root <dir>] [--type ...] [--limit 30] [--json]
  gen query    ["<SQL>" | --schema] [--root <dir>] [--engine auto|duckdb|sqlite] [--format json|table|csv]
  gen doctor   [--root <dir>] [--json]

Project lifecycle & packet ingestion
  gen init     --root <dir> [--project <slug>] --title <title> --proband <name> [--submitter <name>] [--force]
  gen validate <packet.json...> [--root <dir>] [--force] [--json]
  gen apply    <packet.json...> [--root <dir>] [--dry-run] [--force] [--rebuild] [--summary]
  gen decide   --target <ID-or-edge> --ruling <r> --confidence <c> --rationale "<text>" [--root <dir>] [--rebuild]
  gen rebuild  [--root <dir>] [--clean] [--omit-living] [--out <dir>] [--no-export] [--with-gdz] [--json]
  gen audit    [--root <dir>] [--check] [--json]
  gen build    [--root <dir>] [--clean] [--out <dir>]
  gen export   [--root <dir>] [--format ged|ged7|ged551|gdz|all] [--clean] [--omit-living] [--out <dir>]

Archive fetching, browser discovery, microfilm imaging & OCR
  gen policy   <host-or-url...> [--clear-cooldown] [--json]
  gen fetch    <url> --project <slug> --run-id <id> [--max-requests N] [--max-host-requests H] [-o <file>]
  gen browse   [markdown|text|links|tables|extract|html|metadata|screenshot|eval|render|pdf|doctor] <url> [options]
  gen scan     reels|reel-meta|fetch-leaves|crop|montage|strips|info|soundex|dm-soundex
  gen ocr      --hand print|script [-m fast|text|glm|tesseract|kurrent|heritage|chandra] (--region ... | --pre-cropped)
  gen runs     [--project <slug>] [--run-id <id>] [--limit 20] [--json]
  gen cache    [status|clean] [--project <slug>] [--derived] [--older-than-days N] [--dry-run] [--json]
```

## Repository layout

```text
genealogy-hunt/
├── SKILL.md                      # Agent skill instructions and worker brief template
├── local-ocr/
│   ├── README.md                 # Apple Silicon local OCR/HTR install and model guide
│   ├── install.sh                # Compiles vision-ocr.swift and sets up MLX VLM venv
│   ├── local-ocr                 # Two-tier CLI entrypoint (fast / vlm / text)
│   ├── vision-ocr.swift          # Native macOS Apple Vision Neural Engine OCR
│   └── vlm_ocr.py                # Local MLX VLM runner with region crop and tiling
├── references/
│   ├── schema.md                 # Canonical JSON/JSONL schema and Finding Packet contract
│   ├── archives.md               # Open archive APIs, quirks, and regional access notes
│   ├── blocked-hosts.json        # Machine-enforced host policies and rate limits
│   └── local-ocr.md              # Print vs. script local OCR/HTR model matrix
└── scripts/
    ├── gen.py                    # Unified CLI entrypoint (`gen`)
    ├── schema.py                 # Entity validation, privacy firewall, SSN scanning
    ├── store.py                  # Canonical JSON/JSONL store and SQLite/DuckDB views
    ├── apply.py                  # Single-writer Finding Packet ingestion and ID minting
    ├── audit.py                  # Structural, chronology, census-gap, and search audits
    ├── build_site.py             # Standalone interactive tree.html and Markdown views
    ├── export_gedcom.py          # GEDCOM 7.0.18, GEDCOM 5.5.1, and GEDZip (.gdz) exporter
    ├── archive_fetch.py          # Rate-limited, robots-aware archive fetcher
    ├── browser_fetch.py          # Policy-aware Blood Browser wrapper (`gen browse`)
    ├── census_scan.py            # Archive.org reel search, leaf fetch, crop/montage/strips, Soundex
    ├── ocr_guard.py              # Guardrailed print/script OCR wrapper with bounded VLM batching
    ├── cli_ops.py                # Status, show, find, runs, policy, and cache operations
    ├── wave_ops.py               # Low-context wave orientation, packet triage, and scaffolding
    └── tests/                    # Unit test suite
```

## Running tests

```sh
python3 -m unittest discover -s scripts/tests -v
```

## License

[MIT](LICENSE)
