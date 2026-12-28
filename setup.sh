#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OS="$(uname -s)"
ARCH="$(uname -m)"

echo "==> pdf2epub setup ($OS/$ARCH)"

if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: uv is required. Install from https://docs.astral.sh/uv/" >&2
  exit 1
fi

# 1. Sync core + platform-conditioned dependencies via pyproject.toml & uv.lock
if [[ "$OS" == "Darwin" && "$ARCH" == "arm64" ]]; then
  echo "==> Apple Silicon detected: syncing with MLX backend (moganai/MoganOCR-TR-MLX-8bit)..."
  uv sync
elif command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  echo "==> NVIDIA CUDA GPU detected: syncing with CUDA extra..."
  uv sync --extra cuda
else
  echo "==> CPU mode detected: syncing core dependencies..."
  uv sync
  echo "==> Checking llama-server for GGUF backend..."
  LLAMA_CACHE="$HOME/.cache/pdf2epub/llama-bin"
  if command -v llama-server >/dev/null 2>&1 || find "$LLAMA_CACHE" -name llama-server -type f 2>/dev/null | grep -q .; then
    echo "    llama-server already available."
  elif [[ "$OS" == "Linux" && "$ARCH" == "x86_64" ]]; then
    echo "==> Downloading latest prebuilt llama.cpp Linux x64 binary to $LLAMA_CACHE..."
    mkdir -p "$LLAMA_CACHE"
    ASSET_URL="$(uv run python -c '
import json, urllib.request
req = urllib.request.Request(
    "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest",
    headers={"User-Agent": "pdf2epub-setup"},
)
rel = json.loads(urllib.request.urlopen(req, timeout=30).read())
for a in rel.get("assets", []):
    n = a["name"]
    if "ubuntu-x64" in n and (n.endswith(".tar.gz") or n.endswith(".zip")) and "vulkan" not in n and "rocm" not in n and "sycl" not in n:
        print(a["browser_download_url"])
        break
')"
    if [[ -z "$ASSET_URL" ]]; then
      echo "ERROR: Could not locate llama.cpp release asset. Install llama.cpp manually or set LLAMA_SERVER_BIN." >&2
      exit 1
    fi
    TMP_ARC="$LLAMA_CACHE/llama_release"
    curl -fsSL "$ASSET_URL" -o "$TMP_ARC"
    if [[ "$ASSET_URL" == *.tar.gz ]]; then
      tar -xzf "$TMP_ARC" -C "$LLAMA_CACHE"
    else
      unzip -qo "$TMP_ARC" -d "$LLAMA_CACHE"
    fi
    rm -f "$TMP_ARC"
    echo "    Installed llama-server under $LLAMA_CACHE"
  else
    echo "NOTE: Install llama.cpp for your platform (e.g. 'brew install llama.cpp') or set LLAMA_SERVER_BIN."
  fi
fi

# 2. Verify detected backend
echo "==> Verifying setup..."
uv run python -c "
from modules.ocr_backend import detect_ocr_backend, effective_cpu_threads
print(f'Ready! OCR backend={detect_ocr_backend()} | cpu_threads={effective_cpu_threads()}')
"
echo "Activate with: source .venv/bin/activate"
