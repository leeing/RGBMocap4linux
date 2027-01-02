---
name: rgbmocap-ops
description: >-
  Web-first operations for RGB MoCap (Linux / Cloud GPU / Colab): default
  single-port Web Studio (scripts/web/rgbmocap-web.sh --single-port with KasmVNC/Selkies,
  Cookie SSO, collapsible File Bridge drawer with zip/tar & rclone/Drive sync,
  install-deps, doctor GPU diagnostics, Docker/compose), selective per-algorithm
  deployment (flow, flow_soma/soma_x, exmr, gvhmr, sam31, mose3, gemx,
  prompthmr/phmr, mamma, vidihand2, sambody4d, gnm/gnm_head, plus
  --with-vggt-commercial), watch-folder batch queue (scripts/run/rgbmocap-watch.sh
  with OOM low_vram fallback & webhooks), unified headless CLI
  (scripts/run/rgbmocap-cli.sh direct upstream passthrough), GNM Head facial
  tracking (gnm-head CLI & Main GUI Track Face > Face Engine), contact
  correction & frame-range tracks, SAM-Body4D Main GUI & project bridge
  (--to-project), character retargeting, FBX/BVH/Blend/SMPL/LiveLink/VMD export,
  zero-small-files Google Drive runtime cache & PAX-tar weight sync, and legacy
  classic VNC/noVNC fallback (scripts/web/rgbmocap-vnc.sh). Triggers: 打开界面, 启动界面,
  启动RGB MoCap, Web Studio, 浏览器访问, 上传视频, 下载导出, Web Kiosk, KasmVNC,
  Selkies, Web界面, 浏览器界面, 远程桌面, 单端口, Docker, 容器部署, 文件收发桥,
  zip打包, rclone, 部署, Colab部署, 按算法安装, 同步权重, 打包缓存, 同步到Drive,
  批量队列, 监视目录, watch, Webhook, 动作捕捉, 命令行转换, 导出FBX, 导出BVH,
  导出Blend, FlowHMR, ExMR, GVHMR, SAM 3.1, SAM-Body4D, SAM-Body4D转工程,
  GNM Head, 面部追踪, LiveLink, MoSE3, 物体追踪, SOMA-X, GEM-X, ViDiHand2, VNC.
---

# RGB MoCap Operations Skill (Web-First | Linux / Cloud GPU / Colab)

Use this skill whenever the user asks in natural language to **open/start RGB MoCap**, **launch or manage the Web Studio / single-port portal**, **upload videos or download exports via the File Bridge**, **deploy/containerize**, **install models or extensions**, **run watch-folder batch queues**, **sync caches/weights to Google Drive**, **reconstruct 3D motion**, **track faces (MediaPipe / GNM Head)**, **correct contacts**, **bridge SAM-Body4D into a project**, **retarget**, or **export** inside this repository.

