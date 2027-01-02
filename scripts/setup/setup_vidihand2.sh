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

AUTO_YES=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes|--accept-licenses) AUTO_YES=1 ;;
    -h|--help)
      echo "Usage: ./scripts/setup/setup_vidihand2.sh [--yes|--accept-licenses]"
      exit 0
      ;;
  esac
done

if [[ ! -x "$ROOT/runtime/bin/python" ]]; then
  echo "ERROR: runtime/bin/python not found. Run ./scripts/setup/install_linux.sh first." >&2
  exit 1
fi

if [[ ! -d "$ROOT/runtime_flow" ]]; then
  echo "ERROR: runtime_flow not found. Run ./scripts/setup/install_linux.sh --algo flow first." >&2
  exit 1
fi

echo "Optional ViDiHand2 setup for first-person arm/hand tracking on Linux. Close RGB MoCap before continuing."
echo "Reuses the existing FlowHMR Python runtime."
echo "Review the ViDiHand2 upstream terms at:"
echo "  https://github.com/NTUYWANG103/ViDiHand"
echo "  https://github.com/NTUYWANG103/ViDiHand/blob/main/LICENSE"
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed the upstream terms. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
fi

exec "$ROOT/runtime/bin/python" -I -X utf8 -B "$ROOT/tools/setup_vidihand2.py"
