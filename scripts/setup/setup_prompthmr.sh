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
WITH_CAMERA=""
ASK_CAMERA=1
for arg in "$@"; do
  case "$arg" in
    -y|--yes|--accept-licenses) AUTO_YES=1 ;;
    --camera) WITH_CAMERA="--camera"; ASK_CAMERA=0 ;;
    --no-camera) WITH_CAMERA=""; ASK_CAMERA=0 ;;
    -h|--help)
      echo "Usage: ./scripts/setup/setup_prompthmr.sh [--yes|--accept-licenses] [--camera|--no-camera]"
      exit 0
      ;;
  esac
done

echo "PromptHMR optional Linux runtime setup. Close RGB MoCap first."
echo "Separate Python 3.11, Torch 2.7.1 CUDA 12.8. Models are obtained separately."
echo "Allow about 18 GiB free for setup, excluding models and compiler tools."
echo "Native SAM2 build needs g++ and CUDA Toolkit 12.8 (nvcc)."
echo "Review https://github.com/yufu-wang/PromptHMR/blob/main/LICENSE"
echo "Non-commercial scientific research use only; other dependencies have separate licenses."
if (( AUTO_YES == 0 )); then
  read -r -p "I reviewed these licenses and agree to the permitted use. Continue? [y/N] " reply
  if [[ ! "$reply" =~ ^[Yy]$ ]]; then
    exit 1
  fi
  if (( ASK_CAMERA == 1 )); then
    echo "Optional moving-camera support uses DroidCalib [AGPL-3.0], LieTorch and Metric3D."
    echo "Review https://github.com/boschresearch/DroidCalib/blob/main/LICENSE"
    echo "and https://github.com/YvanYin/Metric3D/blob/main/LICENSE before choosing y."
    read -r -p "Prepare moving-camera support as well? [y/N] " cam_reply
    if [[ "$cam_reply" =~ ^[Yy]$ ]]; then
      WITH_CAMERA="--camera"
    fi
  fi
fi

extra_args=()
[[ -n "$WITH_CAMERA" ]] && extra_args+=("$WITH_CAMERA")
exec "$ROOT/runtime/bin/python" -I -X utf8 -B "$ROOT/tools/setup_prompthmr.py" --accept-licenses "${extra_args[@]}"
