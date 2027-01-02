#!/usr/bin/env bash
set -euo pipefail

# One-command Colab / headless Linux deployment for RGB MoCap.
# Features:
#   - Pulls/updates GitHub source repo
#   - Restores single-file cached runtimes from Google Drive (zero small files, no recompiling)
#   - Installs ONLY the requested algorithm(s) on cache miss and writes cache back to Drive
#   - Syncs ONLY the requested algorithm weights from Drive PAX .tar to fast local SSD

REPO_URL=""
BRANCH="linux-port"
WORK_DIR=""
DRIVE_ROOT="/content/drive/MyDrive/RGBMocap"
DATA_ROOT="/content/mocap_data"
ALGOS=()
WITH_BLENDER=0
WITH_HAMER=0
WITH_VGGT_COMMERCIAL=0
NO_SAVE_CACHE=0
SKIP_WEIGHTS=0
SKIP_APT=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: bash scripts/cloud/colab_deploy.sh [OPTIONS]

Options:
  --algo ALGO            Algorithm(s) to deploy: flow, flow_soma (soma_x), exmr, gvhmr,
                         gvhmr-core, sam31, mose3, gemx, prompthmr (phmr), mamma,
                         vidihand2, sambody4d, gnm (gnm_head), all (repeatable or
                         comma-separated; default: flow)
  --repo URL             GitHub repository URL to clone/update (optional if already inside repo)
  --branch NAME          Git branch to checkout/pull (default: linux-port)
  --work-dir PATH        Local SSD repo checkout path (default: current repo or /content/RGBMocap4linux)
  --drive-root PATH      Google Drive persistence folder (default: /content/drive/MyDrive/RGBMocap)
  --data-root PATH       Local SSD RGB_MOCAP_DATA path (default: /content/mocap_data)
  --with-blender         Include Blender 4.5 runtime (needed for .blend export / retarget)
  --with-hamer           Also sync optional HaMeR weights (e.g. FlowHMR finger refinement)
  --with-vggt-commercial Also sync optional FlowHMR VGGT-Commercial weights
  --no-save-cache        Do not write newly built runtime cache back to Drive
  --skip-weights         Skip syncing model weights from Drive
  --skip-apt             Skip apt-get install of system packages (zstd, cmake, ffmpeg, etc.)
  --dry-run              Print sync plan and exit without installing, unpacking, or creating dirs
  -h, --help             Show this help message

