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

exec python3 -X utf8 -B "$ROOT/tools/setup_sambody4d.py" "$@"
