#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
ROOT="$(cd "$(dirname "$SCRIPT_PATH")/../.." && pwd)"

PYTHON_BIN="$ROOT/runtime/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    echo "[rgbmocap-cli] Error: Managed Linux runtime not found at $PYTHON_BIN" >&2
    echo "Please run './scripts/setup/install_linux.sh' first to provision the RGB MoCap environments." >&2
    exit 1
fi

export RGB_MOCAP_MANAGED=1

# WSL2 GPU paravirtualization exposes libcuda.so.1 and libnvidia-ml.so.1 in /usr/lib/wsl/lib,
# which may be absent from LD_LIBRARY_PATH in non-login shells.
if [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
    case ":${LD_LIBRARY_PATH:-}:" in
        *":/usr/lib/wsl/lib:"*) ;;
        *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
    esac
fi

case "${1:-}" in
    upstream)
        shift
        exec "$PYTHON_BIN" -I -X utf8 "$ROOT/cli_boot.py" "$@"
        ;;
    check|reconstruct|correct|contacts|face|character|export|project|prepare-preview|preview|reference-fbx|stream|batch|open)
        exec "$PYTHON_BIN" -I -X utf8 "$ROOT/cli_boot.py" "$@"
        ;;
esac

exec "$PYTHON_BIN" -I -X utf8 "$ROOT/tools/linux_cli.py" "$@"
