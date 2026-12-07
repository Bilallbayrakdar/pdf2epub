#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OS="$(uname -s)"
ARCH="$(uname -m)"

echo "==> pdf2epub setup ($OS/$ARCH)"

# 1. Create virtual environment (prefer uv)
if command -v uv >/dev/null 2>&1; then
  [ -d .venv ] || uv venv .venv
  INSTALLER="uv pip install --python .venv/bin/python"
else
  [ -d .venv ] || python3 -m venv .venv
  INSTALLER=".venv/bin/pip install"
fi

# 2. Install core + platform-conditioned Python packages
echo "==> Installing Python requirements..."
$INSTALLER -r requirements.txt

# 3. Configure local MoganOCR-TR backend for this machine
if [[ "$OS" == "Darwin" && "$ARCH" == "arm64" ]]; then
  echo "==> Apple Silicon detected: MLX backend ready (moganai/MoganOCR-TR-MLX-8bit)."
  echo "    (No llama.cpp installation required on Apple Silicon.)"
elif command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  echo "==> NVIDIA CUDA GPU detected: installing transformers + accelerate..."
  $INSTALLER torch transformers accelerate
else
  echo "==> CPU mode detected: checking llama-server for GGUF backend..."
  LLAMA_CACHE="$HOME/.cache/pdf2epub/llama-bin"
  if command -v llama-server >/dev/null 2>&1 || find "$LLAMA_CACHE" -name llama-server -type f 2>/dev/null | grep -q .; then
    echo "    llama-server already available."
  elif [[ "$OS" == "Linux" && "$ARCH" == "x86_64" ]]; then
    echo "==> Downloading latest prebuilt llama.cpp Linux x64 binary to $LLAMA_CACHE..."
    mkdir -p "$LLAMA_CACHE"
    ASSET_URL="$(.venv/bin/python -c '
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

# 4. Verify detected backend
echo "==> Verifying setup..."
.venv/bin/python -c "
from modules.ocr_backend import detect_ocr_backend, effective_cpu_threads
print(f'Ready! OCR backend={detect_ocr_backend()} | cpu_threads={effective_cpu_threads()}')
"
echo "Activate with: source .venv/bin/activate"