Examples:
  # Deploy only FlowHMR on Colab (fast, skips ExMR/GVHMR/GUI/Blender):
  bash scripts/cloud/colab_deploy.sh --algo flow --drive-root /content/drive/MyDrive/RGBMocap

  # Deploy FlowHMR SOMA-X with VGGT-Commercial weights:
  bash scripts/cloud/colab_deploy.sh --algo flow_soma --with-vggt-commercial \
    --drive-root /content/drive/MyDrive/RGBMocap

  # Deploy ExMR + SAM 3.1 + MoSE3 from GitHub on a fresh Colab L4/A100 VM:
  bash scripts/cloud/colab_deploy.sh --repo https://github.com/<you>/RGBMocap4linux.git \
    --algo exmr,sam31,mose3 --drive-root /content/drive/MyDrive/RGBMocap

  # Deploy GEM-X, PromptHMR, MAMMA, or ViDiHand2:
  bash scripts/cloud/colab_deploy.sh --algo gemx --drive-root /content/drive/MyDrive/RGBMocap
  bash scripts/cloud/colab_deploy.sh --algo prompthmr --drive-root /content/drive/MyDrive/RGBMocap
  bash scripts/cloud/colab_deploy.sh --algo mamma --drive-root /content/drive/MyDrive/RGBMocap
  bash scripts/cloud/colab_deploy.sh --algo vidihand2 --drive-root /content/drive/MyDrive/RGBMocap

  # Deploy only SAM-Body4D or GNM Head (fully isolated, skips all 6 core runtimes):
  bash scripts/cloud/colab_deploy.sh --algo sambody4d --drive-root /content/drive/MyDrive/RGBMocap
  bash scripts/cloud/colab_deploy.sh --algo gnm --drive-root /content/drive/MyDrive/RGBMocap
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --algo) ALGOS+=("$2"); shift 2 ;;
    --repo) REPO_URL="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --work-dir) WORK_DIR="$2"; shift 2 ;;
    --drive-root) DRIVE_ROOT="$2"; shift 2 ;;
    --data-root) DATA_ROOT="$2"; shift 2 ;;
    --with-blender) WITH_BLENDER=1; shift ;;
    --with-hamer) WITH_HAMER=1; shift ;;
    --with-vggt-commercial) WITH_VGGT_COMMERCIAL=1; shift ;;
    --no-save-cache) NO_SAVE_CACHE=1; shift ;;
    --skip-weights) SKIP_WEIGHTS=1; shift ;;
    --skip-apt) SKIP_APT=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if (( ${#ALGOS[@]} == 0 )); then
  ALGOS=("flow")
fi

# Resolve repo directory
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
if [[ -z "$WORK_DIR" ]]; then
  if [[ -f "$REPO_ROOT/tools/colab_sync.py" ]]; then
    WORK_DIR="$REPO_ROOT"
  else
    WORK_DIR="/content/RGBMocap4linux"
  fi
fi

# 1. Clone or update GitHub repo if --repo is given
if [[ -n "$REPO_URL" ]]; then
  if [[ -d "$WORK_DIR/.git" ]]; then
    echo "[colab_deploy] Updating existing repo at $WORK_DIR ($BRANCH)..."
    git -C "$WORK_DIR" fetch origin "$BRANCH" --depth 1
    git -C "$WORK_DIR" checkout "$BRANCH"
    git -C "$WORK_DIR" pull --ff-only origin "$BRANCH"
  else
    echo "[colab_deploy] Cloning $REPO_URL ($BRANCH) -> $WORK_DIR ..."
    git clone --depth 1 -b "$BRANCH" "$REPO_URL" "$WORK_DIR"
  fi
fi

cd "$WORK_DIR"
export PATH="$HOME/.local/bin:/root/.local/bin:/usr/local/cuda/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"
export RGB_MOCAP_DATA="$DATA_ROOT"

# Build common args for colab_sync.py
SYNC_ARGS=(--drive-root "$DRIVE_ROOT")
for a in "${ALGOS[@]}"; do
  SYNC_ARGS+=(--algo "$a")
done
if (( WITH_BLENDER == 1 )); then
  SYNC_ARGS+=(--with-blender)
fi
if (( WITH_HAMER == 1 )); then
  SYNC_ARGS+=(--with-hamer)
fi
if (( WITH_VGGT_COMMERCIAL == 1 )); then
  SYNC_ARGS+=(--with-vggt-commercial)
fi

if (( DRY_RUN == 1 )); then
  exec python3 -B "$WORK_DIR/tools/colab_sync.py" plan "${SYNC_ARGS[@]}"
fi

mkdir -p "$DATA_ROOT/models" "$DATA_ROOT/projects" "$DATA_ROOT/cache"

# 2. Ensure minimal system tools (zstd for fast single-file archive cache, build tools for cache miss)
if (( SKIP_APT == 0 )) && command -v apt-get >/dev/null 2>&1; then
  missing_pkgs=()
  command -v zstd >/dev/null 2>&1 || missing_pkgs+=(zstd)
  command -v ffmpeg >/dev/null 2>&1 || missing_pkgs+=(ffmpeg)
  command -v cmake >/dev/null 2>&1 || missing_pkgs+=(cmake)
  command -v g++ >/dev/null 2>&1 || missing_pkgs+=(build-essential)
  if (( ${#missing_pkgs[@]} > 0 )); then
    echo "[colab_deploy] Installing missing system tools: ${missing_pkgs[*]}"
    apt-get update -qq && apt-get install -y -qq "${missing_pkgs[@]}"
  fi
fi

# Ensure uv is available for fast Python provisioning / symlink repair
if ! command -v uv >/dev/null 2>&1; then
  echo "[colab_deploy] Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:/root/.local/bin:$PATH"
fi

# 3. Restore cached single-file runtimes from Google Drive (zero small files)
echo "[colab_deploy] Checking Drive runtime cache at $DRIVE_ROOT/cache ..."
set +e
python3 -B "$WORK_DIR/tools/colab_sync.py" restore-runtime "${SYNC_ARGS[@]}" --strict
RESTORE_RC=$?
set -e

# Parse algo flags to see what needs installing on cache miss
NEED_CORE_INSTALL=0
CORE_ALGOS=()
NEED_SAM31=0
NEED_MOSE3=0
NEED_GEMX=0
NEED_PROMPTHMR=0
NEED_MAMMA=0
NEED_VIDIHAND2=0
NEED_SAMBODY4D=0
NEED_GNM=0

add_core_algo() {
  local name="$1"
  local existing
  NEED_CORE_INSTALL=1
  for existing in "${CORE_ALGOS[@]+"${CORE_ALGOS[@]}"}"; do
    if [[ "$existing" == "$name" ]]; then
      return 0
    fi
  done
  CORE_ALGOS+=("$name")
}

IFS=',' read -ra TOKENS <<< "$(IFS=,; echo "${ALGOS[*]}")"
for tok in "${TOKENS[@]}"; do
  tok="$(echo "$tok" | tr '[:upper:]' '[:lower:]' | xargs)"
  case "$tok" in
    sambody4d) NEED_SAMBODY4D=1 ;;
    gnm|gnm_head) NEED_GNM=1 ;;
    sam31) NEED_SAM31=1; add_core_algo "sam31" ;;
    flow_soma|soma_x) add_core_algo "flow" ;;
    mose3) NEED_MOSE3=1; add_core_algo "exmr" ;;
    gemx) NEED_GEMX=1; add_core_algo "exmr" ;;
    prompthmr|phmr) NEED_PROMPTHMR=1; add_core_algo "shared" ;;
    mamma) NEED_MAMMA=1; add_core_algo "shared" ;;
    vidihand2) NEED_VIDIHAND2=1; add_core_algo "flow" ;;
    "") ;;
    *) add_core_algo "$tok" ;;
  esac