> **Operating & Safety Rules (Always Follow)**
> - **Web-First Default**: This project is primarily operated via **Single-Port Web Studio** (`./scripts/web/rgbmocap-web.sh start --single-port`, default `https://127.0.0.1:6900/_portal/`, or `docker compose up -d`). Whenever the user asks to "start RGB MoCap", "open the GUI", "use remotely", or deploy on a cloud GPU server (Seele/AutoDL/RunPod), **default to `./scripts/web/rgbmocap-web.sh start --single-port`** (KasmVNC default; `--backend selkies` when requested). Use `./scripts/web/rgbmocap-vnc.sh` ONLY as a legacy fallback when the user explicitly requests classic VNC / macOS Screen Sharing (`⌘ + K`). Use headless CLI (`scripts/run/rgbmocap-cli.sh`) or Watch-Folder (`scripts/run/rgbmocap-watch.sh`) when the user specifically requests non-interactive automation, batch runs, or Colab headless workflows.
> - **Remote GUI security defaults**: Keep `./scripts/web/rgbmocap-web.sh` and `./scripts/web/rgbmocap-vnc.sh` on default `--localhost` (`127.0.0.1`) + HTTPS/auth unless the user explicitly requests `--listen-all` or `--http`; never expose saved passwords from `~/.rgbmocap-web/` or `~/.vnc/` unless the user asks for login credentials. Remember `projects/` is strictly read-only in the File Bridge (`403` on upload/delete, while directory `.zip`/`.tar` download and optional archive sync are allowed).
> - **KasmVNC `--hw3d` opt-in**: Keep `--hw3d` off by default (avoids NVIDIA/WSL2 DRI3 issues); enable only when AMD/Intel DRI3 `/dev/dri/renderD*` is confirmed via `doctor` (`amd_intel_dri3`) and requested by the user.
> - **User-owned data**: Treat `models/`, `projects/`, `cache/`, `character_scenes/`, and `runtime*/` as **user-owned**. Never delete or overwrite them without explicit user approval.
> - **Zero small files on Drive**: **Never** store unpacked `runtime*/` or loose small files on Google Drive; always use single-file `.tar.zst` / PAX `.tar` archives via `tools/colab_sync.py`.
> - **No fabricated claims**: **Never** claim a GPU, inference, export, or install check passed unless you actually ran it.
> - **GPU BF16 check**: SAM 3.1 (`scripts/setup/setup_sam31.sh`) requires native CUDA `bfloat16` (works on L4 / A100 / RTX 30/40/50; **fails on Colab T4**). Warn the user early if `nvidia-smi` shows T4.

---

## 1. Intent Router (Natural Language -> Command)

| User Intent | Primary Entry Point |
| --- | --- |
| 启动 / 打开 RGB MoCap（默认首选：单端口 Web Studio + 文件桥抽屉） | `./scripts/web/rgbmocap-web.sh start --single-port [--portal-port 6900]` |
| 安装 Web 系统依赖（KasmVNC / Selkies / both） | `./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc\|selkies\|both [--dry-run] [--yes]` |
| Web 环境与 GPU 渲染 / 磁盘体检 | `./scripts/web/rgbmocap-web.sh doctor` |
| 切换 Selkies 流式 Web 后端（WebSockets / WebRTC） | `./scripts/web/rgbmocap-web.sh start --backend selkies --single-port [--webrtc]` |
| Docker / 云端 GPU 容器启动单端口 Web Studio | `docker compose up -d`（基于 `Dockerfile`，端口 `6900`，`shm_size: 8gb`） |
| 管理 Web 会话（状态 / 重启 / 停止 / 改密） | `./scripts/web/rgbmocap-web.sh status\|restart\|stop\|passwd` |
| 本地/服务器按算法精简安装运行时（不装不需要的环境） | `./scripts/setup/install_linux.sh --algo <algo> [--skip-blender]` |
| 安装可选扩展（MoSE3 / ViDiHand2 / GEM-X / PromptHMR / MAMMA） | `./scripts/setup/setup_{mose3,vidihand2,gemx,prompthmr,mamma}.sh --yes` |
| 在 Colab 上一键按算法部署（拉代码 + 恢复缓存 + 同步权重） | `bash scripts/cloud/colab_deploy.sh --algo <algo> [--with-vggt-commercial] --drive-root <drive>` |
| 监视目录无人值守批量队列（OOM 自动降级 `low_vram` + Webhook） | `./scripts/run/rgbmocap-watch.sh start\|once\|status\|logs\|stop [watch_queue.py flags...]` |
| 环境体检（含 GPU 渲染与磁盘余量诊断）/ 模型状态 | `./scripts/run/rgbmocap-cli.sh doctor` / `./scripts/run/rgbmocap-cli.sh models list --group <algo>` |
| 端到端视频动作捕捉 + 接触修正 + 导出 FBX / BVH / Blend | `./scripts/run/rgbmocap-cli.sh run --video <mp4> --model <model> ...` |
| SAM-Body4D 4D 重建 / 导出 SMPL22 / 桥接为主工程 | `./scripts/run/rgbmocap-cli.sh sambody4d --from-dir <dir> --to-project <proj>` |
| 上游高级 CLI 子命令（`scripts/run/rgbmocap-cli.sh` 自动直通 `cli_boot.py`） | `./scripts/run/rgbmocap-cli.sh check\|reconstruct\|correct\|contacts\|face\|character\|export\|batch ...` |
| 查看缓存与权重同步计划（干跑） | `python3 tools/colab_sync.py plan --algo <algo> [--with-vggt-commercial] --drive-root <drive>` |
| 把本地运行时 / 权重打包为单文件存到 Drive（零小文件） | `python3 tools/colab_sync.py pack-runtime / pack-weights ...` |
| 从 Drive 单包同步权重到本机 SSD 并校验/修复 `.receipt.json` | `python3 tools/colab_sync.py sync-weights --algo <algo> --drive-root <drive> --data-root <ssd>` |
| 将导出的产物或项目目录回写到 Drive（目录自动打包成单 `.tar`） | `python3 tools/colab_sync.py sync-output <local_path> --drive-root <drive>` |
| Google GNM Head 面部追踪 / 导出 Live Link CSV / `.blend` | `./scripts/run/rgbmocap-cli.sh gnm-head --video <mp4> --mode fast\|fit [--export-livelink-csv out.csv]`（或主界面 `Track Face > Face Engine`） |
| 经典远程桌面（仅兼容备选：macOS 屏幕共享 `⌘ + K` / noVNC） | `./scripts/web/rgbmocap-vnc.sh start` / `status` / `stop` |

