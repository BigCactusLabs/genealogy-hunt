# Canonical Genealogy Data Schema & Finding Packet Contract (v1)

One Git-tracked directory (`data/`) is the **single source of truth** for each family-history project.
All views (`tree.html`, `exports/tree-ged7.ged`, `exports/tree-ged7.gdz`, `exports/tree-551.ged`,
`genealogy.md`, `associates.md`, `human-handoff.md`, `ancestors.csv`) and the derived SQLite audit
index (`.gen/index.sqlite`, gitignored) are generated deterministically from `data/` + `sources/` + optional `profiles/`.

## Directory Layout per Project

```text
<project-root>/
├── .gitignore                 # ignores .gen/, .cache/, node_modules/, .DS_Store
├── data/
│   ├── meta.json              # project title, proband_id, schema_version, manual handoff notes
│   ├── people/P-0001.json     # one file per person (stable ID, NOT Ahnentafel primary key)
│   ├── families/F-0001.json   # one file per family unit (marriages, partners, children)
│   ├── sources/S-0001.json    # one file per source record + local original/crop file metadata
│   ├── claims.jsonl           # append-only extracted assertions from sources (source-level)
│   ├── decisions.jsonl        # append-only identity/link/merge/split rulings (adjudication-level)
│   ├── searches.jsonl         # append-only search & negative-search ledger (with method/version/cursor)
│   └── associates.jsonl       # append-only FAN-club ledger (neighbors, witnesses, informants, lots, comrades)
├── sources/<branch-or-type>/  # ONLY verified full-resolution originals and tight crops
├── profiles/<slug>.md         # optional curated narrative biographies (cite claim/decision IDs; legacy reports/profiles/ also accepted)
├── research-logs/             # immutable dated YYYY-MM-DD-<topic>.md logs (never retroactively edited)
├── exports/                   # generated GEDCOM 7.0 (.ged/.gdz), GEDCOM 5.5.1 (.ged), ancestors.csv
├── tree.html                  # generated mobile-first + desktop interactive viewer (with lightbox + profiles)
├── genealogy.md               # generated master summary, coverage table, weak links, open queue
├── associates.md              # generated FAN-club index
├── human-handoff.md           # generated actionable queue for human-only lookups, orders, FamilySearch FTS
└── .gen/                      # gitignored derived SQLite index & build artifacts
```

External scratch & download cache lives outside every repo at:
`~/.cache/genealogy/<project>/raw-archive/` (fragile/rate-limited originals, never auto-pruned) and
`~/.cache/genealogy/<project>/derived/` (montages, OCR drafts, auto-prunable).

---

## Entity Schemas

### 1. `data/meta.json`
```json
{
  "schema_version": 1,
  "project": "example-family",
  "title": "Example Family History",
  "proband_id": "P-0001",
  "submitter": "Jane Researcher",
  "created_at": "2026-12-23T00:00:00Z",
  "updated_at": "2026-12-23T00:00:00Z",
  "human_handoff_notes": []
}
```

### 2. `data/people/P-0001.json`
```json
{
  "id": "P-0001",
  "legacy_ids": ["@I4@"],
  "ahnentafel": 4,
  "merged_into": null,
  "name": {
    "full": "John Henry Example",
    "given": "John Henry",
    "surname": "Example",
    "maiden": null,
    "nicknames": [],
    "variants": []
  },
  "sex": "M",
  "living": false,
  "status": "partial",
  "confidence": "high",
  "events": [
    {
      "id": "E-0001",
      "type": "BIRT",
      "subtype": null,
      "date": "19 OCT 1917",
      "year": 1917,
      "month": 10,
      "place": "Springfield, Sangamon, Illinois, USA",
      "description": null,
      "source_ids": ["S-0010"],
      "claim_ids": ["C-0001"],
      "conflicts": [],
      "notes": null
    }
  ],
  "parent_families": [
    {
      "family_id": "F-0002",
      "pedigree": "birth",
      "confidence": "confirmed",
      "decision_id": "D-0001"
    }
  ],
  "spouse_families": ["F-0001"],
  "source_ids": ["S-0010"],
  "warm_with": "State birth certificate; marriage record 1940-1948",
  "profile_path": "profiles/john-h-example.md",
  "legacy_summary": null,
  "notes": []
}
```
- Valid `sex`: `"M" | "F" | "U"`.
- Valid `status`: `"living" | "complete" | "partial" | "low_confidence" | "cold"`.
- Valid `confidence`: `"high" | "medium" | "low" | "unverified"`.
- Valid `pedigree`: `"birth" | "step" | "adopted" | "foster"`.
- Valid edge `confidence`: `"confirmed" | "probable" | "candidate"`.
- Valid event `type`: `"BIRT" | "CHR" | "BAPM" | "DEAT" | "BURI" | "CENS" | "RESI" | "OCCU" | "IMMI" | "EMIG" | "NATU" | "MIL" | "EVEN"`.
- **Living privacy invariant:** Any person with no `DEAT`/`BURI` event whose earliest birth/baptism year is within 110 years of the current year (or `status == "living"`) MUST have `"living": true`.

