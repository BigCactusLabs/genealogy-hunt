# Local OCR & Historical HTR (`local-ocr` + `gen ocr`)

`gen ocr` wraps the bundled Apple Silicon CLI in [`local-ocr/`](../local-ocr/README.md) (install with `~/.local/share/genealogy-hunt/local-ocr/install.sh`) so scans can be filtered and transcribed locally before loading images into model context. All other `gen` commands work without installing `local-ocr`.

**OCR output is a locator and draft, never Direct evidence.** A reading becomes `read_method: "image"` only after a human or multimodal vision pass confirms the quoted text on a tight crop of the original image.

## Model Selection Matrix (Verified Dec 2026)

| Script / Material | Required `--hand` | Command / Model | Verified Benchmark & Notes |
|---|---|---|---|
| Embedded text PDF | `print` | `gen ocr --hand print -m text --project <slug> <pdf>` (`local-ocr text`) | Instant (`pdftotext -layout`). Empty output = scanned PDF. |
| Printed / typed scans (newspapers, typed certs, directories, clear headstones, Fraktur print) | `print` | `gen ocr --hand print --grep '<re>' --crop ~/.cache/genealogy/<slug>/derived/crops --project <slug> <files>` (`local-ocr fast`) | Sub-second/page on Apple Neural Engine (host/unsandboxed). Safe for directory sweeps; `--crop` must point inside `~/.cache/genealogy/<slug>/derived/`. |
| Printed scans inside a Seatbelt worker sandbox | `print` | `gen ocr --hand print -m tesseract --project <slug> <img1> [img2 ...]` | CPU-only Tesseract print fallback (`--psm 3`) when Apple Vision returns empty output inside a Seatbelt sandbox. Requires raster images (PNG/JPG/TIFF). |
| Printed forms / ruled tables | `print` | `gen ocr --hand print -m glm --project <slug> <file>` (`local-ocr vlm -m glm`) | Fast layout/table extraction. **Never use on Kurrent** (53.8% CER). |
| **German Kurrent / 19th-c. German-Czech-Central European handwriting** | `script` | `gen ocr --hand script -m kurrent --region x0,y0,x1,y1 --project <slug> <file>` (`b-straub/LightOnOCR-3-1B-Historic-German-Handwriting`) | **7.5% median normalized CER** (83.3% entity recall, 0% seg-fail) on Kurrent Pages v1.0.9 (beats Transkribus German Genius 13.1%). |
| **English archival handwriting** (letters, wills, parish prose, ledgers) | `script` | `gen ocr --hand script -m heritage --region x0,y0,x1,y1 --project <slug> <file>` (`yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng`) | **7.70% CER** on 582 held-out Yale pages (vs 25.6% base, 11.01% Chandra 2). Includes `[[?]]` and `[[strikethrough]]` marks. |
| **U.S. Census ruled sheets & mixed forms** | `script` | `gen ocr --hand script -m chandra --region 0,0.228,0.45,0.63 --tiles 2 --project <slug> <file>` | Highest name recall on ruled 1950 sheets (8/11 surnames cropped); run `heritage` as a second opinion on disputed names, then inspect a tight crop visually. |

## Tool-Enforced Guardrails (`gen ocr`)

1. **`--hand print|script` is mandatory** in `gen ocr`. Calling `fast` with `--hand script` exits with code 2—preventing wasted runs of printed-text OCR on handwritten Soundex cards or census cursive.
2. **Always crop first (`--region x0,y0,x1,y1` or `--pre-cropped`).** Full 4000px census sheets shrink below legibility and waste tokens on blank columns.
3. **Bounded explicit batches in `vlm` mode (default `--max-batch 20`).** Pass explicit single-page crops/leaves in one `gen ocr` call so the MLX model loads once per batch instead of per page. Directories and multi-page PDFs/TIFFs remain refused in VLM mode.
4. **Always record `method` and `model_version` in `searches.jsonl`.** A miss under `fast_ocr` or an older model is `outcome: "ocr_only"` (never a permanent `none`), so upgrading models (e.g. installing `kurrent-1b`) automatically marks prior misses reopenable.
5. **No multi-turn OCR agent loops.** Benchmarks (Mario Filho, July 2026) show multi-turn OCR agent loops cost 15.6×–17.6× more and can preserve systematic errors (`1606` → `1666`). Triage with specialist local HTR or a name-column montage (`gen scan montage`), then do ONE visual confirmation on a tight crop of the target row.
6. **External cache only:** All crops, montages, and OCR text outputs go under `~/.cache/genealogy/<project>/derived/`—never inside `sources/` or `evidence/`.
7. **Seatbelt sandbox behavior:** Inside macOS Seatbelt worker sandboxes, MLX Metal GPU devices are unavailable (VLM models `kurrent`/`heritage`/`chandra`/`glm` fail immediately with `error_code: "sandbox_no_metal"`) and Apple Vision (`fast`) may return 0 characters (`warning_code: "sandbox_vision_empty"`). Workers should use `gen ocr --hand print -m tesseract` for printed text inside Seatbelt and defer cursive/Kurrent VLM HTR to the Lead outside Seatbelt.
