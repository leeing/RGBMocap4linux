#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

export PATH="$HOME/.local/bin:/root/.local/bin:/usr/local/cuda/bin:/usr/lib/wsl/lib:${PATH:-/usr/local/bin:/usr/bin:/bin}"
if [[ -e "/dev/dxg" && -d "/usr/lib/wsl/lib" ]]; then
  case ":${LD_LIBRARY_PATH:-}:" in
    *":/usr/lib/wsl/lib:"*) ;;
    *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
  esac
fi

if [[ -z "${RGB_MOCAP_DATA:-}" && -d "/root/RGBMocap4linux/models" && "$ROOT" != "/root/RGBMocap4linux" ]]; then
  export RGB_MOCAP_DATA="/root/RGBMocap4linux"
fi

PORT="${PORT:-7860}"
HOST="${HOST:-0.0.0.0}"

for arg in "$@"; do
  case "$arg" in
    --port=*) PORT="${arg#--port=}" ;;
    --host=*) HOST="${arg#--host=}" ;;
    -h|--help)
      echo "Usage: ./rgbmocap-sambody4d-gradio.sh [--host=0.0.0.0] [--port=7860]"
      exit 0
      ;;
  esac
done

PY="$ROOT/runtime_sambody4d/bin/python"
ENG="$ROOT/third_party/sam-body4d"
if [[ ! -x "$PY" || ! -f "$ENG/app.py" ]]; then
  echo "ERROR: SAM-Body4D runtime is not installed. Run ./setup_sambody4d.sh first." >&2
  exit 1
fi

# Preflight checkpoint check (fails cleanly with HF instructions if gated weights are missing)
python3 -X utf8 -B -c "
import sys
sys.path.insert(0, '$ROOT')
from mocap.sambody4d_runtime import configuration, checkpoint_root, ready_checkpoints, format_missing_gated_instructions
cfg = configuration()
ck_root = checkpoint_root(ckpt_root=cfg.get('ckpt_root'))
ck = ready_checkpoints(ck_root, include_occlusion=False)
if not ck['core_ready']:
    if ck['gated_missing']:
        print(format_missing_gated_instructions(ck_root, ck['gated_missing']), file=sys.stderr)
    else:
        print('Missing public checkpoints:', ', '.join(ck['public_missing']), file=sys.stderr)
    sys.exit(2)
"

export GRADIO_SERVER_NAME="$HOST"
export GRADIO_SERVER_PORT="$PORT"
export PYOPENGL_PLATFORM="${PYOPENGL_PLATFORM:-egl}"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$ENG:$ENG/models/sam_3d_body:$ENG/models/diffusion_vas${PYTHONPATH:+:$PYTHONPATH}"

echo "Launching SAM-Body4D Gradio Web UI on http://${HOST}:${PORT} ..."
cd "$ENG"
exec "$PY" -X utf8 -B "$ENG/app.py"
