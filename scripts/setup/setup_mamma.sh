#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PATH="$HOME/.local/bin:/root/.local/bin:/usr/local/cuda/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"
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
      echo "Usage: ./scripts/setup/setup_mamma.sh [--yes|--accept-licenses]"
      exit 0
      ;;
  esac
done

echo "MAMMA optional Linux runtime setup. Close RGB MoCap before continuing."
echo "Installs a separate Python 3.11 environment. Models are obtained separately."
echo "Allow about 18 GiB free for installation, excluding models and compiler tools."
echo "Native compilation needs g++ and CUDA Toolkit 12.8 (nvcc)."
echo "Review https://github.com/cuevhv/mamma/blob/main/LICENSE and"
echo "https://github.com/cuevhv/pytorch_sdf/blob/main/LICENSE before proceeding."
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed these licenses and agree to the permitted use. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
fi

exec "$ROOT/runtime/bin/python" -I -X utf8 -B "$ROOT/tools/setup_mamma.py" --accept-licenses