### 3. `data/families/F-0001.json`
```json
{
  "id": "F-0001",
  "legacy_ids": ["@F1@"],
  "partners": [
    {"person_id": "P-0004", "role": "husband"},
    {"person_id": "P-0005", "role": "wife"}
  ],
  "children": [
    {"person_id": "P-0002", "pedigree": "birth", "confidence": "confirmed"}
  ],
  "events": [
    {
      "type": "MARR",
      "date": "22 OCT 1965",
      "year": 1965,
      "month": 10,
      "place": "Sangamon County, Illinois, USA",
      "source_ids": ["S-0050"],
      "notes": null
    }
  ],
  "source_ids": ["S-0050"],
  "notes": []
}
```

### 4. `data/sources/S-0001.json`
```json
{
  "id": "S-0001",
  "legacy_ids": ["@IL40J@"],
  "title": "1940 U.S. census, Springfield Township, Sangamon Co., IL, ED 84-12, sheet 5A",
  "source_class": "original",
  "info_class": "primary",
  "read_method": "image",
  "repository": "National Archives (NARA T627)",
  "url": "https://catalog.archives.gov/...",
  "citation": "1940 U.S. census, Sangamon Co., IL, Springfield Twp., ED 84-12, sheet 5A, lines 17-21.",
  "census_year": 1940,
  "year": 1940,
  "mentions_living": true,
  "files": [
    {
      "path": "sources/census/1940-census-springfield-ed84-12-s5a-l17-21-example.png",
      "kind": "crop",
      "caption": "1940 census household of Joseph and Anna Example",
      "mentions_living": true,
      "person_ids": ["P-0005", "P-0010", "P-0011"]
    }
  ],
  "notes": []
}
```
- `source_class`: `"original" | "derivative" | "authored" | "unknown"`.
- `info_class`: `"primary" | "secondary" | "indeterminate"`.
- `read_method`: `"image" | "ocr" | "text" | "index" | "database" | "oral" | "unknown"`.
- `mentions_living`: `true | false | "unknown"`. In `--clean` exports, any file or source with `mentions_living !== false` (or `"unknown"` with `year >= CURRENT_YEAR - 100`) is physically excluded!

### 5. Append-Only JSONL Ledgers

- **`data/claims.jsonl`** (what a source states about a persona):
  `id` (`C-0001`), `source_id`, `persona_name`, `person_id` (nullable), `field`, `value`, `quote`, `read_method`, `model_version` (nullable), `crop_path` (nullable), `created_at`. Keep single-value identity fields (`birthplace`, `deathplace`, `burial_place`, `sex`, `father`, `mother`, `birth_year`, `death_year`) atomic in `value` (e.g. `"Ohio"`); put verbatim wording in `quote` and extra facts in separate claims so `tree.json` does not emit false conflicts.
- **`data/decisions.jsonl`** (identity & link adjudications):
  `id` (`D-0001`), `target` (`P-xxxx` | `F-xxxx` | `edge:P-xxxx->F-yyyy`), `ruling` (`accept|reject|tentative|merge|split`), `confidence` (`confirmed|probable|candidate`), `supporting_claims`, `conflicting_claims`, `supersedes` (nullable), `rationale`, `decided_by` (`lead|human`), `decided_at`.
- **`data/searches.jsonl`** (negative-search, block, and resume ledger):
  `id` (`Q-0001`), `target_ids` (deceased persons only — living target IDs are rejected on apply), `repository`, `host`, `collection`, `query`, `method` (`api|image_eye|vlm_kurrent|vlm_heritage|vlm_chandra|vlm_glm|fast_ocr|pdf_text|index|browser|manual`), `model_version`, `coverage`, `outcome` (`found|none|blocked|ocr_only|incomplete|human_only`), `resume_cursor` (required non-empty string when `outcome` is `"blocked"` or `"incomplete"`), `supersedes` (optional list of prior `Q-XXXX` IDs closed or continued by this row — suppressed from `gen orient` and `human-handoff.md`), `reopen_if` (nullable), `notes`, `recorded_at`.
