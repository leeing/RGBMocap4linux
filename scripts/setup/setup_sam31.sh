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

if [[ ! -x "$ROOT/runtime_exmr/bin/python" ]]; then
  echo "ERROR: runtime_exmr/bin/python not found. Run ./scripts/setup/install_linux.sh first." >&2
  exit 1
fi

AUTO_YES=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes|--accept-licenses) AUTO_YES=1 ;;
    -h|--help)
      echo "Usage: ./scripts/setup/setup_sam31.sh [--yes|--accept-licenses]"
      exit 0
      ;;
  esac
done

echo "Optional SAM 3.1 setup for Linux. Close RGB MoCap before continuing."
echo "Reuses the existing ExMR Python 3.12 and CUDA 12.8 runtime."
echo "Review the SAM terms at:"
echo "  https://github.com/facebookresearch/sam3/blob/f1647e8d0c1d280991f4d1b7d974c2704537fe66/LICENSE"
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed the upstream terms. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
fi

exec "$ROOT/runtime_exmr/bin/python" -I -X utf8 -B "$ROOT/tools/setup_sam31.py"
