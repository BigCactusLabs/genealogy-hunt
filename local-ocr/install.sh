#!/usr/bin/env bash
set -euo pipefail

# Installer for local-ocr on Apple Silicon macOS.
# Usage:
#   ./local-ocr/install.sh              # Apple Vision binary + MLX VLM venv
#   ./local-ocr/install.sh --vision-only # Apple Vision binary only (no MLX venv)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHARE_DIR="${LOCAL_OCR_HOME:-$HOME/.local/share/local-ocr}"
BIN_DIR="${LOCAL_BIN_DIR:-$HOME/.local/bin}"
VISION_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --vision-only) VISION_ONLY=1 ;;
    -h|--help)
      echo "Usage: $0 [--vision-only]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "local-ocr/install.sh targets macOS (Apple Vision + Apple Silicon MLX)." >&2
  exit 1
fi

mkdir -p "$SHARE_DIR/models" "$BIN_DIR"

echo "1/3 Compiling Apple Vision OCR binary (vision-ocr)..."
if ! command -v swiftc >/dev/null 2>&1; then
  echo "error: swiftc not found. Install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi
swiftc -O "$SCRIPT_DIR/vision-ocr.swift" -o "$SHARE_DIR/vision-ocr"
chmod +x "$SHARE_DIR/vision-ocr"

echo "2/3 Installing local-ocr entrypoint and VLM runner..."
cp "$SCRIPT_DIR/vlm_ocr.py" "$SHARE_DIR/vlm_ocr.py"
chmod +x "$SHARE_DIR/vlm_ocr.py"
cp "$SCRIPT_DIR/local-ocr" "$BIN_DIR/local-ocr"
chmod +x "$BIN_DIR/local-ocr"

if [[ "$VISION_ONLY" -eq 0 ]]; then
  echo "3/3 Setting up Python venv for MLX VLM models ($SHARE_DIR/.venv)..."
  if command -v uv >/dev/null 2>&1; then
    uv venv "$SHARE_DIR/.venv" --quiet
    uv pip install --python "$SHARE_DIR/.venv/bin/python" mlx-vlm pillow pypdfium2
  else
    python3 -m venv "$SHARE_DIR/.venv"
    "$SHARE_DIR/.venv/bin/pip" install --upgrade pip
    "$SHARE_DIR/.venv/bin/pip" install mlx-vlm pillow pypdfium2
  fi
else
  echo "3/3 Skipped MLX VLM venv (--vision-only)."
fi

cat <<EOF

Installed:
  CLI:        $BIN_DIR/local-ocr
  Vision bin: $SHARE_DIR/vision-ocr
  VLM runner: $SHARE_DIR/vlm_ocr.py

Make sure $BIN_DIR is on your PATH, then test:
  local-ocr --help

Optional handwriting VLM weights (convert once on Apple Silicon):
  # German Kurrent / Central European 19th-c. script (LightOnOCR-3-1B)
  $SHARE_DIR/.venv/bin/mlx_vlm.convert \\
    --hf-path b-straub/LightOnOCR-3-1B-Historic-German-Handwriting \\
    --mlx-path $SHARE_DIR/models/LightOnOCR-3-1B-Historic-German-Handwriting-bf16

  # English archival handwriting (Yale LightOnOCR-3-4B)
  $SHARE_DIR/.venv/bin/mlx_vlm.convert \\
    --hf-path yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng \\
    --mlx-path $SHARE_DIR/models/LightOnOCR-3-4B-cultural-heritage-eng-bf16
  cp "\$($SHARE_DIR/.venv/bin/hf download yale-cultural-heritage/LightOnOCR-3-4B-cultural-heritage-eng prompt.txt)" \\
    $SHARE_DIR/models/LightOnOCR-3-4B-cultural-heritage-eng-bf16/

  # Pre-converted Hugging Face MLX aliases (auto-download on first run):
  #   -m chandra (ruled U.S. census sheets), -m glm (printed forms/tables)
EOF
