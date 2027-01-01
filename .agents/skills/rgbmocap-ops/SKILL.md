---
name: rgbmocap-ops
description: >-
  Operate RGB MoCap (Linux / Colab) via natural language: selective per-algorithm
  deployment (flow, exmr, gvhmr, sam31, sambody4d, plus optional mose3, gemx,
  prompthmr, mamma), single-app remote Web Kiosk (rgbmocap-web.sh: KasmVNC
  default + optional Selkies + HTTPS File Bridge) and classic VNC/noVNC
  (rgbmocap-vnc.sh), zero-small-files Google Drive runtime cache & PAX-tar
  weight sync, headless CLI 3D mocap reconstruction (including FlowHMR SOMA-X /
  VGGT-Commercial, GEM-X smoothing), contact correction & frame-range tracks,
  character retargeting (FBX shape keys, UE5 Mannequin, PMX face/eye/foot-IK
  VMD), and FBX/BVH/Blend/SMPL/VMD export. Triggers: 部署, Colab部署, 按算法安装,
  同步权重, 打包缓存, 同步到Drive, 动作捕捉, 命令行转换, 导出FBX, 导出BVH, 导出Blend,
  FlowHMR, ExMR, GVHMR, SAM 3.1, SAM-Body4D, Web Kiosk, KasmVNC, Selkies,
  Web界面, 浏览器界面, 远程桌面, VNC, 文件收发桥, MoSE3, 物体追踪, SOMA-X, GEM-X.
---

# RGB MoCap Operations Skill (Linux / Colab)

Use this skill whenever the user asks in natural language to **deploy**, **update**, **cache/sync to Google Drive**, **diagnose**, **launch/manage remote Web Kiosk or VNC GUI**, **reconstruct 3D motion**, **correct contacts**, **retarget**, or **export** inside this repository.

> **Safety & Project Rules (Always Follow)**
> - Treat `models/`, `projects/`, `cache/`, `character_scenes/`, and `runtime*/` as **user-owned**. Never delete or overwrite them without explicit user approval.
> - **Never** store unpacked `runtime*/` or loose small files on Google Drive; always use single-file `.tar.zst` / PAX `.tar` archives via `tools/colab_sync.py`.
> - **Never** claim a GPU, inference, export, or install check passed unless you actually ran it.
> - **GPU BF16 check**: SAM 3.1 (`setup_sam31.sh`) requires native CUDA `bfloat16` (works on L4 / A100 / RTX 30/40/50; **fails on Colab T4**). Warn the user early if `nvidia-smi` shows T4.
> - **Remote GUI security defaults**: Keep `./rgbmocap-web.sh` and `./rgbmocap-vnc.sh` on default `--localhost` (`127.0.0.1`) + HTTPS/auth unless the user explicitly requests `--listen-all` or `--http`; never expose saved passwords from `~/.rgbmocap-web/` or `~/.vnc/` unless the user asks for login credentials. Remember `projects/` is strictly read-only in the File Bridge (`403` on upload/delete).
> - **KasmVNC `--hw3d` opt-in**: Keep `--hw3d` off by default (avoids NVIDIA/WSL2 DRI3 issues); enable only when `/dev/dri/renderD*` is confirmed via `doctor` and requested by the user.

---

## 1. Intent Router (Natural Language -> Command)

