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
      echo "Usage: ./scripts/setup/setup_mose3.sh [--yes|--accept-licenses]"
      exit 0
      ;;
  esac
done

echo "Optional MoSE3 setup for Track Object on Linux. Close RGB MoCap before continuing."
echo "Reuses the existing ExMR Python 3.12 runtime."
echo "Review the MoSE3 CC BY-NC 4.0 terms at:"
echo "  https://huggingface.co/mose3-tracker/MoSE3"
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed the upstream terms. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
fi

exec "$ROOT/runtime_exmr/bin/python" -I -X utf8 -B "$ROOT/tools/setup_mose3.py"
