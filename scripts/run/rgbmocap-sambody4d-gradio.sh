#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PATH="$HOME/.local/bin:/usr/local/cuda/bin:/usr/lib/wsl/lib:${PATH:-/usr/local/bin:/usr/bin:/bin}"
if [[ -e "/dev/dxg" && -d "/usr/lib/wsl/lib" ]]; then
  case ":${LD_LIBRARY_PATH:-}:" in
    *":/usr/lib/wsl/lib:"*) ;;
    *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
  esac
fi

if [[ -z "${RGB_MOCAP_DATA:-}" ]]; then
  COMMON="$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
  MAIN="${COMMON:+$(dirname "$COMMON")}"
  if [[ -n "$MAIN" && "$MAIN" != "$ROOT" && -d "$MAIN/models" ]]; then
    export RGB_MOCAP_DATA="$MAIN"
  fi
fi

PORT="${PORT:-7860}"
HOST="${HOST:-127.0.0.1}"

for arg in "$@"; do
  case "$arg" in
    --port=*) PORT="${arg#--port=}" ;;
    --host=*) HOST="${arg#--host=}" ;;
    -h|--help)
      echo "Usage: ./scripts/run/rgbmocap-sambody4d-gradio.sh [--host=127.0.0.1] [--port=7860]"
      exit 0
      ;;
  esac
done

if [[ "$HOST" == "0.0.0.0" || "$HOST" == "::" ]]; then
  echo "WARNING: Binding Gradio to ${HOST} without authentication; prefer SSH port forwarding with default 127.0.0.1." >&2
fi

PY="$ROOT/runtime_sambody4d/bin/python"
ENG="$ROOT/third_party/sam-body4d"
if [[ ! -x "$PY" || ! -f "$ENG/app.py" ]]; then
  echo "ERROR: SAM-Body4D runtime is not installed. Run ./scripts/setup/setup_sambody4d.sh first." >&2
  exit 1
fi

# Preflight checkpoint check & external Gradio config generation
GRADIO_CFG="$(python3 -X utf8 -B -c "
import sys
from pathlib import Path
sys.path.insert(0, '$ROOT')
from mocap.sambody4d_runtime import (
    DEFAULT_BATCH_SIZE,
    checkpoint_root,
    configuration,
    data_root,
    format_missing_gated_instructions,
    gradio_config_path,
    ready_checkpoints,
    write_body4d_config,
)
cfg = configuration(Path('$ROOT'))
ck_root = checkpoint_root(root=Path('$ROOT'), ckpt_root=cfg.get('ckpt_root'))
ck = ready_checkpoints(ck_root, root=Path('$ROOT'), include_occlusion=False)
if not ck['core_ready']:
    if ck['gated_missing']:
        print(format_missing_gated_instructions(ck_root, ck['gated_missing']), file=sys.stderr)
    else:
        print('Missing public checkpoints:', ', '.join(ck['public_missing']), file=sys.stderr)
    sys.exit(2)
out_cfg = write_body4d_config(
    gradio_config_path(Path('$ROOT')),
    ck_root,
    data_root(Path('$ROOT')) / 'projects' / 'sambody4d_gradio',
    batch_size=DEFAULT_BATCH_SIZE,
    occlusion_recovery=False,
)
print(out_cfg)
")"

export PYOPENGL_PLATFORM="${PYOPENGL_PLATFORM:-egl}"
export PYTHONDONTWRITEBYTECODE=1

echo "Launching SAM-Body4D Gradio Web UI on http://${HOST}:${PORT} ..."
exec "$PY" -X utf8 -B -u "$ROOT/mocap/sambody4d_gradio.py" \
  --engine "$ENG" \
  --config "$GRADIO_CFG" \
  --host "$HOST" \
  --port "$PORT"
