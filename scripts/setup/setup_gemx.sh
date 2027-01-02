#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PATH="$HOME/.local/bin:/root/.local/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"
if [[ -e "/dev/dxg" && -d "/usr/lib/wsl/lib" ]]; then
  case ":${LD_LIBRARY_PATH:-}:" in
    *":/usr/lib/wsl/lib:"*) ;;
    *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
  esac
fi

if [[ ! -x "$ROOT/runtime/bin/python" ]]; then
  echo "ERROR: runtime/bin/python not found. Run ./scripts/setup/install_linux.sh first." >&2
  exit 1
fi

AUTO_YES=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes|--accept-licenses) AUTO_YES=1 ;;
    -h|--help)
      echo "Usage: ./scripts/setup/setup_gemx.sh [--yes|--accept-licenses]"
      exit 0
      ;;
  esac
done

echo "GEM-X optional Linux setup. Close RGB MoCap before continuing."
echo "Allow 12 GiB of temporary free space for runtime setup. Models are separate."
echo "The pinned NVIDIA Warp wheel needs a Turing or newer GPU and R580-series or newer driver."
echo "Review GEM-X source and weight terms, SOMA-X terms, and the detector notice:"
echo "  https://github.com/NVlabs/GEM-X/blob/4aef1452e5df171deff4f293c08e643eb450981e/LICENSE"
echo "  https://huggingface.co/nvidia/GEM-X"
echo "  https://huggingface.co/nvidia/SOMA-X"
echo "  https://github.com/open-mmlab/mmpose/tree/main/projects/rtmpose"
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed the upstream terms. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
fi

exec "$ROOT/runtime/bin/python" -I -X utf8 -B "$ROOT/tools/setup_gemx.py"