| User Intent | Primary Entry Point |
| --- | --- |
| 在 Colab 上一键按算法部署（拉代码 + 恢复缓存 + 同步权重） | `bash colab_deploy.sh --algo <algo> --drive-root <drive>` |
| 本地/服务器按算法精简安装运行时（不装不需要的环境） | `./install_linux.sh --algo <algo> [--skip-blender]` |
| 安装可选扩展（MoSE3 物体追踪 / GEM-X / PromptHMR / MAMMA） | `./setup_mose3.sh --yes` / `./setup_{gemx,prompthmr,mamma}.sh --yes` |
| 浏览器单应用远程界面体检 / 启动 / 停止（KasmVNC + HTTPS 文件收发桥） | `./rgbmocap-web.sh doctor` / `./rgbmocap-web.sh start` / `stop` |
| 切换 Selkies 流式 Web 后端（WebSockets / WebRTC） | `./rgbmocap-web.sh start --backend selkies [--webrtc]` |
| 经典远程桌面（macOS 屏幕共享 `⌘ + K` / noVNC） | `./rgbmocap-vnc.sh start` / `status` / `stop` |
| 查看缓存与权重同步计划（干跑） | `python3 tools/colab_sync.py plan --algo <algo> --drive-root <drive>` |
| 把本地运行时 / 权重打包为单文件存到 Drive（零小文件） | `python3 tools/colab_sync.py pack-runtime / pack-weights ...` |
| 从 Drive 单包同步权重到本机 SSD 并校验/修复 `.receipt.json` | `python3 tools/colab_sync.py sync-weights --algo <algo> --drive-root <drive> --data-root <ssd>` |
| 将导出的产物或项目目录回写到 Drive（目录自动打包成单 `.tar`） | `python3 tools/colab_sync.py sync-output <local_path> --drive-root <drive>` |
| 环境体检 / 查看模型就绪状态 | `./rgbmocap-cli.sh doctor` / `./rgbmocap-cli.sh models list --group <algo>` |
| 端到端视频动作捕捉 + 接触修正 + 导出 FBX / BVH / Blend | `./rgbmocap-cli.sh run --video <mp4> --model <model> ...` |
| SAM-Body4D 4D 重建 + 导出 SMPL `.npz` / BVH / FBX / Blend | `./rgbmocap-cli.sh sambody4d --video <mp4> ...` |
| 高级 CLI：SOMA-X / GEM-X、SAM 3.1 选人、帧区间接触、角色表情/PMX IK、UE5 FBX、批处理 | `./runtime/bin/python -I -X utf8 cli_boot.py <subcmd> ...` |

---

## 2. Selective Deployment (Per-Algorithm, Minimal Downloads)

Supported `--algo` values (comma-separated or repeatable, e.g. `--algo flow` or `--algo exmr,sam31`):
- `flow` (`flowhmr`): `runtime` + `runtime_flow` + `_motion_correction.so` (skips 7.2G `runtime_exmr`, `gui`, `hand`, `htd`, `blender`).
- `exmr`: `runtime` + `runtime_exmr` + `_motion_correction.so`.
- `gvhmr`: `runtime` + `runtime_hand` + `runtime_htd` + `_motion_correction.so` (use `gvhmr-core` to skip hand/htd).
- `sam31`: `runtime` + `runtime_exmr` + optional `runtime_sam31` (needs native BF16 GPU).
- `sambody4d`: fully isolated `runtime_sambody4d` (does **not** require the 6 core runtimes).
- `all`: full 6-profile installation.

### A. Colab / Cloud VM One-Command Deploy
```bash
# Deploy ONLY FlowHMR (skips Blender unless --with-blender is passed)
bash colab_deploy.sh \
  --repo https://github.com/<owner>/<repo>.git \
  --branch linux-port \
  --algo flow \
  --drive-root /content/drive/MyDrive/RGBMocap \
  --data-root /content/mocap_data

# Dry-run plan first (inspect cache HIT/MISS and required single-file archives)
bash colab_deploy.sh --algo flow --drive-root /content/drive/MyDrive/RGBMocap --dry-run
```

Add `--with-blender` only when `.blend` export or Blender character retargeting is needed. Add `--with-hamer` if FlowHMR needs optional HaMeR finger refinement.

### B. Local / Dedicated Linux Server Selective Install
```bash
# Install only FlowHMR without Blender
./install_linux.sh --algo flow --skip-blender

# Install ExMR + SAM 3.1 (native BF16 GPU required)
./install_linux.sh --algo exmr --skip-blender
./setup_sam31.sh --yes

# Optional upstream extensions (close RGB MoCap first)
./setup_mose3.sh --yes                           # Track Object MoSE3 (reuses runtime_exmr, CC BY-NC 4.0)
./setup_gemx.sh --yes                            # GEM-X native SOMA (Turing+ & R580+ driver, ~12 GiB temp space)
./setup_prompthmr.sh --yes [--camera|--no-camera] # PromptHMR
./setup_mamma.sh --yes                           # Multi-camera MAMMA (g++ & CUDA 12.8 nvcc, ~18 GiB free)

# Install isolated SAM-Body4D only
./setup_sambody4d.sh --skip-occlusion-ckpts
```

After code updates (`git pull --ff-only`), if dependencies did not change, run `./install_linux.sh --algo <algo> --verify-only` (or re-run `colab_deploy.sh`, which hits the `<hash8>` cache automatically).

---

## 3. Zero-Small-Files Google Drive Sync Workflow