done

# 4. Build only missing runtime(s) on cache miss, then finalize receipts
if (( NEED_CORE_INSTALL == 1 )); then
  INSTALL_ARGS=()
  for ca in "${CORE_ALGOS[@]}"; do
    INSTALL_ARGS+=(--algo "$ca")
  done
  if (( WITH_BLENDER == 0 )); then
    INSTALL_ARGS+=(--skip-blender)
  fi
  if (( RESTORE_RC == 0 )); then
    echo "[colab_deploy] All core runtimes restored from cache; refreshing receipts (--verify-only)..."
    ./scripts/setup/install_linux.sh "${INSTALL_ARGS[@]}" --verify-only
  else
    echo "[colab_deploy] Cache miss detected; installing selected core runtime(s): ${CORE_ALGOS[*]} ..."
    ./scripts/setup/install_linux.sh "${INSTALL_ARGS[@]}"
  fi
fi

if (( NEED_SAM31 == 1 )); then
  if [[ ! -d "$WORK_DIR/runtime_sam31" ]]; then
    echo "[colab_deploy] Setting up optional SAM 3.1 overlay..."
    ./scripts/setup/setup_sam31.sh --yes
  fi
fi

if (( NEED_MOSE3 == 1 )); then
  if [[ ! -f "$WORK_DIR/third_party/MoSE3/mose3/models/mose3.py" ]]; then
    echo "[colab_deploy] Setting up optional MoSE3 source..."
    ./scripts/setup/setup_mose3.sh --yes
  fi
