#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
ROOT="$(cd "$(dirname "$SCRIPT_PATH")/../.." && pwd)"

PYTHON_BIN="$ROOT/runtime/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    echo "[rgbmocap] Error: Managed Linux runtime not found at $PYTHON_BIN" >&2
    echo "Please run './scripts/setup/install_linux.sh' first to provision the RGB MoCap environments." >&2
    exit 1
fi

export RGB_MOCAP_MANAGED=1
export PYTHONUTF8=1

# WSL2 GPU paravirtualization exposes libcuda.so.1 and libnvidia-ml.so.1 in /usr/lib/wsl/lib,
# which may be absent from LD_LIBRARY_PATH in non-login shells.
if [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
    case ":${LD_LIBRARY_PATH:-}:" in
        *":/usr/lib/wsl/lib:"*) ;;
        *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
    esac
fi

# Configure Qt platform plugin cleanly for X11, Wayland, or headless environments.
if [ -n "${QT_QPA_PLATFORM:-}" ]; then
    export QT_QPA_PLATFORM
elif [ -n "${DISPLAY:-}" ]; then
    export QT_QPA_PLATFORM=xcb
elif [ -n "${WAYLAND_DISPLAY:-}" ]; then
    export QT_QPA_PLATFORM=wayland
else
    WANT_HELP=0
    for arg in "$@"; do
        case "$arg" in
            -h|--help) WANT_HELP=1 ;;
        esac
    done
    if [ "$WANT_HELP" -eq 0 ]; then
        echo "[rgbmocap] No active X11 (DISPLAY) or Wayland (WAYLAND_DISPLAY) display server detected." >&2
        echo "  - Headless virtual X11 (with Mesa GL): xvfb-run -a ./scripts/run/rgbmocap.sh $*" >&2
        echo "  - Offscreen Qt check (no 3D GL view):  QT_QPA_PLATFORM=offscreen ./scripts/run/rgbmocap.sh $*" >&2
        if [ -d /mnt/wslg ] || [ -S /tmp/.X11-unix/X0 ]; then
            echo "  - WSLg desktop (if DISPLAY unset):     DISPLAY=:0 ./scripts/run/rgbmocap.sh $*" >&2
        fi
        echo "  - Headless server CLI (no GUI needed): ./scripts/run/rgbmocap-cli.sh --help" >&2
        exit 1
    fi
fi

# Mirror launch_source.py validation & GUI activation while honoring caller RGB_MOCAP_DATA
# and pointing repair instructions to ./scripts/setup/install_linux.sh (leaving launch_source.py untouched for Windows).
LAUNCH_CODE='
import hashlib, json, os, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
sys.argv = [str(root / "app.py"), *sys.argv[2:]]
sys.path.insert(0, str(root))
os.environ.pop("PYTHONHOME", None)
os.environ.pop("PYTHONPATH", None)
os.environ["RGB_MOCAP_MANAGED"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
data_root = Path(os.environ.setdefault("RGB_MOCAP_DATA", str(root))).expanduser().resolve()
os.environ["RGB_MOCAP_DATA"] = str(data_root)
os.environ.setdefault("HF_HOME", str(data_root / "cache/huggingface"))
os.environ.setdefault("TORCH_HOME", str(data_root / "cache/torch"))
os.environ.setdefault("XDG_CACHE_HOME", str(data_root / "cache"))
sys.dont_write_bytecode = True

from tools.session_lock import app_lock
with app_lock(root):
    if (root / ".setup/git-sync.pending").exists():
        raise SystemExit("Update was not completed. Run ./scripts/setup/install_linux.sh to repair before launching.")
    try:
        state = json.loads((root / ".setup/git-runtime-state.json").read_text(encoding="utf-8"))
        for key, rel in [
            ("lock_sha256", "installer/runtime-lock.json"),
            ("registry_sha256", "mocap/runtime_registry.py"),
            ("support_sha256", "installer/git-support-lock.json"),
            ("assets_sha256", "installer/external-assets.json"),
        ]:
            if state[key] != hashlib.sha256((root / rel).read_bytes()).hexdigest():
                raise ValueError("Installed dependencies do not match this source version.")
    except (OSError, KeyError, ValueError) as exc:
        raise SystemExit("Run ./scripts/setup/install_linux.sh before launching: " + str(exc)) from None
    from mocap.runtime_registry import activate
    activate(root, "gui")
    from app import main
    raise SystemExit(main())
'

exec "$ROOT/runtime/bin/python" -I -X utf8 -B -c "$LAUNCH_CODE" "$ROOT" "$@"