---

## 2. Primary Workflow: Single-Port Web Studio & Docker

All remote GUI modes run the unmodified upstream Qt UI over zero-collision displays/ports:

| Entry Point | Role | Display | Main Port | Companion Port | Client Notes |
| --- | --- | --- | --- | --- | --- |
| `./scripts/web/rgbmocap-web.sh start --single-port` | **Recommended Primary** | `:2` | Portal `https://127.0.0.1:6900/_portal/` | File Bridge drawer `/_files/` | Cookie login solves Safari KasmVNC Basic Auth |
| `./scripts/web/rgbmocap-web.sh start --backend selkies --single-port` | **Primary (Streaming)** | `:3` | Portal `https://127.0.0.1:8079/_portal/` | File Bridge drawer `/_files/` | Selkies WebSockets / `--webrtc` |
| `./scripts/web/rgbmocap-web.sh` (`kasmvnc` / `selkies` dual-port) | Legacy | `:2` / `:3` | `6901` / `8080` | File Bridge `6902` / `8081` | Separate stream & file bridge ports |
| `./scripts/web/rgbmocap-vnc.sh` | **Legacy Fallback** | `:1` | RFB `127.0.0.1:5901` | noVNC `http://127.0.0.1:6080` | macOS Screen Sharing (`⌘ + K`) only |

```bash
# 1. Install Web Studio dependencies (preview with --dry-run)
./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc --kasmvnc-version 1.5.2 --dry-run
./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc --yes   # or --backend selkies|both

# 2. Inspect tools, backends, GPU render profile (diagnose-gpu), disk headroom & planned commands
./scripts/web/rgbmocap-web.sh doctor
./scripts/web/rgbmocap-web.sh start --single-port --dry-run

# 3. Start single-port Web Studio (optional: --portal-port, --listen-all, --http, --foreground, --hw3d, --no-files, --no-audio)
./scripts/web/rgbmocap-web.sh start --single-port
# Switch to Selkies streaming backend (WebSockets default, or add --webrtc):
./scripts/web/rgbmocap-web.sh start --backend selkies --single-port
# Optional cloud sync hooks for File Bridge: --sync-drive-root <PATH> --rclone-remote <REMOTE>

# 4. Docker / cloud GPU container (CUDA 12.8, shm_size: 8gb, port 6900, RGB_MOCAP_DATA=/data)
WEB_PASSWORD='your-strong-password' docker compose up -d --build

# 5. Manage session and password (0600 credentials under $WEB_DIR, default ~/.rgbmocap-web, user rgbmocap)
./scripts/web/rgbmocap-web.sh status / restart / stop / passwd

# 6. Single SSH tunnel for --single-port when bound to 127.0.0.1
ssh -L 6900:127.0.0.1:6900 user@<server-ip>
```

