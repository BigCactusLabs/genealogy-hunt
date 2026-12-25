#!/usr/bin/env python3
"""Guardrail wrapper around the bundled local-ocr CLI (local-ocr/ or ~/.local/bin/local-ocr) for genealogy scans.

Enforces mandatory --hand print|script, strict script/print model allowlists,
mandatory --region (or --pre-cropped) for script HTR, bounded explicit file
batches (no directories, no multi-page PDFs/TIFFs) in VLM mode so one model
load covers a wave slice, magic-byte checks before invoking OCR, derived-cache
output containment, SSN redaction, atomic success-only writes, schema-aligned
method names, and ocr_only_warning: true receipts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import archive_fetch  # noqa: E402

DEFAULT_LOCAL_OCR = Path.home() / ".local" / "bin" / "local-ocr"
BUNDLED_LOCAL_OCR = _SCRIPT_DIR.parent / "local-ocr" / "local-ocr"


def resolve_local_ocr_bin(explicit: str | Path | None = None) -> str:
    if explicit:
        return str(Path(explicit).expanduser())
    env_bin = os.environ.get("LOCAL_OCR_BIN")
    if env_bin:
        return str(Path(env_bin).expanduser())
    on_path = shutil.which("local-ocr")
    if on_path:
        return on_path
    if DEFAULT_LOCAL_OCR.exists():
        return str(DEFAULT_LOCAL_OCR)
    if BUNDLED_LOCAL_OCR.exists():
        return str(BUNDLED_LOCAL_OCR)
    return str(DEFAULT_LOCAL_OCR)
DEFAULT_VLM_MAX_BATCH = 20
VALID_IMAGE_OR_PDF = {"jpg", "png", "gif", "webp", "tif", "bmp", "pdf"}
SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".gif", ".pdf"}

SCRIPT_ALLOWED_MODELS = frozenset({"kurrent", "heritage", "chandra"})
PRINT_ALLOWED_MODELS = frozenset({"fast", "vision", "text", "glm", "tesseract"})
VLM_MODELS = frozenset({"kurrent", "heritage", "chandra", "glm", "lighton"})

MODEL_VERSIONS = {
    "fast": "apple-vision-neural-engine",
    "vision": "apple-vision-neural-engine",
    "text": "pdftotext-layout",
    "tesseract": "tesseract-ocr",
    "kurrent": "b-straub/LightOnOCR-3-1B-Historic-German-Handwriting",
    "heritage": "yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng",
    "chandra": "mlx-community/chandra-ocr-2-oQ8",
    "glm": "mlx-community/GLM-OCR-8bit",
}

SCHEMA_METHODS = {
    "fast": "fast_ocr",
    "vision": "fast_ocr",
    "text": "pdf_text",
    "tesseract": "fast_ocr",
    "kurrent": "vlm_kurrent",
    "heritage": "vlm_heritage",
    "chandra": "vlm_chandra",
    "glm": "vlm_glm",
}


def _parse_region(spec: str) -> tuple[float, float, float, float]:
    try:
        x0, y0, x1, y1 = (float(v.strip()) for v in spec.split(","))
    except ValueError as exc:
        raise ValueError(f"--region expects x0,y0,x1,y1 fractions, got {spec!r}") from exc
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError(f"--region requires 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1, got {spec!r}")
    return x0, y0, x1, y1


def _assert_within_derived(target: Path, derived_root: Path, label: str) -> Path:
    resolved = target.expanduser().resolve()
    forbidden = {"sources", "evidence"}
    if any(part.lower() in forbidden for part in resolved.parent.parts) or resolved.name.lower() in forbidden:
        raise ValueError(f"Refusing {label} inside project sources/ or evidence/ directory: {resolved}")
    if not resolved.is_relative_to(derived_root):
        raise ValueError(f"Refusing {label} outside derived cache ({derived_root}): {resolved}")
    return resolved


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with tmp_path.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _collect_inputs(raw_inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in raw_inputs:
        p = Path(raw).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"Input path not found: {raw}")
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_EXTS:
                    files.append(child)
        else:
            files.append(p)
    return files


def validate_inputs_magic(files: list[Path], require_pdf: bool = False) -> list[dict[str, str]]:
    """Return list of invalid files based on magic-byte inspection."""
    bad: list[dict[str, str]] = []
    for f in files:
        head = f.read_bytes()[:2048]
        kind = archive_fetch.detect_media_kind(head)
        if require_pdf:
            if kind != "pdf":
                bad.append({"path": str(f), "detected": kind or "unknown", "reason": "Expected PDF magic bytes."})
        elif kind not in VALID_IMAGE_OR_PDF:
            label = "HTML/block page disguised as media" if kind == "html" else f"non-image/PDF ({kind or 'unknown'})"
            bad.append({"path": str(f), "detected": kind or "unknown", "reason": label})
    return bad


def run_ocr(
    inputs: list[str],
    *,
    hand: str | None,
    model: str | None = None,
    project: str = "default",
    region: str | None = None,
    pre_cropped: bool = False,
    tiles: str | None = None,
    grep: str | None = None,
    crop_dir: str | None = None,
    dpi: int | None = None,
    max_tokens: int | None = None,
    max_dim: int | None = None,
    repetition_penalty: float | None = None,
    max_batch: int = DEFAULT_VLM_MAX_BATCH,
    out_path: str | Path | None = None,
    as_json: bool = False,
    local_ocr_bin: str | Path | None = None,
    cache_root: Path | None = None,
    runner: Any = None,
) -> dict[str, Any]:
    """Validate guardrails & magic bytes, invoke local-ocr, redact SSNs, write atomically on success."""
    if hand not in ("print", "script"):
        return {
            "status": "error",
            "reason": "Missing or invalid --hand (must be 'print' or 'script').",
            "exit_code": 2,
        }
    if max_batch < 1:
        return {
            "status": "error",
            "reason": f"--max-batch must be >= 1 (got {max_batch}).",
            "exit_code": 2,
        }

    chosen = (model or ("fast" if hand == "print" else "heritage")).strip().lower()
    is_vlm = (hand == "script") or (chosen in VLM_MODELS)

    # Check VLM directory refusal and bounded batch cap before allowlist so bad VLM fan-out always exits 2.
    if is_vlm:
        for raw in inputs:
            p = Path(raw).expanduser()
            if p.exists() and p.is_dir():
                return {
                    "status": "refused",
                    "hand": hand,
                    "model": chosen,
                    "reason": "VLM mode refuses directories; pass explicit single-page image/crop paths (up to --max-batch).",
                    "exit_code": 2,
                }
        if len(inputs) > max_batch:
            return {
                "status": "refused",
                "hand": hand,
                "model": chosen,
                "reason": f"VLM batch size {len(inputs)} exceeds --max-batch ({max_batch}); split into smaller batches or raise --max-batch.",
                "exit_code": 2,
            }

    if hand == "script":
        if chosen not in SCRIPT_ALLOWED_MODELS:
            return {
                "status": "refused",
                "hand": hand,
                "model": chosen,
                "reason": (
                    f"Refused --hand script with '{chosen}'. Allowed script models: "
                    f"{sorted(SCRIPT_ALLOWED_MODELS)}."
                ),
                "exit_code": 2,
            }
        if not region and not pre_cropped:
            return {
                "status": "refused",
                "hand": hand,
                "model": chosen,
                "reason": "Script mode requires --region x0,y0,x1,y1 or explicit --pre-cropped.",
                "exit_code": 2,
            }
    else:
        if chosen not in PRINT_ALLOWED_MODELS:
            return {
                "status": "refused",
                "hand": hand,
                "model": chosen,
                "reason": (
                    f"Refused --hand print with '{chosen}'. Allowed print models: "
                    f"{sorted(PRINT_ALLOWED_MODELS)}."
                ),
                "exit_code": 2,
            }

    if region:
        try:
            _parse_region(region)
        except ValueError as exc:
            return {"status": "refused", "hand": hand, "model": chosen, "reason": str(exc), "exit_code": 2}

    # Derived-cache containment for --out and --crop.
    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    derived_root = (croot / archive_fetch._sanitize_name(project) / "derived").resolve()
    ocr_dir = derived_root / "ocr"

    resolved_out: Path | None = None
    if out_path is not None:
        try:
            resolved_out = _assert_within_derived(Path(out_path), derived_root, "--out")
        except ValueError as exc:
            return {"status": "refused", "hand": hand, "model": chosen, "reason": str(exc), "exit_code": 2}

    resolved_crop_dir: Path | None = None
    if crop_dir is not None:
        try:
            resolved_crop_dir = _assert_within_derived(Path(crop_dir), derived_root, "--crop")
        except ValueError as exc:
            return {"status": "refused", "hand": hand, "model": chosen, "reason": str(exc), "exit_code": 2}

    try:
        files = _collect_inputs(inputs)
    except FileNotFoundError as exc:
        return {"status": "error", "reason": str(exc), "exit_code": 2}

    if not files:
        return {"status": "error", "reason": "No input image or PDF files found.", "exit_code": 2}
    if is_vlm and len(files) > max_batch:
        return {
            "status": "refused",
            "hand": hand,
            "model": chosen,
            "reason": f"VLM batch size {len(files)} exceeds --max-batch ({max_batch}).",
            "exit_code": 2,
        }

    bad = validate_inputs_magic(files, require_pdf=(chosen == "text"))
    if bad:
        return {
            "status": "blocked",
            "hand": hand,
            "model": chosen,
            "reason": "Input magic-byte verification failed; refusing to OCR invalid/blocked files.",
            "invalid_files": bad,
            "exit_code": 3,
        }

    # Enforce 1-page limit per file for VLM execution (reject multi-page PDFs or multi-frame TIFFs).
    if is_vlm:
        for target_f in files:
            head = target_f.read_bytes()[:16]
            if head.startswith(b"%PDF-"):
                raw_pdf = target_f.read_bytes()
                # Count PDF /Type /Page objects (excluding /Type /Pages)
                page_hits = re.findall(rb"/Type\s*/Page(?![A-Za-z])", raw_pdf)
                if len(page_hits) > 1 or len(page_hits) == 0:
                    return {
                        "status": "refused",
                        "hand": hand,
                        "model": chosen,
                        "file": str(target_f),
                        "reason": f"VLM mode refuses multi-page or indeterminate PDF ({len(page_hits)} pages detected in {target_f.name}); render/crop a single page image first.",
                        "exit_code": 2,
                    }
            elif head.startswith((b"II*\x00", b"MM\x00*")):
                try:
                    from PIL import Image as _PilImage
                    with _PilImage.open(target_f) as im:
                        if getattr(im, "n_frames", 1) > 1:
                            return {
                                "status": "refused",
                                "hand": hand,
                                "model": chosen,
                                "file": str(target_f),
                                "reason": f"VLM mode refuses multi-frame TIFF ({im.n_frames} frames in {target_f.name}); extract a single page first.",
                                "exit_code": 2,
                            }
                except Exception:
                    return {
                        "status": "refused",
                        "hand": hand,
                        "model": chosen,
                        "file": str(target_f),
                        "reason": f"VLM mode could not verify single-frame TIFF ({target_f.name}); convert to a single-page PNG/JPEG crop first.",
                        "exit_code": 2,
                    }

    exec_fn = runner or subprocess.run
    schema_method = SCHEMA_METHODS[chosen]
    model_version = MODEL_VERSIONS[chosen]

    if chosen == "tesseract":
        for target_f in files:
            if target_f.read_bytes()[:5] == b"%PDF-":
                return {
                    "status": "refused",
                    "hand": hand,
                    "model": chosen,
                    "file": str(target_f),
                    "reason": f"tesseract model requires raster images (PNG/JPG/TIFF), not PDF ({target_f.name}); use -m text for text-layer PDFs or render a page image first.",
                    "exit_code": 2,
                }
        tess_bin = shutil.which("tesseract")
        if not tess_bin and runner is None:
            return {
                "status": "error",
                "hand": hand,
                "model": chosen,
                "reason": "tesseract binary not found on PATH (install with `brew install tesseract`).",
                "exit_code": 1,
            }
        tess_exe = tess_bin or "tesseract"
        parts: list[str] = []
        stderr_parts: list[str] = []
        last_cmd: list[str] = []
        for target_f in files:
            last_cmd = [tess_exe, str(target_f), "stdout", "--psm", "3"]
            proc = exec_fn(last_cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                redacted_stderr, _ = archive_fetch.redact_ssns(proc.stderr or "")
                return {
                    "status": "error",
                    "hand": hand,
                    "method": schema_method,
                    "model": chosen,
                    "model_version": model_version,
                    "command": last_cmd,
                    "output_path": None,
                    "stderr_tail": redacted_stderr[-1000:],
                    "ocr_only_warning": True,
                    "exit_code": int(proc.returncode),
                }
            text_out = proc.stdout or ""
            if len(files) > 1:
                parts.append(f"=== {target_f.name} ===\n{text_out.strip()}")
            else:
                parts.append(text_out)
            if proc.stderr:
                stderr_parts.append(proc.stderr)
        combined_stdout = "\n\n".join(parts)
        if grep:
            rx = re.compile(grep, re.IGNORECASE)
            combined_stdout = "\n".join(ln for ln in combined_stdout.splitlines() if rx.search(ln))
        redacted_stdout, ssn_count = archive_fetch.redact_ssns(combined_stdout)
        proc = subprocess.CompletedProcess(last_cmd, 0, stdout=combined_stdout, stderr="\n".join(stderr_parts))
        cmd = last_cmd
    else:
        ocr_bin = resolve_local_ocr_bin(local_ocr_bin)
        if not Path(ocr_bin).exists() and runner is None:
            return {
                "status": "error",
                "reason": f"local-ocr binary not found at {ocr_bin}.",
                "exit_code": 1,
            }

        if chosen in ("fast", "vision"):
            cmd = [ocr_bin, "fast", "--hand", "print"]
            if grep:
                cmd.extend(["--grep", grep])
            if resolved_crop_dir is not None:
                resolved_crop_dir.mkdir(parents=True, exist_ok=True)
                cmd.extend(["--crop", str(resolved_crop_dir)])
            if dpi is not None:
                cmd.extend(["--dpi", str(dpi)])
            if as_json:
                cmd.append("--json")
            cmd.extend(str(f) for f in files)
        elif chosen == "text":
            cmd = [ocr_bin, "text", *(str(f) for f in files)]
        else:
            cmd = [ocr_bin, "vlm", "-m", chosen]
            if region:
                cmd.extend(["--region", region])
            if tiles:
                cmd.extend(["--tiles", tiles])
            if grep:
                cmd.extend(["--grep", grep])
            if dpi is not None:
                cmd.extend(["--dpi", str(dpi)])
            if max_tokens is not None:
                cmd.extend(["--max-tokens", str(max_tokens)])
            if max_dim is not None:
                cmd.extend(["--max-dim", str(max_dim)])
            if repetition_penalty is not None:
                cmd.extend(["--repetition-penalty", str(repetition_penalty)])
            cmd.extend(str(f) for f in files)

        proc = exec_fn(cmd, capture_output=True, text=True, check=False)
        redacted_stdout, ssn_count = archive_fetch.redact_ssns(proc.stdout or "")
        redacted_stderr, _ = archive_fetch.redact_ssns(proc.stderr or "")

        # Never write output files on failed local-ocr execution.
        if proc.returncode != 0:
            err_payload: dict[str, Any] = {
                "status": "error",
                "hand": hand,
                "method": schema_method,
                "model": chosen,
                "model_version": model_version,
                "command": cmd,
                "output_path": None,
                "ssn_redacted": ssn_count,
                "stderr_tail": redacted_stderr[-1000:],
                "ocr_only_warning": True,
                "exit_code": int(proc.returncode),
            }
            if is_vlm and re.search(r"No Metal device available|metal::load_device", redacted_stderr, re.I):
                err_payload["error_code"] = "sandbox_no_metal"
                err_payload["hint"] = (
                    "MLX Metal GPU is blocked inside the Seatbelt worker sandbox. "
                    "Defer cursive/VLM HTR to the Lead outside Seatbelt, or use `--hand print -m tesseract` for printed text."
                )
            return err_payload

    sig_src = "|".join([hand, chosen, region or "", str(pre_cropped), tiles or "", grep or "", *(str(f) for f in files)])
    sig8 = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:8]
    stem = archive_fetch._sanitize_name(files[0].stem)
    batch_tag = f"-batch{len(files)}" if len(files) > 1 else ""
    save_path = resolved_out if resolved_out is not None else (ocr_dir / f"{stem}{batch_tag}-{chosen}-{sig8}.txt")
    _atomic_write_text(save_path, redacted_stdout)

    result_payload: dict[str, Any] = {
        "status": "ok",
        "hand": hand,
        "method": schema_method,
        "model": chosen,
        "model_version": model_version,
        "file_count": len(files),
        "inputs": [str(f) for f in files],
        "region": region,
        "pre_cropped": pre_cropped,
        "tiles": tiles,
        "grep": grep,
        "output_path": str(save_path),
        "chars": len(redacted_stdout),
        "ssn_redacted": ssn_count,
        "preview": redacted_stdout[:500],
        "ocr_only_warning": True,
        "warning": "OCR/HTR output is a locator/draft ONLY — NOT Direct evidence until visually verified on a tight crop of the original image.",
        "exit_code": 0,
    }
    if chosen in ("fast", "vision") and not grep and not as_json:
        body_lines = [
            ln.strip()
            for ln in redacted_stdout.splitlines()
            if ln.strip() and not (ln.strip().startswith("===") and ln.strip().endswith("==="))
        ]
        if not body_lines:
            result_payload["warning_code"] = "sandbox_vision_empty"
            result_payload["hint"] = (
                "Apple Vision returned 0 characters (common inside Seatbelt sandboxes where Vision services are restricted). "
                "Retry with `--hand print -m tesseract` or run outside Seatbelt."
            )
    return result_payload


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Guardrail wrapper around local-ocr")
    p.add_argument("inputs", nargs="+", help="Image or PDF paths (in VLM mode: explicit files up to --max-batch, no directories)")
    p.add_argument("--hand", required=True, choices=("print", "script"), help="Mandatory material type: print or script")
    p.add_argument("-m", "--model", default=None, help="OCR/HTR model (print: fast|text|glm|tesseract; script: kurrent|heritage|chandra)")
    p.add_argument("--project", default="default", help="Project slug for ~/.cache/genealogy/<project>/derived/ocr/")
    p.add_argument("--region", default=None, help="Normalized crop x0,y0,x1,y1 (required for --hand script unless --pre-cropped)")
    p.add_argument("--pre-cropped", action="store_true", help="Confirm input is already tightly cropped (required for --hand script without --region)")
    p.add_argument("--tiles", default=None, help="Strip/grid tiling N or ROWSxCOLS for VLM HTR")
    p.add_argument("--grep", default=None, help="Regex filter passed to local-ocr")
    p.add_argument("--crop", dest="crop_dir", default=None, help="Crop output directory inside derived cache (fast mode)")
    p.add_argument("--dpi", type=int, default=None)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--max-dim", type=int, default=None, help="Max image/tile longest edge passed to VLM mode")
    p.add_argument("--repetition-penalty", type=float, default=None, help="Repetition penalty passed to VLM mode")
    p.add_argument("--max-batch", type=int, default=DEFAULT_VLM_MAX_BATCH, help=f"Max explicit files per VLM invocation (default: {DEFAULT_VLM_MAX_BATCH}; 1 model load per batch)")
    p.add_argument("--json", dest="as_json", action="store_true", help="Request JSON output from fast mode")
    p.add_argument("--out", default=None, help="Explicit output file path inside ~/.cache/genealogy/<project>/derived/")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = run_ocr(
        args.inputs,
        hand=args.hand,
        model=args.model,
        project=args.project,
        region=args.region,
        pre_cropped=args.pre_cropped,
        tiles=args.tiles,
        grep=args.grep,
        crop_dir=args.crop_dir,
        dpi=args.dpi,
        max_tokens=args.max_tokens,
        max_dim=args.max_dim,
        repetition_penalty=args.repetition_penalty,
        max_batch=args.max_batch,
        out_path=args.out,
        as_json=args.as_json,
    )
    exit_code = int(result.pop("exit_code", 0))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
