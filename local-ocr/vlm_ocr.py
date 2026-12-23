#!/usr/bin/env python3
"""MLX VLM OCR runner for local-ocr (Apple Silicon)."""
import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

MODELS_DIR = Path(os.environ.get("LOCAL_OCR_MODELS_DIR", str(Path(__file__).resolve().parent / "models"))).expanduser()

# Aliases whose weights are converted locally with mlx_vlm.convert (no MLX build is published).
# value: (source HF repo, local dir under MODELS_DIR)
LOCAL_MODELS = {
    "lighton": ("lightonai/LightOnOCR-3-4B", "LightOnOCR-3-4B-bf16"),
    "heritage": (
        "yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng",
        "LightOnOCR-3-4B-cultural-heritage-eng-bf16",
    ),
    "kurrent": (
        "b-straub/LightOnOCR-3-1B-Historic-German-Handwriting",
        "LightOnOCR-3-1B-Historic-German-Handwriting-bf16",
    ),
}

# Per-alias generation defaults. "heritage" was trained with the prompt.txt shipped in its repo
# and is served with repetition_penalty 1.1 (its generation_config.json) to suppress loops.
# "kurrent" (b-straub/LightOnOCR-3-1B-Historic-German-Handwriting) targets longest edge 1540px
# and greedy decoding with repetition_penalty 1.1 (greedy_rp1.1).
ALIAS_DEFAULTS = {
    "heritage": {"prompt_file": "prompt.txt", "repetition_penalty": 1.1},
    "kurrent": {"repetition_penalty": 1.1, "max_dim": 1540},
}

MODEL_ALIASES = {
    "lighton": (
        str(MODELS_DIR / "LightOnOCR-3-4B-bf16"),
        "",
    ),
    "heritage": (
        str(MODELS_DIR / "LightOnOCR-3-4B-cultural-heritage-eng-bf16"),
        "Transcribe the handwritten text in this image exactly as written.",
    ),
    "kurrent": (
        str(MODELS_DIR / "LightOnOCR-3-1B-Historic-German-Handwriting-bf16"),
        "",
    ),
    "glm": (
        "mlx-community/GLM-OCR-8bit",
        "Text Recognition:",
    ),
    "paddle": (
        "mlx-community/PaddleOCR-VL-1.8-bf16",
        "OCR:",
    ),
    "paddle-6bit": (
        "mlx-community/PaddleOCR-VL-1.8-6bit",
        "OCR:",
    ),
    "chandra": (
        "mlx-community/chandra-ocr-2-oQ8",
        "Convert this document page to clean Markdown. Preserve tables, headings, and handwritten text faithfully.",
    ),
    "deepseek": (
        "mlx-community/DeepSeek-OCR-2-8bit",
        "<image>\n<|grounding|>Convert the document to markdown.",
    ),
}

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".pdf"}


def collect_files(inputs):
    out = []
    for raw in inputs:
        p = Path(raw).expanduser()
        if not p.exists():
            print(f"local-ocr vlm: path not found: {raw}", file=sys.stderr)
            continue
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_EXTS:
                    out.append(child)
        else:
            out.append(p)
    return out


def parse_tiles(spec: str):
    """'4' -> (4, 1) horizontal strips; '3x2' -> 3 rows by 2 columns."""
    m = re.fullmatch(r"(\d+)(?:[xX](\d+))?", spec.strip())
    if not m or int(m.group(1)) < 1 or (m.group(2) and int(m.group(2)) < 1):
        raise argparse.ArgumentTypeError(f"--tiles expects N or ROWSxCOLS, got {spec!r}")
    return int(m.group(1)), int(m.group(2) or 1)


def parse_region(spec: str):
    """'x0,y0,x1,y1' as fractions of the page (origin top-left)."""
    try:
        x0, y0, x1, y1 = (float(v) for v in spec.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"--region expects x0,y0,x1,y1 fractions, got {spec!r}")
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise argparse.ArgumentTypeError(f"--region needs 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1, got {spec!r}")
    return x0, y0, x1, y1


