#!/usr/bin/env python3
"""Reusable census, Soundex, archive.org reel, crop, and montage CLI/module.

Replaces ad-hoc worker REPL loops for NARA census and Soundex microfilms.
All network requests flow through archive_fetch.py.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import archive_fetch  # noqa: E402

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps  # type: ignore

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

VALID_IMAGE_KINDS = {"jpg", "png", "gif", "webp", "tif", "bmp"}
DEFAULT_SWEEP_WIDTH = 2000
FULL_RES_SWEEP_WARN_THRESHOLD = 10
_LEADING_WILDCARD_RE = re.compile(r"(?:^|[\s:(])([*?][^\s)]*)")


def find_leading_wildcards(query: str) -> list[str]:
    """Return any Solr leading-wildcard tokens (e.g. *foo, identifier:*bar*) that time out archive.org."""
    return [m.group(1) for m in _LEADING_WILDCARD_RE.finditer(query or "")]

# Standard NARA American Soundex mapping.
_SOUNDEX_MAP = {
    "B": "1", "F": "1", "P": "1", "V": "1",
    "C": "2", "G": "2", "J": "2", "K": "2", "Q": "2", "S": "2", "X": "2", "Z": "2",
    "D": "3", "T": "3",
    "L": "4",
    "M": "5", "N": "5",
    "R": "6",
}

# Daitch-Mokotoff Soundex coding table: token -> (start, before_vowel, other).
# None means omit coding at that position.
_DM_TABLE: list[tuple[str, tuple[tuple[str, ...] | None, tuple[str, ...] | None, tuple[str, ...] | None]]] = [
    ("SCHTSCH", (("2",), ("4",), ("4",))),
    ("SCHTSH", (("2",), ("4",), ("4",))),
    ("SCHTCH", (("2",), ("4",), ("4",))),
    ("SHTCH", (("2",), ("4",), ("4",))),
    ("STSCH", (("2",), ("4",), ("4",))),
    ("TTSCH", (("4",), ("4",), ("4",))),
    ("ZSCH", (("4",), ("4",), ("4",))),
    ("TSCH", (("4",), ("4",), ("4",))),
    ("DSCH", (("4",), ("4",), ("4",))),
    ("STSH", (("2",), ("4",), ("4",))),
    ("STCH", (("2",), ("4",), ("4",))),
    ("SCHT", (("2",), ("43",), ("43",))),
    ("SHCH", (("2",), ("4",), ("4",))),
    ("SHT", (("2",), ("43",), ("43",))),
    ("SCH", (("4",), ("4",), ("4",))),
    ("STR", (("2",), ("4",), ("4",))),
    ("SZT", (("2",), ("43",), ("43",))),
    ("SZD", (("2",), ("43",), ("43",))),
    ("SZC", (("2",), ("4",), ("4",))),
    ("ZDZ", (("2",), ("4",), ("4",))),
    ("ZH", (("4",), ("4",), ("4",))),
    ("TSH", (("4",), ("4",), ("4",))),
    ("TCH", (("4",), ("4",), ("4",))),
    ("DRS", (("4",), ("4",), ("4",))),
    ("DRZ", (("4",), ("4",), ("4",))),
    ("DZH", (("4",), ("4",), ("4",))),
    ("DZS", (("4",), ("4",), ("4",))),
    ("CHS", (("5",), ("54",), ("54",))),
    ("CK", (("5", "45"), ("5", "45"), ("5", "45"))),
    ("CH", (("5", "4"), ("5", "4"), ("5", "4"))),
    ("CS", (("4",), ("4",), ("4",))),
    ("CZ", (("4",), ("4",), ("4",))),
    ("DS", (("4",), ("4",), ("4",))),
    ("DZ", (("4",), ("4",), ("4",))),
    ("DT", (("3",), ("3",), ("3",))),
    ("IA", (("1",), None, None)),
    ("IE", (("1",), None, None)),
    ("IO", (("1",), None, None)),
    ("IU", (("1",), None, None)),
    ("AI", (("0",), ("1",), None)),
    ("AJ", (("0",), ("1",), None)),
    ("AY", (("0",), ("1",), None)),
    ("AU", (("0",), ("7",), None)),
    ("EI", (("0",), ("1",), None)),
    ("EJ", (("0",), ("1",), None)),
    ("EY", (("0",), ("1",), None)),
    ("EU", (("1",), ("1",), None)),
    ("OI", (("0",), ("1",), None)),
    ("OJ", (("0",), ("1",), None)),
    ("OY", (("0",), ("1",), None)),
    ("UI", (("0",), ("1",), None)),
    ("UJ", (("0",), ("1",), None)),
    ("UY", (("0",), ("1",), None)),
    ("KS", (("5",), ("54",), ("54",))),
    ("KH", (("5",), ("5",), ("5",))),
    ("MN", (None, ("66",), ("66",))),
    ("NM", (None, ("66",), ("66",))),
    ("PF", (("7",), ("7",), ("7",))),
    ("PH", (("7",), ("7",), ("7",))),
    ("QU", (("5",), ("5",), ("5",))),
    ("RS", (("94", "4"), ("94", "4"), ("94", "4"))),
    ("RZ", (("94", "4"), ("94", "4"), ("94", "4"))),
    ("SC", (("2",), ("4",), ("4",))),
    ("SD", (("2",), ("43",), ("43",))),
    ("SH", (("4",), ("4",), ("4",))),
    ("ST", (("2",), ("43",), ("43",))),
    ("SZ", (("4",), ("4",), ("4",))),
    ("TC", (("4",), ("4",), ("4",))),
    ("TH", (("3",), ("3",), ("3",))),
    ("TS", (("4",), ("4",), ("4",))),
    ("TT", (("3",), ("3",), ("3",))),
    ("TZ", (("4",), ("4",), ("4",))),
    ("ZD", (("2",), ("43",), ("43",))),
    ("ZT", (("2",), ("43",), ("43",))),
    ("A", (("0",), None, None)),
    ("B", (("7",), ("7",), ("7",))),
    ("C", (("5", "4"), ("5", "4"), ("5", "4"))),
    ("D", (("3",), ("3",), ("3",))),
    ("E", (("0",), None, None)),
    ("F", (("7",), ("7",), ("7",))),
    ("G", (("5",), ("5",), ("5",))),
    ("H", (("5",), ("5",), None)),
    ("I", (("0",), None, None)),
    ("J", (("1", "4"), ("1", "4"), ("1", "4"))),
    ("K", (("5",), ("5",), ("5",))),
    ("L", (("8",), ("8",), ("8",))),
    ("M", (("6",), ("6",), ("6",))),
    ("N", (("6",), ("6",), ("6",))),
    ("O", (("0",), None, None)),
    ("P", (("7",), ("7",), ("7",))),
    ("Q", (("5",), ("5",), ("5",))),
    ("R", (("9",), ("9",), ("9",))),
    ("S", (("4",), ("4",), ("4",))),
    ("T", (("3",), ("3",), ("3",))),
    ("U", (("0",), None, None)),
    ("V", (("7",), ("7",), ("7",))),
    ("W", (("7",), ("7",), ("7",))),
    ("X", (("5",), ("54",), ("54",))),
    ("Y", (("1",), None, None)),
    ("Z", (("4",), ("4",), ("4",))),
]
_DM_VOWELS = set("AEIOUY")


def _normalize_ascii_letters(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^A-Za-z]", "", stripped).upper()


def soundex(surname: str) -> str:
    """Compute standard NARA American Soundex (1880-1920 U.S. census reels)."""
    letters = _normalize_ascii_letters(surname)
    if not letters:
        return ""
    first = letters[0]
    digits: list[str] = []
    prev_code = _SOUNDEX_MAP.get(first, "")
    for ch in letters[1:]:
        if ch in ("H", "W"):
            continue
        code = _SOUNDEX_MAP.get(ch, "")
        if not code:
            # Vowel (A, E, I, O, U, Y) separates adjacent identical codes.
            prev_code = ""
            continue
        if code != prev_code:
            digits.append(code)
            if len(digits) == 3:
                break
        prev_code = code
    return (first + "".join(digits)).ljust(4, "0")[:4]


def dm_soundex(surname: str) -> list[str]:
    """Compute Daitch-Mokotoff Soundex 6-digit codes for a surname."""
    letters = _normalize_ascii_letters(surname)
    if not letters:
        return []
    # Each branch state: (code_str, prev_digit)
    states: set[tuple[str, str]] = {("", "")}
    i = 0
    n = len(letters)
    while i < n:
        matched = False
        for token, rules in _DM_TABLE:
            if letters.startswith(token, i):
                tlen = len(token)
                if i == 0:
                    choices = rules[0]
                elif i + tlen < n and letters[i + tlen] in _DM_VOWELS:
                    choices = rules[1]
                else:
                    choices = rules[2]
                next_states: set[tuple[str, str]] = set()
                if choices is None:
                    for code_str, _ in states:
                        next_states.add((code_str, ""))
                else:
                    for code_str, prev in states:
                        for c in choices:
                            if len(code_str) >= 6:
                                next_states.add((code_str, c))
                            elif token in ("MN", "NM"):
                                next_states.add(((code_str + c)[:6], c))
                            elif c == prev:
                                next_states.add((code_str, c))
                            elif len(c) == 2 and c[0] == prev:
                                next_states.add(((code_str + c[1])[:6], c))
                            else:
                                next_states.add(((code_str + c)[:6], c))
                states = next_states
                i += tlen
                matched = True
                break
        if not matched:
            i += 1
    return sorted({code_str.ljust(6, "0")[:6] for code_str, _ in states})


def parse_leaf_spec(spec: str, step: int = 1) -> list[int]:
    """Parse leaf spec like '100-120', '100,105,110', or '100-105,120'."""
    if step < 1:
        raise ValueError("--step must be >= 1")
    leaves: list[int] = []
    seen: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            m = re.fullmatch(r"n?(\d+)\s*-\s*n?(\d+)", part, re.I)
            if not m:
                raise ValueError(f"Invalid leaf range: {part!r}")
            start, end = int(m.group(1)), int(m.group(2))
            if end < start:
                raise ValueError(f"Leaf range end < start: {part!r}")
            for leaf in range(start, end + 1, step):
                if leaf not in seen:
                    seen.add(leaf)
                    leaves.append(leaf)
        else:
            m = re.fullmatch(r"n?(\d+)", part, re.I)
            if not m:
                raise ValueError(f"Invalid leaf number: {part!r}")
            leaf = int(m.group(1))
            if leaf not in seen:
                seen.add(leaf)
                leaves.append(leaf)
    return leaves


def parse_region(spec: str) -> tuple[float, float, float, float]:
    """Parse normalized crop region 'x0,y0,x1,y1' with 0 <= x0 < x1 <= 1."""
    try:
        x0, y0, x1, y1 = (float(v.strip()) for v in spec.split(","))
    except ValueError as exc:
        raise ValueError(f"--region expects x0,y0,x1,y1 fractions, got {spec!r}") from exc
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError(f"--region requires 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1, got {spec!r}")
    return x0, y0, x1, y1


def _verify_image_file(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"Image not found: {path}")
    kind = archive_fetch.detect_media_kind(path.read_bytes()[:2048])
    if kind not in VALID_IMAGE_KINDS:
        raise ValueError(f"Not a valid image (detected {kind or 'unknown'}): {path}")
    return kind


def _assert_outside_evidence_dirs(target: Path, label: str) -> Path:
    resolved = target.expanduser().resolve()
    forbidden = {"sources", "evidence"}
    if any(part.lower() in forbidden for part in resolved.parent.parts) or resolved.name.lower() in forbidden:
        raise ValueError(f"Refusing {label} inside project sources/ or evidence/ directory: {resolved}")
    return resolved


def _enhance_pil_image(img: Any) -> Any:
    """Apply contrast stretch + gentle unsharp mask for faint microfilm ink (originals untouched)."""
    rgb = img.convert("RGB")
    stretched = ImageOps.autocontrast(rgb, cutoff=1)
    return stretched.filter(ImageFilter.UnsharpMask(radius=1.5, percent=140, threshold=3))


def crop_image(
    image_path: str | Path,
    region: tuple[float, float, float, float],
    out_path: str | Path,
    *,
    enhance: bool = False,
    allow_project_out: bool = False,
) -> dict[str, Any]:
    """Crop an image using normalized fractional coordinates (PIL with sips fallback)."""
    src = Path(image_path).expanduser()
    out = (
        Path(out_path).expanduser().resolve()
        if allow_project_out
        else _assert_outside_evidence_dirs(Path(out_path), "--out")
    )
    _verify_image_file(src)
    x0, y0, x1, y1 = region
    out.parent.mkdir(parents=True, exist_ok=True)

    if HAS_PIL:
        with Image.open(src) as img:
            w, h = img.size
            box = (int(round(x0 * w)), int(round(y0 * h)), int(round(x1 * w)), int(round(y1 * h)))
            cropped = img.crop(box)
            if enhance:
                cropped = _enhance_pil_image(cropped)
            if out.suffix.lower() in (".jpg", ".jpeg") and cropped.mode not in ("RGB", "L"):
                cropped = cropped.convert("RGB")
            save_kwargs = {"quality": 92} if out.suffix.lower() in (".jpg", ".jpeg") else {}
            cropped.save(out, **save_kwargs)
            cw, ch = cropped.size
        return {
            "status": "ok",
            "method": "pil",
            "source": str(src),
            "out": str(out),
            "region": list(region),
            "enhanced": enhance,
            "source_size": [w, h],
            "crop_size": [cw, ch],
        }
    if enhance:
        raise RuntimeError("Pillow (PIL) is required for --enhance contrast stretching.")

    if shutil.which("sips"):
        info = subprocess.run(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(src)],
            check=True, capture_output=True, text=True,
        ).stdout
        mw = re.search(r"pixelWidth:\s*(\d+)", info)
        mh = re.search(r"pixelHeight:\s*(\d+)", info)
        if not mw or not mh:
            raise RuntimeError(f"Could not read dimensions via sips: {src}")
        w, h = int(mw.group(1)), int(mh.group(1))
        ox = int(round(x0 * w))
        oy = int(round(y0 * h))
        cw = max(1, int(round((x1 - x0) * w)))
        ch = max(1, int(round((y1 - y0) * h)))
        subprocess.run(
            ["sips", "--cropOffset", str(oy), str(ox), "--cropToHeightWidth", str(ch), str(cw), str(src), "--out", str(out)],
            check=True, capture_output=True, text=True,
        )
        return {
            "status": "ok",
            "method": "sips",
            "source": str(src),
            "out": str(out),
            "region": list(region),
            "source_size": [w, h],
            "crop_size": [cw, ch],
        }

    raise RuntimeError("Neither Pillow (PIL) nor macOS sips is available for cropping.")


def _load_label_font(size: int = 16):
    if not HAS_PIL:
        return None
    for candidate in (
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
    ):
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def build_montage(
    images: list[str | Path],
    region: tuple[float, float, float, float],
    out_path: str | Path,
    *,
    cols: int = 4,
    cell_width: int = 500,
    pad: int = 8,
    header_height: int = 26,
    enhance: bool = False,
) -> dict[str, Any]:
    """Build a labeled contact-sheet montage across multiple leaves for fast scanning."""
    if not HAS_PIL:
        raise RuntimeError("Pillow (PIL) is required to build contact-sheet montages.")
    if cols < 1:
        raise ValueError("--cols must be >= 1")
    x0, y0, x1, y1 = region

    tiles: list[tuple[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for raw in images:
        p = Path(raw).expanduser()
        try:
            _verify_image_file(p)
        except Exception as exc:
            skipped.append({"path": str(p), "reason": str(exc)})
            continue
        with Image.open(p) as img:
            w, h = img.size
            box = (int(round(x0 * w)), int(round(y0 * h)), int(round(x1 * w)), int(round(y1 * h)))
            crop = img.crop(box).convert("RGB")
            if enhance:
                crop = _enhance_pil_image(crop)
            if crop.width > cell_width:
                ratio = cell_width / crop.width
                crop = crop.resize((cell_width, max(1, int(round(crop.height * ratio)))), Image.Resampling.LANCZOS)
            tiles.append((p.name, crop))

    if not tiles:
        raise ValueError(f"No valid images to montage (skipped={skipped})")

    actual_cols = min(cols, len(tiles))
    rows = (len(tiles) + actual_cols - 1) // actual_cols
    max_tw = max(t.width for _, t in tiles)
    max_th = max(t.height for _, t in tiles)
    cell_w = max_tw
    cell_h = max_th + header_height

    canvas_w = pad + actual_cols * (cell_w + pad)
    canvas_h = pad + rows * (cell_h + pad)
    canvas = Image.new("RGB", (canvas_w, canvas_h), (24, 24, 27))
    draw = ImageDraw.Draw(canvas)
    font = _load_label_font(15)

    for idx, (label, tile) in enumerate(tiles):
        r, c = divmod(idx, actual_cols)
        ox = pad + c * (cell_w + pad)
        oy = pad + r * (cell_h + pad)
        draw.rectangle([ox, oy, ox + cell_w, oy + header_height], fill=(39, 39, 42))
        draw.text((ox + 6, oy + 4), label, fill=(244, 244, 245), font=font)
        canvas.paste(tile, (ox, oy + header_height))

    out = _assert_outside_evidence_dirs(Path(out_path), "--out")
    out.parent.mkdir(parents=True, exist_ok=True)
    save_kwargs = {"quality": 90} if out.suffix.lower() in (".jpg", ".jpeg") else {}
    canvas.save(out, **save_kwargs)

    return {
        "status": "ok",
        "out": str(out),
        "count": len(tiles),
        "cols": actual_cols,
        "rows": rows,
        "size": [canvas_w, canvas_h],
        "region": list(region),
        "enhanced": enhance,
        "labels": [label for label, _ in tiles],
        "skipped": skipped,
    }


def inspect_images(images: list[str | Path]) -> dict[str, Any]:
    """Inspect image dimensions, file size, and magic-byte validity."""
    items: list[dict[str, Any]] = []
    errors = 0
    for raw in images:
        p = Path(raw).expanduser()
        if not p.exists():
            errors += 1
            items.append({"path": str(p), "ok": False, "error": "file not found"})
            continue
        size_bytes = p.stat().st_size
        kind = archive_fetch.detect_media_kind(p.read_bytes()[:2048])
        if kind not in VALID_IMAGE_KINDS:
            errors += 1
            items.append({
                "path": str(p),
                "ok": False,
                "bytes": size_bytes,
                "media_kind": kind or "unknown",
                "error": f"not a valid image ({kind or 'unknown'})",
            })
            continue
        w = h = None
        mode = None
        if HAS_PIL:
            with Image.open(p) as im:
                w, h = im.size
                mode = im.mode
        elif shutil.which("sips"):
            info = subprocess.run(
                ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(p)],
                check=False, capture_output=True, text=True,
            ).stdout
            mw = re.search(r"pixelWidth:\s*(\d+)", info)
            mh = re.search(r"pixelHeight:\s*(\d+)", info)
            if mw and mh:
                w, h = int(mw.group(1)), int(mh.group(1))
        items.append({
            "path": str(p),
            "name": p.name,
            "ok": True,
            "media_kind": kind,
            "bytes": size_bytes,
            "width": w,
            "height": h,
            "mode": mode,
        })
    return {
        "status": "ok" if errors == 0 else ("partial" if errors < len(items) else "error"),
        "count": len(items),
        "error_count": errors,
        "images": items,
    }


def slice_strips(
    image_path: str | Path,
    rows: int,
    out_dir: str | Path,
    *,
    region: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    overlap: float = 0.05,
    enhance: bool = False,
) -> dict[str, Any]:
    """Slice an image (or sub-region) into N overlapping horizontal bands for reading/OCR."""
    if rows < 1:
        raise ValueError("--rows must be >= 1")
    if not (0.0 <= overlap < 0.5):
        raise ValueError("--overlap must be in [0.0, 0.5)")
    src = Path(image_path).expanduser()
    out_root = _assert_outside_evidence_dirs(Path(out_dir), "--out-dir")
    _verify_image_file(src)
    out_root.mkdir(parents=True, exist_ok=True)

    x0, y0, x1, y1 = region
    span_y = y1 - y0
    band_h = span_y / rows
    pad_y = band_h * overlap
    stem = archive_fetch._sanitize_name(src.stem)
    strips: list[dict[str, Any]] = []
    for idx in range(rows):
        sy0 = max(y0, y0 + idx * band_h - (pad_y if idx > 0 else 0.0))
        sy1 = min(y1, y0 + (idx + 1) * band_h + (pad_y if idx < rows - 1 else 0.0))
        strip_out = out_root / f"{stem}_strip{idx + 1:02d}of{rows:02d}.jpg"
        res = crop_image(src, (x0, sy0, x1, sy1), strip_out, enhance=enhance)
        strips.append({
            "index": idx + 1,
            "path": res["out"],
            "region": [round(x0, 4), round(sy0, 4), round(x1, 4), round(sy1, 4)],
            "crop_size": res["crop_size"],
        })
    return {
        "status": "ok",
        "source": str(src),
        "out_dir": str(out_root),
        "rows": rows,
        "overlap": overlap,
        "enhanced": enhance,
        "strips": strips,
    }


def _cmd_reels(args: argparse.Namespace) -> int:
    leading = find_leading_wildcards(args.query)
    if leading and not getattr(args, "allow_leading_wildcard", False):
        print(
            json.dumps(
                {
                    "status": "error",
                    "query": args.query,
                    "leading_wildcards": leading,
                    "reason": (
                        f"Leading wildcard {leading[0]!r} in --query causes archive.org/advancedsearch.php timeouts; "
                        "use a prefix or exact term (e.g. identifier:populationschedu* or title:Ohio), "
                        "or pass --allow-leading-wildcard to override."
                    ),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 2
    qs = urllib.parse.urlencode(
        [
            ("q", args.query),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "volume"),
            ("fl[]", "year"),
            ("fl[]", "description"),
            ("rows", str(args.rows)),
            ("output", "json"),
        ]
    )
    url = f"https://archive.org/advancedsearch.php?{qs}"
    res = archive_fetch.fetch_url(
        url,
        project=args.project,
        run_id=args.run_id,
        max_requests=args.max_requests,
        max_host_requests=args.max_host_requests,
    )
    if res["status"] != "ok":
        exit_code = int(res.pop("exit_code", 1))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return exit_code
    payload = json.loads(Path(res["cache_path"]).read_text(encoding="utf-8", errors="replace"))
    docs = payload.get("response", {}).get("docs", [])
    print(json.dumps({"status": "ok", "query": args.query, "num_found": payload.get("response", {}).get("numFound", len(docs)), "reels": docs}, indent=2, ensure_ascii=False))
    return 0


def _cmd_reel_meta(args: argparse.Namespace) -> int:
    ident = urllib.parse.quote(args.archive_org_id.strip(), safe="")
    url = f"https://archive.org/metadata/{ident}"
    res = archive_fetch.fetch_url(
        url,
        project=args.project,
        run_id=args.run_id,
        max_requests=args.max_requests,
        max_host_requests=args.max_host_requests,
    )
    if res["status"] != "ok":
        exit_code = int(res.pop("exit_code", 1))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return exit_code
    payload = json.loads(Path(res["cache_path"]).read_text(encoding="utf-8", errors="replace"))
    md = payload.get("metadata", {}) or {}
    files = payload.get("files", []) or []
    image_count = md.get("imagecount")
    if image_count is not None:
        try:
            image_count = int(image_count)
        except (TypeError, ValueError):
            pass
    else:
        jp2_files = [f for f in files if str(f.get("name", "")).lower().endswith(("_jp2.zip", ".jp2"))]
        image_count = len(jp2_files) if jp2_files else None
    desc = md.get("description", "")
    if isinstance(desc, list):
        desc = " | ".join(str(x) for x in desc)
    counties = sorted(set(re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+(?:County|Co\.)", str(desc))))
    out = {
        "status": "ok",
        "identifier": md.get("identifier", args.archive_org_id),
        "title": md.get("title"),
        "volume": md.get("volume"),
        "year": md.get("year") or md.get("date"),
        "leaf_count": image_count,
        "counties_detected": counties,
        "description": desc,
        "cache_path": res["cache_path"],
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_fetch_leaves(args: argparse.Namespace) -> int:
    try:
        leaves = parse_leaf_spec(args.leaves, step=args.step)
    except ValueError as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, indent=2))
        return 2
    if args.max_pages < 1:
        print(json.dumps({"status": "error", "reason": "--max-pages must be >= 1"}, indent=2))
        return 2
    effective_width = 0 if getattr(args, "full", False) else args.width
    if effective_width < 0:
        print(json.dumps({"status": "error", "reason": "--width must be >= 0"}, indent=2))
        return 2

    raw_ident = args.archive_org_id or getattr(args, "item_id", None)
    if not raw_ident:
        print(json.dumps({"status": "error", "reason": "Provide archive_org_id (positional or via --item)."}, indent=2))
        return 2
    if args.archive_org_id and getattr(args, "item_id", None) and args.archive_org_id != args.item_id:
        print(json.dumps({"status": "error", "reason": "Conflicting positional archive_org_id and --item values."}, indent=2))
        return 2
    ident = raw_ident.strip()
    safe_ident = archive_fetch._sanitize_name(ident)
    raw_out_dir = Path(args.out_dir).expanduser() if args.out_dir else (
        archive_fetch.default_cache_root() / archive_fetch._sanitize_name(args.project) / "derived" / "leaves" / safe_ident
    )
    try:
        out_dir = _assert_outside_evidence_dirs(raw_out_dir, "--out-dir")
    except ValueError as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, indent=2))
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    capped_leaves = leaves[: args.max_pages]
    cap_next_leaf: int | None = leaves[args.max_pages] if len(leaves) > args.max_pages else None
    stopped_reason: str | None = "max_pages_cap" if cap_next_leaf is not None else None
    width_tag = str(effective_width) if effective_width > 0 else "full"
    exit_code = 0
    stop_status: str | None = None
    first_failed_leaf: int | None = None
    stop_leaf: int | None = None

    fetched: list[dict[str, Any]] = []
    skipped_existing: list[int] = []
    errors: list[dict[str, Any]] = []

    for leaf in capped_leaves:
        suffix = f"_w{effective_width}" if effective_width > 0 else ""
        url = f"https://archive.org/download/{urllib.parse.quote(ident, safe='')}/page/n{leaf}{suffix}.jpg"
        dest = out_dir / f"{safe_ident}_w{width_tag}_n{leaf:04d}.jpg"
        if not args.no_cache and dest.exists():
            kind = archive_fetch.detect_media_kind(dest.read_bytes()[:64])
            if kind in VALID_IMAGE_KINDS:
                skipped_existing.append(leaf)
                continue
        res = archive_fetch.fetch_url(
            url,
            project=args.project,
            run_id=args.run_id,
            max_requests=args.max_requests,
            max_host_requests=args.max_host_requests,
            expect_image=True,
            use_cache=not args.no_cache,
            out_path=dest,
        )
        if res["status"] == "ok":
            fetched.append({
                "leaf": leaf,
                "path": str(dest),
                "bytes": res.get("bytes"),
                "media_kind": res.get("media_kind"),
                "cached": res.get("cached", False),
            })
        elif res["status"] in ("blocked", "budget_exceeded"):
            stopped_reason = f"{res['status']}: {res.get('reason', '')}"
            stop_status = res["status"]
            stop_leaf = leaf
            if first_failed_leaf is None:
                first_failed_leaf = leaf
            exit_code = int(res.get("exit_code", 3 if res["status"] == "blocked" else 4))
            errors.append({"leaf": leaf, "status": res["status"], "reason": res.get("reason")})
            break
        else:
            if first_failed_leaf is None:
                first_failed_leaf = leaf
            errors.append({"leaf": leaf, "status": res["status"], "reason": res.get("reason")})

    if stop_status is not None:
        status = stop_status
        candidates = [x for x in (first_failed_leaf, stop_leaf) if x is not None]
        resume_cursor = min(candidates) if candidates else None
    elif errors:
        status = "partial" if (fetched or skipped_existing) else "error"
        exit_code = 1
        resume_cursor = first_failed_leaf
    else:
        status = "ok"
        exit_code = 0
        resume_cursor = cap_next_leaf

    summary: dict[str, Any] = {
        "status": status,
        "archive_org_id": ident,
        "width": width_tag,
        "out_dir": str(out_dir),
        "requested_count": len(leaves),
        "attempted_count": len(fetched) + len(skipped_existing) + len(errors),
        "max_pages": args.max_pages,
        "fetched": fetched,
        "skipped_existing": skipped_existing,
        "errors": errors,
        "stopped_reason": stopped_reason,
        "resume_cursor": resume_cursor,
    }
    if effective_width == 0 and len(capped_leaves) > FULL_RES_SWEEP_WARN_THRESHOLD:
        summary["warning"] = (
            f"Full-resolution (--full / --width 0) requested for {len(capped_leaves)} leaves; "
            f"prefer default --width {DEFAULT_SWEEP_WIDTH} (or 1600 for Soundex) for initial sweeps "
            "and --full only for confirmed hits."
        )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return exit_code


def _cmd_crop(args: argparse.Namespace) -> int:
    try:
        region = parse_region(args.region)
        res = crop_image(
            args.image,
            region,
            args.out,
            enhance=args.enhance,
            allow_project_out=bool(getattr(args, "allow_project_out", False)),
        )
    except Exception as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, indent=2))
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_montage(args: argparse.Namespace) -> int:
    try:
        region = parse_region(args.region)
        if args.out:
            out_path = Path(args.out).expanduser()
        else:
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            out_path = archive_fetch.default_cache_root() / archive_fetch._sanitize_name(args.project) / "derived" / f"montage-{ts}.jpg"
        res = build_montage(args.images, region, out_path, cols=args.cols, cell_width=args.cell_width, enhance=args.enhance)
    except Exception as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, indent=2))
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    res = inspect_images(args.images)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["error_count"] == 0 else 1


def _cmd_strips(args: argparse.Namespace) -> int:
    try:
        region = parse_region(args.region) if args.region else (0.0, 0.0, 1.0, 1.0)
        src = Path(args.image).expanduser()
        if args.out_dir:
            out_dir = Path(args.out_dir).expanduser()
        else:
            stem = archive_fetch._sanitize_name(src.stem)
            out_dir = archive_fetch.default_cache_root() / archive_fetch._sanitize_name(args.project) / "derived" / "strips" / stem
        res = slice_strips(src, args.rows, out_dir, region=region, overlap=args.overlap, enhance=args.enhance)
    except Exception as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, indent=2))
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_soundex(args: argparse.Namespace) -> int:
    code = soundex(args.surname)
    if args.plain:
        print(code)
    else:
        print(json.dumps({"surname": args.surname, "soundex": code}))
    return 0


def _cmd_dm_soundex(args: argparse.Namespace) -> int:
    codes = dm_soundex(args.surname)
    if args.plain:
        print(" ".join(codes))
    else:
        print(json.dumps({"surname": args.surname, "dm_soundex": codes}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Census, Soundex, crop, and montage helper")
    sub = p.add_subparsers(dest="command", required=True)

    sp_reels = sub.add_parser("reels", help="Search archive.org NARA census or Soundex reels")
    sp_reels.add_argument("--query", required=True, help="archive.org advancedsearch query (prefix/exact; no leading wildcards)")
    sp_reels.add_argument("--allow-leading-wildcard", action="store_true", help="Override leading-wildcard timeout guard")
    sp_reels.add_argument("--rows", type=int, default=25)
    sp_reels.add_argument("--project", default="default")
    sp_reels.add_argument("--run-id", default=None)
    sp_reels.add_argument("--max-requests", type=int, default=50)
    sp_reels.add_argument("--max-host-requests", type=int, default=None)
    sp_reels.set_defaults(func=_cmd_reels)

    sp_meta = sub.add_parser("reel-meta", help="Fetch archive.org metadata for a reel")
    sp_meta.add_argument("archive_org_id")
    sp_meta.add_argument("--project", default="default")
    sp_meta.add_argument("--run-id", default=None)
    sp_meta.add_argument("--max-requests", type=int, default=50)
    sp_meta.add_argument("--max-host-requests", type=int, default=None)
    sp_meta.set_defaults(func=_cmd_reel_meta)

    sp_leaves = sub.add_parser("fetch-leaves", help="Download census/Soundex leaves via archive_fetch with hard cap")
    sp_leaves.add_argument("archive_org_id", nargs="?", default=None, help="Archive.org item identifier")
    sp_leaves.add_argument("--item", dest="item_id", default=None, help="Alias for positional archive_org_id")
    sp_leaves.add_argument("--leaves", required=True, help="Range/list e.g. 100-120 or 100,105,110")
    sp_leaves.add_argument("--step", type=int, default=1)
    sp_leaves.add_argument(
        "--width",
        type=int,
        default=DEFAULT_SWEEP_WIDTH,
        help=f"Width suffix (_w<N>) for sweeps (default: {DEFAULT_SWEEP_WIDTH}; 1600 for Soundex; 0 or --full for original)",
    )
    sp_leaves.add_argument(
        "--full",
        action="store_true",
        help="Fetch full-resolution originals (alias for --width 0; use on confirmed hits rather than broad sweeps)",
    )
    sp_leaves.add_argument("--project", required=True)
    sp_leaves.add_argument("--run-id", required=True)
    sp_leaves.add_argument("--max-pages", type=int, default=30)
    sp_leaves.add_argument("--max-requests", type=int, default=80)
    sp_leaves.add_argument("--max-host-requests", type=int, default=None)
    sp_leaves.add_argument("--out-dir", default=None)
    sp_leaves.add_argument("--no-cache", action="store_true")
    sp_leaves.set_defaults(func=_cmd_fetch_leaves)

    sp_crop = sub.add_parser("crop", help="Crop an image using normalized fractional coordinates")
    sp_crop.add_argument("image")
    sp_crop.add_argument("--region", required=True, help="x0,y0,x1,y1 in [0,1]")
    sp_crop.add_argument("--out", required=True)
    sp_crop.add_argument("--enhance", action="store_true", help="Apply contrast stretch + sharpen for faint ink")
    sp_crop.add_argument(
        "--allow-project-out",
        action="store_true",
        help="Lead opt-in: allow writing verified crop directly into project sources/ or evidence/",
    )
    sp_crop.set_defaults(func=_cmd_crop)

    sp_montage = sub.add_parser("montage", help="Build a labeled contact-sheet montage across leaves")
    sp_montage.add_argument("images", nargs="+")
    sp_montage.add_argument("--region", required=True, help="x0,y0,x1,y1 in [0,1]")
    sp_montage.add_argument("--cols", type=int, default=4)
    sp_montage.add_argument("--cell-width", type=int, default=500)
    sp_montage.add_argument("--enhance", action="store_true", help="Apply contrast stretch + sharpen for faint ink")
    sp_montage.add_argument("--out", default=None)
    sp_montage.add_argument("--project", default="default")
    sp_montage.set_defaults(func=_cmd_montage)

    sp_info = sub.add_parser("info", help="Inspect image dimensions, byte sizes, and magic-byte validity")
    sp_info.add_argument("images", nargs="+")
    sp_info.set_defaults(func=_cmd_info)

    sp_strips = sub.add_parser("strips", help="Slice a tall census/register image into overlapping horizontal bands")
    sp_strips.add_argument("image")
    sp_strips.add_argument("--rows", type=int, default=4, help="Number of horizontal strips (default: 4)")
    sp_strips.add_argument("--region", default=None, help="Optional x0,y0,x1,y1 sub-region before slicing")
    sp_strips.add_argument("--overlap", type=float, default=0.05, help="Fractional band overlap in [0, 0.5) (default: 0.05)")
    sp_strips.add_argument("--enhance", action="store_true", help="Apply contrast stretch + sharpen for faint ink")
    sp_strips.add_argument("--out-dir", default=None)
    sp_strips.add_argument("--project", default="default")
    sp_strips.set_defaults(func=_cmd_strips)

    sp_sx = sub.add_parser("soundex", help="Compute NARA American Soundex code")
    sp_sx.add_argument("surname")
    sp_sx.add_argument("--plain", action="store_true")
    sp_sx.set_defaults(func=_cmd_soundex)

    sp_dm = sub.add_parser("dm-soundex", help="Compute Daitch-Mokotoff Soundex codes")
    sp_dm.add_argument("surname")
    sp_dm.add_argument("--plain", action="store_true")
    sp_dm.set_defaults(func=_cmd_dm_soundex)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