> **WSL2 / Container Selkies Note**: When `/tmp/.X11-unix` is mounted read-only (e.g. WSLg), `scripts/web/rgbmocap-web.sh` automatically re-enters a private mount namespace (`unshare -m` when running as root) for Selkies' X11 Unix socket (`b0fbccf`).

**Web File Bridge Drawer (`/_files/`, `tools/web_file_bridge.py`)**: roots at `RGB_MOCAP_DATA` (default repo root). Typical Web-first loop: upload video to `uploads/` -> click **Copy Path** (`abs_path` from `GET /api/list`) -> paste into the Qt **Open Video** dialog -> process & export inside Web Studio -> download single files or whole directory bundles as streaming `.zip`/`.tar` via `GET /api/archive?scope=<scope>&path=<rel>&format=zip|tar` (works on `exports/` and read-only `projects/`).
- `uploads/` supports upload/list/download/delete; `exports/` supports list/download/delete; `projects/` is strictly **read-only** for upload/delete (`403`).
- Optional cloud sync hook (`--sync-drive-root` / `--rclone-remote`): `POST /api/archive-sync` (`{"scope":"exports"|"projects","path":"...","target":"drive"|"rclone"}`) -> `202` (`501` if unconfigured), status at `GET /api/jobs`.
- Read-only watch queue status panel via `GET /api/queue` (`--queue-state-file`, default `<data-root>/cache/watch_queue_state.json`).
- Reverse-proxy compatibility via `--base-path` and validated `X-Forwarded-Prefix`.

---

## 3. Selective Deployment & Optional Extensions

Supported `--algo` values in `tools/colab_sync.py` & `scripts/cloud/colab_deploy.sh` (comma-separated or repeatable):
- `flow` (`flowhmr`): `shared` + `flow` + `_motion_correction.so` (skips `exmr`, `gui`, `hand`, `htd`, `blender`).
- `flow_soma` (`soma_x`): `shared` + `flow` + `flow_soma` weight pack (FlowHMR SOMA-X; combine with `--with-vggt-commercial` for commercial moving-camera weights).
- `exmr`: `shared` + `exmr` + `_motion_correction.so`.
- `gvhmr` / `gvhmr-core`: `shared` + optional `gvhmr_addons` (`hand` + `htd`).
- `sam31`: `shared` + `exmr` + optional `runtime_sam31` (needs native BF16 GPU).
- `mose3`: `shared` + `exmr` + `third_party/MoSE3` (`scripts/setup/setup_mose3.sh`, CC BY-NC 4.0).
- `gemx`: `shared` + `exmr` + `runtime_gemx` (`scripts/setup/setup_gemx.sh`, native SOMA).
- `prompthmr` (`phmr`): `shared` + `runtime_prompthmr` (`scripts/setup/setup_prompthmr.sh`).
- `mamma`: `shared` + `runtime_mamma` (`scripts/setup/setup_mamma.sh`).
- `vidihand2`: `shared` + `flow` + `.setup/vidihand2-source` (`scripts/setup/setup_vidihand2.sh`).
- `sambody4d`: fully isolated `runtime_sambody4d` (does **not** require the 6 core runtimes).
- `gnm` (`gnm_head`): fully isolated `runtime_gnm` (slim LiteRT + JAX, Apache 2.0, does **not** require the 6 core runtimes).
- `all` / `gui`: full 6-profile core installation (`gui` adds desktop Qt overlay).