def expand_pages(path: Path, dpi: int, max_dim: int, tiles, tmpdir: str, region=None):
    """Return list of (page_label, image_path) for an image or PDF.

    tiles is (rows, cols); region is an optional (x0, y0, x1, y1) crop in page fractions,
    applied before tiling so the model sees only the part of the page that matters.
    """
    from PIL import Image

    raw_pages = []
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(path))
        scale = dpi / 72.0
        for idx in range(len(doc)):
            page = doc[idx]
            pil_img = page.render(scale=scale).to_pil().convert("RGB")
            raw_pages.append((idx + 1, pil_img))
    else:
        raw_pages.append((1, Image.open(path).convert("RGB")))

    rows, cols = tiles
    pages = []
    for pnum, img in raw_pages:
        cropped = False
        if region is not None:
            w, h = img.size
            x0, y0, x1, y1 = region
            img = img.crop((int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h)))
            cropped = True
        if rows * cols > 1:
            w, h = img.size
            oy, ox = int(h * 0.04), int(w * 0.04)
            sy, sx = h // rows, w // cols
            n = 0
            for r in range(rows):
                ty0 = max(0, r * sy - (oy if r > 0 else 0))
                ty1 = min(h, (r + 1) * sy + oy) if r < rows - 1 else h
                for c in range(cols):
                    tx0 = max(0, c * sx - (ox if c > 0 else 0))
                    tx1 = min(w, (c + 1) * sx + ox) if c < cols - 1 else w
                    n += 1
                    crop = img.crop((tx0, ty0, tx1, ty1))
                    if max_dim and max(crop.size) > max_dim:
                        crop.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                    out_p = os.path.join(tmpdir, f"{path.stem}_p{pnum}_t{n}.jpg")
                    crop.save(out_p, quality=92)
                    pages.append((f"{pnum} tile {n}/{rows * cols}", out_p))
        elif cropped:
            if max_dim and max(img.size) > max_dim:
                img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            out_p = os.path.join(tmpdir, f"{path.stem}_p{pnum}.jpg")
            img.save(out_p, quality=92)
            pages.append((str(pnum), out_p))
        else:
            if max_dim and max(img.size) > max_dim:
                img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                out_p = os.path.join(tmpdir, f"{path.stem}_p{pnum}.jpg")
                img.save(out_p, quality=92)
                pages.append((str(pnum), out_p))
            elif path.suffix.lower() == ".pdf":
                out_p = os.path.join(tmpdir, f"{path.stem}_p{pnum}.jpg")
                img.save(out_p, quality=92)
                pages.append((str(pnum), out_p))
            else:
                pages.append((str(pnum), str(path)))
    return pages