All Drive files live as single archives under `<drive-root>/`:
- `cache/rt_<module>_<hash8>.tar.zst` (1 compressed archive per runtime module; hash derived from `runtime-lock.json` / C++ solver / setup scripts)
- `weights/weights_<pack>.tar` (1 uncompressed PAX `.tar` per non-overlapping pack: `common`, `sam3d_body`, `hamer`, `flow`, `exmr`, `gvhmr`, `sam31`, `sambody4d` — preserves nanosecond `mtime_ns` and `.receipt.json`)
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

## 4. Headless CLI Conversion, Correction & Export

Always set `export RGB_MOCAP_DATA=/content/mocap_data` when weights/projects live outside the repo root.

### A. Diagnostics & Model Management
```bash
./rgbmocap-cli.sh doctor
./rgbmocap-cli.sh models list --group flow
./rgbmocap-cli.sh models download --for flow
./rgbmocap-cli.sh models import smplh /path/to/model.npz
```

### B. End-to-End Headless Run (`./rgbmocap-cli.sh run`)
```bash
# FlowHMR (moving camera + contact correction + FBX & BVH export)
./rgbmocap-cli.sh run \
  --video /path/to/clip.mp4 --start 2.0 --end 10.0 \
  --model flowhmr --moving-camera \
  --correct-contacts --correction-preset normal \
  --export-fbx /content/out/clip_flow.fbx \
  --export-bvh /content/out/clip_flow.bvh --bvh-preset blender

# ExMR (fast default, static camera, optional Blender bundle if Blender installed)
./rgbmocap-cli.sh run \
  --video /path/to/clip.mp4 --model exmr \
  --correct-contacts \
  --export-fbx /content/out/clip_exmr.fbx \
  --export-blend /content/out/clip_exmr.blend
```
Use `--resource-mode low_vram` on tighter GPUs (e.g., 8–16 GB VRAM).

### C. SAM-Body4D Reconstruction & MHR -> SMPL / BVH / FBX Export
```bash
# Check status / run inference + export SMPL22 .npz, BVH, FBX (and optional .blend)
./rgbmocap-cli.sh sambody4d --status
./rgbmocap-cli.sh sambody4d \
  --video /path/to/clip.mp4 --start 0.0 --end 5.0 \
  --batch-size 16 \
  --export-smpl --export-bvh --export-fbx

# Post-process an existing SAM-Body4D output folder without re-running GPU inference
./rgbmocap-cli.sh sambody4d --from-dir projects/sambody4d_clip_xxx --export-fbx --export-bvh
```

### D. Upstream Full CLI (`cli_boot.py`) for Advanced Features
Use `./runtime/bin/python -I -X utf8 cli_boot.py` (see `docs/CLI.md`) when the user requests:
- **FlowHMR SOMA-X + VGGT Commercial** (keep `--body-model soma_x` on subsequent `correct`/`export`/`project inspect`):
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py check --model flowhmr --body-model soma_x --camera-model vggt_commercial --json
  ./runtime/bin/python -I -X utf8 cli_boot.py reconstruct /path/to/clip.mp4 \
    --model flowhmr --project /content/mocap_data/projects/clip-soma \
    --body-model soma_x --camera moving --camera-model vggt_commercial --no-hamer
  ```
- **GEM-X temporal smoothing**: pass `--model gemx --gemx-smoothing off|weak|normal|strong` (default `off`).
- **SAM 3.1 text/click person tracking**:
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py reconstruct /path/to/clip.mp4 \
    --model flowhmr --project /content/mocap_data/projects/clip \
    --find-person --tracker sam31 --sam31-prompt "person" --person 1
  ```
- **Advanced Motion Correction & Option Frame Ranges**:
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py correct /content/mocap_data/projects/clip \
    --model flowhmr --mode flat --auto-floor --foot-lock --hand-lock \
    --body-contact --hand-floor-guard --knee-pin --stay-in-place
  # Optional frame ranges (JSON array of [start, end) pairs) for stay-in-place / hand-floor-guard:
  ./runtime/bin/python -I -X utf8 cli_boot.py contacts set /content/mocap_data/projects/clip ranges.json --track stay-in-place --model flowhmr
  # Finger smoothing (ExMR, MAMMA, GVHMR with HandFlow): add --finger-smoothing on reconstruct/correct
  ```
- **Track Face options & Character Face Baking / PMX Foot-IK**:
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py face track /content/mocap_data/projects/clip \
    --model flowhmr --sensitive-detection --jaw-from-lips --steady-blinks
  ./runtime/bin/python -I -X utf8 cli_boot.py character /content/mocap_data/projects/clip \
    --model flowhmr --asset /path/to/model.pmx --face \
    --vmd-placement origin --vmd-root-bone center --vmd-foot-ik \
    --output /content/out/clip.vmd
  ```
  Use `--asset /path/to/character.fbx --face` to bake ARKit/PMX shape keys onto character FBX; add `--raw-face` to skip smoothing.