### A. Local / Dedicated Linux Server Selective Install
```bash
# Install only FlowHMR without Blender
./scripts/setup/install_linux.sh --algo flow --skip-blender

# Install ExMR + SAM 3.1 (native BF16 GPU required)
./scripts/setup/install_linux.sh --algo exmr --skip-blender
./scripts/setup/setup_sam31.sh --yes

# Optional upstream extensions (close RGB MoCap first)
./scripts/setup/setup_mose3.sh --yes                           # Track Object MoSE3 (reuses runtime_exmr, CC BY-NC 4.0)
./scripts/setup/setup_vidihand2.sh --yes                       # First-person ViDiHand2 (requires ./scripts/setup/install_linux.sh --algo flow)
./scripts/setup/setup_gemx.sh --yes                            # GEM-X native SOMA (Turing+ & R580+ driver, ~12 GiB temp space)
./scripts/setup/setup_prompthmr.sh --yes [--camera|--no-camera] # PromptHMR
./scripts/setup/setup_mamma.sh --yes                           # Multi-camera MAMMA (g++ & CUDA 12.8 nvcc, ~18 GiB free)

# Install isolated SAM-Body4D or Google GNM Head only
./scripts/setup/setup_sambody4d.sh --skip-occlusion-ckpts
./scripts/setup/setup_gnm.sh [--with-glr-large] [--cpu-only|--cuda-jax]
```

After code updates (`git pull --ff-only`), if dependencies did not change, run `./scripts/setup/install_linux.sh --algo <algo> --verify-only` (or re-run `scripts/cloud/colab_deploy.sh`, which hits the `<hash8>` cache automatically).

### B. Colab / Cloud VM One-Command Deploy
```bash
# Deploy FlowHMR SOMA-X with VGGT-Commercial weights (skips Blender unless --with-blender)
bash scripts/cloud/colab_deploy.sh \
  --repo https://github.com/<owner>/<repo>.git \
  --branch linux-port \
  --algo flow_soma --with-vggt-commercial \
  --drive-root /content/drive/MyDrive/RGBMocap \
  --data-root /content/mocap_data

# Deploy optional extensions as single Drive archives
bash scripts/cloud/colab_deploy.sh --algo exmr,sam31,mose3 --drive-root /content/drive/MyDrive/RGBMocap
bash scripts/cloud/colab_deploy.sh --algo vidihand2 --drive-root /content/drive/MyDrive/RGBMocap

# Dry-run plan first (creates no data directories; inspects cache HIT/MISS)
bash scripts/cloud/colab_deploy.sh --algo flow --drive-root /content/drive/MyDrive/RGBMocap --dry-run
```

Add `--with-blender` only when `.blend` export or Blender character retargeting is needed. Add `--with-hamer` if FlowHMR needs optional HaMeR finger refinement. Add `--with-vggt-commercial` to include the `vggt_commercial` weight pack.

---

## 4. Watch-Folder Batch Queue & Unified Headless CLI

Use these complementary workflows when the user asks for unattended batch jobs, scripted conversion, or headless Colab processing. Always set `export RGB_MOCAP_DATA=/content/mocap_data` when weights/projects live outside the repo root.

### A. Watch-Folder Batch Queue (`./scripts/run/rgbmocap-watch.sh`)
Headless daemon (`tools/watch_queue.py`) watching `<data-root>/uploads/inbox/` for settled video files (`.mp4/.mov/.mkv/.avi/.webm/.m4v`, ignoring dotfiles & `.partial.*`) and writing outputs to `<data-root>/exports/batch/` with atomic state at `<data-root>/cache/watch_queue_state.json` (visible in the Web Studio `/_files/` queue panel).

```bash
# Start daemon in background (PID/logs under ${WATCH_DIR:-$HOME/.rgbmocap-web/watch})
./scripts/run/rgbmocap-watch.sh start --model flowhmr --correct-contacts --export-bvh

# Optional webhook (generic | discord | slack | feishu) & post-batch idle command (no shell=True)
WATCH_WEBHOOK_URL="https://..." WATCH_WEBHOOK_FORMAT=feishu \
./scripts/run/rgbmocap-watch.sh start --model flowhmr --correct-contacts \
  --webhook-format feishu --on-idle-cmd "python3 tools/colab_sync.py sync-output /data/exports/batch --drive-root /content/drive/MyDrive/RGBMocap"

# Run once, inspect status/logs, or stop gracefully
./scripts/run/rgbmocap-watch.sh once --settle-seconds 0 --model gvhmr --dry-run
./scripts/run/rgbmocap-watch.sh status
./scripts/run/rgbmocap-watch.sh logs 100
./scripts/run/rgbmocap-watch.sh stop
```

