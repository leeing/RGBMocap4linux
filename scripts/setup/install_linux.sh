#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PATH="$HOME/.local/bin:/root/.local/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"
if [[ -d "/usr/local/cuda/bin" ]]; then
  export PATH="/usr/local/cuda/bin:$PATH"
fi
if [[ -e "/dev/dxg" && -d "/usr/lib/wsl/lib" ]]; then
  case ":${LD_LIBRARY_PATH:-}:" in
    *":/usr/lib/wsl/lib:"*) ;;
    *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
  esac
fi

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  cat <<'EOF'
Usage: ./scripts/setup/install_linux.sh [OPTIONS]

Deterministic Linux multi-runtime installer for RGB MoCap.
Provisions:
  - runtime/          (CPython 3.10.22, PyTorch 2.7.1+cu128 — shared profile)
  - runtime_gui/      (PySide6 6.8.3 overlay)
  - runtime_flow/     (FlowHMR overlay)
  - runtime_hand/     (HandFlow overlay)
  - runtime_htd/      (HTD-Refine overlay)
  - runtime_exmr/     (CPython 3.12.10, PyTorch 2.8.0+cu128 — ExMR profile)
  - runtime_character/(Blender 4.5.16 LTS Linux x64)
  - _motion_correction C++17 native solver, 25 auxiliary body assets, Camera Alignment overlay

Options:
  --algo ALGO              Install only selected algorithm runtime(s): all (default),
                           flow, exmr, gvhmr, gvhmr-core, sam31, gui, shared
                           (comma-separated or repeatable, e.g. --algo flow)
  --blender-tarball PATH   Use a local blender-4.5.16-linux-x64.tar.xz archive
  --skip-blender           Skip Blender 4.5 extraction
  --skip-camera-alignment  Skip optional Camera Alignment overlay
  --verify-only            Verify existing runtimes and refresh receipts without reinstalling
  --verify-all             Force full package verification
  --force-reinstall        Recreate runtime directories from scratch
  -h, --help               Show this help message
EOF
  exit 0
fi

# 1. Verify required system tools
missing_tools=()
for cmd in python3 ffmpeg ffprobe cmake g++ git tar; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    missing_tools+=("$cmd")
  fi
done
if (( ${#missing_tools[@]} > 0 )); then
  echo "ERROR: Missing required system tools: ${missing_tools[*]}" >&2
  echo "On Debian/Ubuntu, install prerequisites with:" >&2
  echo "  sudo apt-get update && sudo apt-get install -y build-essential cmake ffmpeg git curl tar xz-utils libegl1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1" >&2
  exit 1
fi

# 2. Find or bootstrap uv
UV_BIN=""
for cand in "$(command -v uv 2>/dev/null || true)" "$HOME/.local/bin/uv" "/root/.local/bin/uv" "$ROOT/.setup/bootstrap-git/uv"; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    UV_BIN="$cand"
    break
  fi
done

if [[ -z "$UV_BIN" ]]; then
  echo "[install_linux.sh] Bootstrapping uv via https://astral.sh/uv/install.sh ..."
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    echo "ERROR: Neither uv, curl, nor wget was found to bootstrap uv." >&2
    exit 1
  fi
  for cand in "$HOME/.local/bin/uv" "/root/.local/bin/uv" "$(command -v uv 2>/dev/null || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      UV_BIN="$cand"
      break
    fi
  done
  if [[ -z "$UV_BIN" ]]; then
    echo "ERROR: uv installation completed but binary was not found in ~/.local/bin/uv." >&2
    exit 1
  fi
fi

echo "[install_linux.sh] Using uv: $UV_BIN ($("$UV_BIN" --version))"
exec python3 -B "$ROOT/tools/linux_install.py" --uv "$UV_BIN" "$@"