- **Blender export baked body mesh**: use `--format blend --body-mesh` or `--no-body-mesh` (SMPL-H/SMPL-X default off; FlowHMR SOMA-X and GEM-X default on; keep `.pc2` companion files in the bundle).
- **UE5 Mannequin (Manny / Quinn) FBX export**:
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py export /content/mocap_data/projects/clip \
    --model flowhmr --fbx-profile ue5_mannequin --ue5-target quinn \
    --output /content/out/clip_quinn.fbx
  ```
- **Batch queue**:
  ```bash
  ./runtime/bin/python -I -X utf8 cli_boot.py batch queue.json --keep-going
  ```
- **Desktop-only workflows**: ViDiHand2 reconstruction and **Track Object** (MoSE3 / object FBX export) run in the desktop UI (accessible remotely via `./rgbmocap-web.sh` or `./rgbmocap-vnc.sh`).

---

## 5. Remote GUI: Web Kiosk & Classic VNC

All remote GUI modes run the unmodified upstream Qt UI over zero-collision displays/ports:

| Entry Point | Display | Main Port | Companion Port | Client Notes |
| --- | --- | --- | --- | --- |
| `./rgbmocap-web.sh` (default `kasmvnc`) | `:2` | Web `https://127.0.0.1:6901` | File Bridge `https://127.0.0.1:6902` | Chromium/Firefox recommended (Safari has KasmVNC WebSocket Basic Auth issues) |
| `./rgbmocap-web.sh --backend selkies` | `:3` | Web `https://127.0.0.1:8080` | File Bridge `https://127.0.0.1:8081` | Modern `selkies` WebSockets / `--webrtc`; legacy `selkies-gstreamer` stream is HTTP |
| `./rgbmocap-vnc.sh` | `:1` | RFB `127.0.0.1:5901` | noVNC `http://127.0.0.1:6080` | Best for macOS Screen Sharing (`⌘ + K`) |

```bash
# Inspect tools, backends, GPU render nodes & planned launch commands
./rgbmocap-web.sh doctor
./rgbmocap-web.sh start --dry-run

# Start default KasmVNC single-app kiosk (Openbox borderless maximized main window + decorated dialogs)
./rgbmocap-web.sh start
# Optional flags: --listen-all | --http | --hw3d | --no-files | --no-audio | --backend selkies [--webrtc]

# Manage session and password (0600 credentials under $WEB_DIR, default ~/.rgbmocap-web, user rgbmocap)
./rgbmocap-web.sh status
./rgbmocap-web.sh restart
./rgbmocap-web.sh stop
./rgbmocap-web.sh passwd

# SSH tunnel when keeping default --localhost binding
ssh -L 6901:127.0.0.1:6901 -L 6902:127.0.0.1:6902 user@<server-ip>
```

The built-in pure-stdlib File Bridge (`tools/web_file_bridge.py`) roots at `RGB_MOCAP_DATA` (default repo root): `uploads/` supports upload/list/download/delete, `exports/` supports list/download/delete, and `projects/` is strictly **read-only**.

---

## 6. Agent Execution Checklist

1. **Before deploying**: Run `nvidia-smi` (verify GPU & BF16 capability) and `df -h` (verify local SSD headroom).
2. **Before running inference**: Verify readiness with `./rgbmocap-cli.sh models list --group <algo>` (or `sambody4d --status`); if weights are on Drive, sync only the needed pack(s) with `colab_sync.py sync-weights`.
3. **After export**: Confirm the output file exists and is non-empty (`ls -lh`), and if running on Colab with `--drive-root`, sync final outputs back to Drive via `colab_sync.py sync-output`.
4. **Before starting Web Kiosk / VNC**: Run `./rgbmocap-web.sh doctor` (and optionally `start --dry-run`) to check backend packages and ports; after `start`, verify live endpoints with `./rgbmocap-web.sh status` and provide the matching `ssh -L` command when bound to `127.0.0.1`.