Key behaviors: fingerprint `(rel_path, size, mtime_ns)` + optional `--hash-dedup` resume across restarts (`--reprocess` to force rerun); automatic single retry with `--resource-mode low_vram` on CUDA OOM errors (`retried_low_vram: true`); `--idle-exit-seconds`, `--job-timeout`, `--moving-camera`, `--correction-preset`, `--export-fbx`/`--no-export-fbx`, `--export-bvh`, `--export-blend`, and custom `--runner-cmd` template.

### B. Diagnostics & Model Management
```bash
./scripts/run/rgbmocap-cli.sh doctor
./scripts/run/rgbmocap-cli.sh models list --group flow
./scripts/run/rgbmocap-cli.sh models download --for flow
./scripts/run/rgbmocap-cli.sh models import smplh /path/to/model.npz
```

### C. End-to-End Headless Run (`./scripts/run/rgbmocap-cli.sh run`)
```bash
# FlowHMR (moving camera + contact correction + FBX & BVH export)
./scripts/run/rgbmocap-cli.sh run \
  --video /path/to/clip.mp4 --start 2.0 --end 10.0 \
  --model flowhmr --moving-camera \
  --correct-contacts --correction-preset normal \
  --export-fbx /content/out/clip_flow.fbx \
  --export-bvh /content/out/clip_flow.bvh --bvh-preset blender

# ExMR (fast default, static camera, optional Blender bundle if Blender installed)
./scripts/run/rgbmocap-cli.sh run \
  --video /path/to/clip.mp4 --model exmr \
  --correct-contacts \
  --export-fbx /content/out/clip_exmr.fbx \
  --export-blend /content/out/clip_exmr.blend
```
Use `--resource-mode low_vram` on tighter GPUs (e.g., 8–16 GB VRAM).

### D. SAM-Body4D Reconstruction, SMPL22 Export & Bridge to Web Studio
```bash
# Check status / run inference + export SMPL22 .npz, BVH, FBX (and optional .blend)
./scripts/run/rgbmocap-cli.sh sambody4d --status
./scripts/run/rgbmocap-cli.sh sambody4d \
  --video /path/to/clip.mp4 --start 0.0 --end 5.0 \
  --batch-size 16 \
  --export-smpl --export-bvh --export-fbx

# Post-process an existing SAM-Body4D output folder without re-running GPU inference
./scripts/run/rgbmocap-cli.sh sambody4d --from-dir projects/sambody4d_clip_xxx --export-smpl --export-fbx --export-bvh

# Bridge exported SMPL22 track into a standard RGB MoCap project (openable directly in Web Studio!)
./scripts/run/rgbmocap-cli.sh sambody4d --from-dir projects/sambody4d_clip_xxx --to-project projects/sb4d_main --track 1
# Or standalone with --fps / --video / --overwrite / --json:
python3 tools/sambody4d_to_project.py --from-dir projects/sambody4d_clip_xxx --output-project projects/sb4d_main [--track N] [--video clip.mp4] [--fps F] [--overwrite] [--json]
```

**Google GNM Head facial tracking** (Apache 2.0, slim LiteRT + JAX, OpenXR 68 → ARKit 52 with real `tongueOut`, full Live Link CSV rotations; ~11 GiB host RAM budget; also selectable in Main GUI `Track Face > Face Engine`):
```bash
./scripts/run/rgbmocap-cli.sh gnm-head --status
./scripts/run/rgbmocap-cli.sh gnm-head --video /path/to/clip.mp4 --mode fast --landmark-preset edge_xxs --accelerator cpu \
  --export-livelink-csv /content/out/face.csv --export-openxr-json /content/out/openxr.json --export-blend /content/out/head.blend
./scripts/run/rgbmocap-cli.sh gnm-head --project projects/demo --person 1 --mode fit --fit-steps 400 --accelerator gpu
```