def main():
    parser = argparse.ArgumentParser(
        prog="local-ocr vlm",
        description="Run local MLX Vision-Language OCR on images or PDFs.",
    )
    parser.add_argument(
        "-m",
        "--model",
        default="glm",
        help="Alias (glm, paddle, paddle-6bit, chandra, deepseek, lighton, heritage, kurrent), HF model repo, or local MLX model dir (default: glm)",
    )
    parser.add_argument("--prompt", default=None, help="Override default model prompt")
    parser.add_argument("--max-tokens", type=int, default=4096, help="Max output tokens per page (default: 4096)")
    parser.add_argument("--dpi", type=int, default=200, help="PDF render DPI (default: 200)")
    parser.add_argument(
        "--max-dim",
        type=int,
        default=None,
        help="Resize images/tiles so longest side <= max-dim (default: alias default or 2048; 0 to disable)",
    )
    parser.add_argument(
        "--tiles",
        type=parse_tiles,
        default=(1, 1),
        help="Split each page into overlapping tiles for dense ledgers/censuses: N horizontal strips, "
        "or ROWSxCOLS for a grid on wide sheets (default: 1)",
    )
    parser.add_argument(
        "--region",
        type=parse_region,
        default=None,
        help="Crop each page to x0,y0,x1,y1 (fractions of the page, origin top-left) before tiling, "
        "e.g. 0,0.15,0.45,0.6 for the name columns of a census sheet",
    )
    parser.add_argument(
        "--repetition-penalty",
        type=float,
        default=None,
        help="Penalty on recently generated tokens to stop repeated-cell loops (e.g. 1.1; "
        "default: the alias's own setting, otherwise off)",
    )
    parser.add_argument("--grep", default=None, help="Case-insensitive regex filter on output")
    parser.add_argument("inputs", nargs="+", help="Images, PDFs, or directories")
    args = parser.parse_args()

    if args.model in MODEL_ALIASES:
        model_id, default_prompt = MODEL_ALIASES[args.model]
    else:
        model_id = args.model
        default_prompt = "Transcribe all text on this page faithfully as Markdown."
    defaults = ALIAS_DEFAULTS.get(args.model, {})
    if args.model in LOCAL_MODELS and not Path(model_id).is_dir():
        src, dirname = LOCAL_MODELS[args.model]
        print(
            f"local-ocr vlm: model for '{args.model}' is not converted yet. Run:\n"
            f"  {Path(sys.executable).parent / 'mlx_vlm.convert'} --hf-path {src} --mlx-path {MODELS_DIR / dirname}"
            + (f"\n  cp \"$({Path(sys.executable).parent / 'hf'} download {src} {defaults['prompt_file']})\" {MODELS_DIR / dirname}/" if defaults.get("prompt_file") else ""),
            file=sys.stderr,
        )
        sys.exit(1)
    if defaults.get("prompt_file") and (Path(model_id) / defaults["prompt_file"]).is_file():
        default_prompt = (Path(model_id) / defaults["prompt_file"]).read_text(encoding="utf-8").strip()
    prompt_text = args.prompt if args.prompt is not None else default_prompt
    rep_penalty = args.repetition_penalty if args.repetition_penalty is not None else defaults.get("repetition_penalty")
    max_dim = args.max_dim if args.max_dim is not None else defaults.get("max_dim", 2048)
    gen_kwargs = {}
    if rep_penalty and rep_penalty != 1.0:
        gen_kwargs["repetition_penalty"] = rep_penalty

    rx = re.compile(args.grep, re.IGNORECASE) if args.grep else None

    files = collect_files(args.inputs)
    if not files:
        sys.exit(1)

    t_load0 = time.perf_counter()
    from mlx_vlm import generate, load
    from mlx_vlm.prompt_utils import apply_chat_template
    from mlx_vlm.utils import load_config

    model, processor = load(model_id)
    config = load_config(model_id)
    load_s = time.perf_counter() - t_load0
    print(f"[local-ocr vlm] loaded {model_id} in {load_s:.2f}s", file=sys.stderr)

    formatted_prompt = apply_chat_template(processor, config, prompt_text, num_images=1)

    with tempfile.TemporaryDirectory(prefix="local_ocr_") as tmpdir:
        for fpath in files:
            for page_num, img_path in expand_pages(fpath, args.dpi, max_dim, args.tiles, tmpdir, args.region):
                t0 = time.perf_counter()
                res = generate(
                    model,
                    processor,
                    formatted_prompt,
                    image=[img_path],
                    max_tokens=args.max_tokens,
                    temperature=0.0,
                    verbose=False,
                    **gen_kwargs,
                )
                elapsed = time.perf_counter() - t0
                text = res.text if hasattr(res, "text") else str(res)
                if rx is not None:
                    matching_lines = [ln for ln in text.splitlines() if rx.search(ln)]
                    if not matching_lines:
                        continue
                    print(f"=== {fpath} [page {page_num}, {args.model}, {elapsed:.2f}s] ===")
                    for ln in matching_lines:
                        print(f"  {ln}")
                else:
                    print(f"=== {fpath} [page {page_num}, {args.model}, {elapsed:.2f}s] ===")
                    print(text.strip())


if __name__ == "__main__":
    main()