- **`data/associates.jsonl`** (FAN-club ledger):
  `id` (`AS-0001`), `associate_name`, `category` (`neighbor|witness|informant|burial_lot|military|community|other`), `event_context`, `location`, `person_ids`, `branch`, `relationship_status`, `source_ids`, `mentions_living`.

---

## Finding Packet Schema (Worker Output for `gen apply`)

Research workers NEVER mutate `data/` directly. They emit a single validated JSON packet (e.g., `~/.cache/genealogy/<project>/packets/<task>.packet.json`), using packet-local temporary IDs (`$p1`, `$f1`, `$s1`, `$c1`, `$d1`) for any new records. Only `gen apply <packet.json>` checks for duplicates, mints real `P-`/`F-`/`S-`/`C-`/`D-`/`Q-`/`AS-` IDs, resolves temporary refs, and writes canonically:

```json
{
  "schema_version": 1,
  "worker_id": "w1-census",
  "created_at": "2026-12-23T18:00:00Z",
  "new_sources": [
    {
      "temp_id": "$s1",
      "title": "...",
      "source_class": "original",
      "info_class": "primary",
      "read_method": "image",
      "mentions_living": false,
      "files": [],
      "staged_files": [
        {
          "src": "~/.cache/genealogy/<slug>/derived/w1/crop.jpg",
          "target_relpath": "sources/census/1900-example.jpg",
          "mentions_living": false,
          "person_ids": ["P-0010", "$p1"]
        }
      ]
    }
  ],
  "new_people": [
    {"temp_id": "$p1", "name": {"full": "John Example"}, "sex": "M", "living": false, "status": "partial", "confidence": "medium"}
  ],
  "new_families": [
    {"temp_id": "$f1", "partners": [{"person_id": "$p1", "role": "husband"}], "children": [{"person_id": "P-0010", "pedigree": "birth", "confidence": "probable"}]}
  ],
  "person_updates": [
    {"person_id": "P-0010", "add_events": [], "add_source_ids": ["$s1"], "add_parent_families": [{"family_id": "$f1", "pedigree": "birth", "confidence": "probable", "decision_id": "$d1"}], "set_warm_with": "..."}
  ],
  "claims": [
    {"temp_id": "$c1", "source_id": "$s1", "persona_name": "John Example", "person_id": "$p1", "field": "birth", "value": "1852", "quote": "...", "read_method": "image"}
  ],
  "decisions": [
    {"temp_id": "$d1", "target": "edge:P-0010->$f1", "ruling": "tentative", "confidence": "probable", "supporting_claims": ["$c1"], "conflicting_claims": [], "rationale": "..."}
  ],
  "searches": [
    {"target_ids": ["P-0010"], "repository": "NARA T623", "host": "archive.org", "collection": "1900 US Census", "query": "ED 25", "method": "image_eye", "coverage": "leaves n540-n560", "outcome": "found", "supersedes": ["Q-0012"]}
  ],
  "associates": [],
  "merges": []
}
```

### Packet Convenience & Safety Notes
- **`new_sources[].staged_files` (optional, packet-only):** Workers keep `files: []` and may declare `staged_files[]` (`src`, `target_relpath` under `sources/` or `evidence/`, `mentions_living`, `person_ids`). After visual review, the Lead runs `gen stage <packet.json> --root <proj>` to verify magic bytes, copy files into `sources/` or `evidence/`, move entries into `files[]`, and rewrite matching `claims[].crop_path` paths automatically before `gen apply`.
- **`person_updates[].update_parent_families`:** Alias for `add_parent_families` that upserts confidence/pedigree/decision_id on an existing parent-family link and reciprocally updates `families/F-XXXX.json`. For standalone Lead rulings without writing a packet, use `gen decide`.
- **Apply atomicity & idempotency:** `gen apply` validates all packets in a single transaction (enforcing local file existence, deceased-only search targets, and non-empty `resume_cursor` for `blocked`/`incomplete` before any disk write) and records canonical SHA-256 digests in `.gen/applied-packets.jsonl` so duplicate re-applies fail closed (exit 2) unless `--force` is passed.