### E. Unified Upstream CLI Passthrough (`./scripts/run/rgbmocap-cli.sh`)
`scripts/run/rgbmocap-cli.sh` routes upstream subcommands (`check`, `reconstruct`, `correct`, `contacts`, `face`, `character`, `export`, `project`, `prepare-preview`, `preview`, `reference-fbx`, `stream`, `batch`, `open`, or explicit `upstream <args...>`) straight to `cli_boot.py`. Likewise, `scripts/run/rgbmocap-cli.sh run` accepts `--body-model soma_x`, `--camera-model vggt_commercial`, `--no-hamer`, `--gemx-smoothing`, `--body-contact`, `--hand-floor-guard`, `--knee-pin`, `--stay-in-place`, and `--finger-smoothing` directly (auto-routing via `cli_boot.py`).
- **FlowHMR SOMA-X + VGGT Commercial** (keep `--body-model soma_x` on subsequent `correct`/`export`/`project inspect`):
  ```bash
  ./scripts/run/rgbmocap-cli.sh check --model flowhmr --body-model soma_x --camera-model vggt_commercial --json
  ./scripts/run/rgbmocap-cli.sh reconstruct /path/to/clip.mp4 \
    --model flowhmr --project /content/mocap_data/projects/clip-soma \
    --body-model soma_x --camera moving --camera-model vggt_commercial --no-hamer
  ```
- **GEM-X temporal smoothing**: pass `--model gemx --gemx-smoothing off|weak|normal|strong` (default `off`).
- **SAM 3.1 text/click person tracking**:
  ```bash
  ./scripts/run/rgbmocap-cli.sh reconstruct /path/to/clip.mp4 \
    --model flowhmr --project /content/mocap_data/projects/clip \
    --find-person --tracker sam31 --sam31-prompt "person" --person 1
  ```
- **Advanced Motion Correction & Option Frame Ranges**:
  ```bash
  ./scripts/run/rgbmocap-cli.sh correct /content/mocap_data/projects/clip \
    --model flowhmr --mode flat --auto-floor --foot-lock --hand-lock \
    --body-contact --hand-floor-guard --knee-pin --stay-in-place
  # Optional frame ranges (JSON array of [start, end) pairs) for stay-in-place / hand-floor-guard:
  ./scripts/run/rgbmocap-cli.sh contacts set /content/mocap_data/projects/clip ranges.json --track stay-in-place --model flowhmr
  # Finger smoothing (ExMR, MAMMA, GVHMR with HandFlow): add --finger-smoothing on run/reconstruct/correct
  ```
- **Track Face options & Character Face Baking / PMX Foot-IK**:
  ```bash
  ./scripts/run/rgbmocap-cli.sh face track /content/mocap_data/projects/clip \
    --model flowhmr --sensitive-detection --jaw-from-lips --steady-blinks
  ./scripts/run/rgbmocap-cli.sh character /content/mocap_data/projects/clip \
    --model flowhmr --asset /path/to/model.pmx --face \
    --vmd-placement origin --vmd-root-bone center --vmd-foot-ik \
    --output /content/out/clip.vmd
  ```
  Use `--asset /path/to/character.fbx --face` to bake ARKit/PMX shape keys onto character FBX; add `--raw-face` to skip smoothing.
- **Blender export baked body mesh**: use `--format blend --body-mesh` or `--no-body-mesh` (SMPL-H/SMPL-X default off; FlowHMR SOMA-X and GEM-X default on; keep `.pc2` companion files in the bundle).
- **UE5 Mannequin (Manny / Quinn) FBX export**:
  ```bash
  ./scripts/run/rgbmocap-cli.sh export /content/mocap_data/projects/clip \
    --model flowhmr --fbx-profile ue5_mannequin --ue5-target quinn \
    --output /content/out/clip_quinn.fbx
  ```
