# local-ocr

Two-tier local OCR and historical handwriting recognition (HTR) CLI for Apple Silicon macOS, bundled with `genealogy-hunt` and wrapped by `gen ocr`.

- **Tier 1 (`local-ocr fast`):** Native Apple Vision Neural Engine OCR (`vision-ocr.swift`) for sub-second printed/typed page sweeps with `--grep` filtering and automatic padded hit cropping (`--crop`). Refuses `--hand script` so printed OCR is never wasted on cursive.
- **Tier 2 (`local-ocr vlm`):** Local MLX Vision-Language OCR (`vlm_ocr.py` via `mlx-vlm`) supporting region crops (`--region x0,y0,x1,y1`), overlapping strip/grid tiling (`--tiles`), and bounded multi-file batching in one model load.
- **Text layer (`local-ocr text`):** Instant embedded PDF text extraction via `pdftotext -layout` (from `poppler`).

## Install (macOS Apple Silicon)

```sh
./local-ocr/install.sh
```

Pass `--vision-only` if you only want the fast Apple Vision binary without creating the Python MLX environment.

Requires Xcode Command Line Tools (`swiftc`) for `vision-ocr`, Python 3.10+ (or `uv`) for MLX VLM models, and optionally `brew install poppler` for `local-ocr text`.

## Models

Pre-converted MLX aliases auto-download from Hugging Face on first use:
- `-m chandra` — `mlx-community/chandra-ocr-2-oQ8` (ruled U.S. census sheets and mixed forms)
- `-m glm` — `mlx-community/GLM-OCR-8bit` (printed forms and tables)
- `-m paddle` / `-m paddle-6bit` / `-m deepseek` — general document OCR

Specialist historical handwriting models converted once into `~/.local/share/local-ocr/models/` (exact commands are printed by `install.sh` and if invoked before conversion):
- `-m kurrent` — `b-straub/LightOnOCR-3-1B-Historic-German-Handwriting` (19th-century German Kurrent and Central European manuscripts)
- `-m heritage` — `yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng` (English archival letters, wills, parish prose, ledgers)
- `-m lighton` — `lightonai/LightOnOCR-3-4B` (general pages)

When running inside a genealogy project, always invoke through `gen ocr --hand print|script ...` so region cropping, model allowlists, derived-cache containment, and SSN redaction stay enforced.