fi

if (( NEED_GEMX == 1 )); then
  if [[ ! -d "$WORK_DIR/runtime_gemx" || ! -f "$WORK_DIR/.setup/gemx-runtime.json" ]]; then
    echo "[colab_deploy] Setting up optional GEM-X runtime..."
    ./scripts/setup/setup_gemx.sh --yes
  fi
fi

if (( NEED_PROMPTHMR == 1 )); then
  if [[ ! -d "$WORK_DIR/runtime_prompthmr" || ! -f "$WORK_DIR/.setup/prompthmr-runtime.json" ]]; then
    echo "[colab_deploy] Setting up optional PromptHMR runtime..."
    ./scripts/setup/setup_prompthmr.sh --yes
  fi
fi

if (( NEED_MAMMA == 1 )); then
  if [[ ! -d "$WORK_DIR/runtime_mamma" || ! -f "$WORK_DIR/.setup/mamma-runtime.json" ]]; then
    echo "[colab_deploy] Setting up optional MAMMA runtime..."
    ./scripts/setup/setup_mamma.sh --yes
  fi
fi

if (( NEED_VIDIHAND2 == 1 )); then
  has_vidihand2_rev=0
  if [[ -d "$WORK_DIR/.setup/vidihand2-source" ]]; then
    for rev_dir in "$WORK_DIR/.setup/vidihand2-source"/*; do
      if [[ -d "$rev_dir" ]]; then
        has_vidihand2_rev=1
        break
      fi
    done
  fi
  if (( has_vidihand2_rev == 0 )); then
    echo "[colab_deploy] Setting up optional ViDiHand2 source..."
    ./scripts/setup/setup_vidihand2.sh --yes
  fi
fi

if (( NEED_SAMBODY4D == 1 )); then
  if [[ ! -x "$WORK_DIR/runtime_sambody4d/bin/python" ]]; then
    echo "[colab_deploy] Setting up isolated SAM-Body4D runtime (--skip-checkpoints; weights synced separately)..."
    ./scripts/setup/setup_sambody4d.sh --skip-checkpoints
  fi
fi

if (( NEED_GNM == 1 )); then
  if [[ ! -x "$WORK_DIR/runtime_gnm/bin/python" ]]; then
    echo "[colab_deploy] Setting up isolated GNM Head runtime (--skip-checkpoints; weights synced separately)..."
    ./scripts/setup/setup_gnm.sh --skip-checkpoints --yes
  fi
fi

# Write newly built single-file runtime cache back to Drive if there was a miss
if (( RESTORE_RC != 0 && NO_SAVE_CACHE == 0 )); then
  echo "[colab_deploy] Saving built runtime cache back to Drive (single file per module)..."
  python3 -B "$WORK_DIR/tools/colab_sync.py" pack-runtime "${SYNC_ARGS[@]}" --prune-old
fi

# 5. Sync selected algorithm weights from Drive PAX .tar to local SSD
if (( SKIP_WEIGHTS == 0 )); then
  echo "[colab_deploy] Syncing selected weights to local SSD ($DATA_ROOT/models)..."
  python3 -B "$WORK_DIR/tools/colab_sync.py" sync-weights "${SYNC_ARGS[@]}" --data-root "$DATA_ROOT"
fi

echo ""
echo "=== RGB MoCap Colab Deploy Ready ==="
echo "  Repo     : $WORK_DIR"
echo "  Data/SSD : export RGB_MOCAP_DATA=\"$DATA_ROOT\""
echo "  Drive    : $DRIVE_ROOT"
echo "  Algos    : ${ALGOS[*]}"
echo "Next:"
echo "  export RGB_MOCAP_DATA=\"$DATA_ROOT\""
echo "  ./scripts/run/rgbmocap-cli.sh doctor"