- **Batch JSON queue**:
  ```bash
  ./scripts/run/rgbmocap-cli.sh batch queue.json --keep-going
  ```
- **GUI-only workflows**: ViDiHand2 reconstruction and **Track Object** (MoSE3 / object FBX export) run inside the Qt UI — open them through Single-Port Web Studio (`./scripts/web/rgbmocap-web.sh start --single-port`).

---

## 5. Zero-Small-Files Google Drive Sync Workflow

All Drive files live as single archives under `<drive-root>/`:
- `cache/rt_<module>_<hash8>.tar.zst` (1 compressed archive per runtime module; hash derived from `runtime-lock.json` / C++ solver / setup scripts)
- `weights/weights_<pack>.tar` (1 uncompressed PAX `.tar` per non-overlapping pack: `common`, `sam3d_body`, `hamer`, `flow`, `flow_soma`, `vggt_commercial`, `exmr`, `gvhmr`, `sam31`, `mose3`, `gemx`, `prompthmr`, `mamma`, `vidihand2`, `sambody4d`, `gnm` — preserves nanosecond `mtime_ns` and `.receipt.json`)
- `outputs/` (single exported files, or single `.tar` if syncing a project directory)

```bash
# 1. Inspect plan
python3 tools/colab_sync.py plan --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 2. Pack local weights once into single PAX .tar files on Drive (run from machine that has weights)
python3 tools/colab_sync.py pack-weights --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 3. Pack local runtime(s) once into single .tar.zst cache files on Drive (pruning stale hashes)
python3 tools/colab_sync.py pack-runtime --algo flow --drive-root /content/drive/MyDrive/RGBMocap --prune-old

# 4. Restore runtime cache to local SSD (auto-repairs uv Python symlinks & pyvenv.cfg)
python3 tools/colab_sync.py restore-runtime --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 5. Sync weights from Drive PAX .tar to local SSD (auto-repairs in-place receipts if needed)
export RGB_MOCAP_DATA=/content/mocap_data
python3 tools/colab_sync.py sync-weights --algo flow --drive-root /content/drive/MyDrive/RGBMocap --data-root "$RGB_MOCAP_DATA"

# 6. Send exported file or project folder back to Drive (folders auto-packed as single .tar)
python3 tools/colab_sync.py sync-output /content/out/dance.fbx --drive-root /content/drive/MyDrive/RGBMocap
```

---

## 6. Agent Execution Checklist

1. **Before starting Web Studio (default entrypoint)**: Run `./scripts/web/rgbmocap-web.sh doctor` (checks backend packages, GPU rendering profile & `--hw3d` recommendation, disk headroom) and optionally `start --single-port --dry-run`; after `start --single-port`, verify live endpoints with `./scripts/web/rgbmocap-web.sh status` and provide the matching `ssh -L 6900:127.0.0.1:6900` (or `8079` for Selkies) command when bound to `127.0.0.1`. Use `./scripts/web/rgbmocap-vnc.sh` only if explicitly requested.
2. **Before deploying**: Run `nvidia-smi` (verify GPU & BF16 capability) and `df -h` (verify local SSD headroom; `./scripts/run/rgbmocap-cli.sh doctor` also warns below `20 GiB`).
3. **Before running inference**: Verify readiness with `./scripts/run/rgbmocap-cli.sh models list --group <algo>` (or `sambody4d --status` / `gnm-head --status`); if weights are on Drive, sync only the needed pack(s) with `colab_sync.py sync-weights` (add `--with-vggt-commercial` when using commercial camera).
4. **After export**: Confirm the output file exists and is non-empty (`ls -lh`), and if running on Colab with `--drive-root`, sync final outputs back to Drive via `colab_sync.py sync-output` (or File Bridge `POST /api/archive-sync`).
5. **For watch-folder queues**: Verify `--dry-run` or `once` first before leaving `start` running, and check status/logs via `./scripts/run/rgbmocap-watch.sh status` / `logs`.
