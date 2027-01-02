# SAM-Body4D (Optional Linux Integration)

[SAM-Body4D](https://github.com/gaomingqi/sam-body4d) is a training-free 4D human mesh recovery pipeline combining **SAM 3** video tracking, optional **Diffusion-VAS** + **Depth-Anything V2** occlusion recovery, **MoGe-2** FoV estimation, and **SAM 3D Body** (MHR mesh recovery).

## Isolated Runtime Setup

SAM-Body4D uses its own isolated Python 3.12 CUDA 12.8 environment in `runtime_sambody4d/` and upstream checkout in `third_party/sam-body4d/` (both gitignored) so it never disturbs RGB MoCap's pinned core runtimes.

```bash
./scripts/setup/setup_sambody4d.sh
```

Useful flags:
- `./scripts/setup/setup_sambody4d.sh --checkpoints-only`: skip venv/package build and only download/check checkpoints.
- `./scripts/setup/setup_sambody4d.sh --skip-occlusion-ckpts`: skip Diffusion-VAS and Depth-Anything V2 weights when running without occlusion recovery.
- `./scripts/setup/setup_sambody4d.sh --ckpt-root /path/to/models/sambody4d`: override checkpoint directory (defaults to `$RGB_MOCAP_DATA/models/sambody4d`).

## Checkpoints (Public vs. Gated)

All checkpoints live under `$RGB_MOCAP_DATA/models/sambody4d/`:

| Checkpoint | Access | Path |
|---|---|---|
| MoGe-2 ViT-L Normal | Public (auto) | `moge-2-vitl-normal/model.pt` |
| Depth-Anything V2 ViT-L | Public (auto, occlusion only) | `depth_anything_v2_vitl.pth` |
| Diffusion-VAS Amodal Seg | Public (auto, occlusion only) | `diffusion-vas-amodal-segmentation/` |
| Diffusion-VAS Content Comp | Public (auto, occlusion only) | `diffusion-vas-content-completion/` |
| SAM 3 | **Gated (Hugging Face)** | `sam3/sam3.pt` |
| SAM 3D Body DINOv3 | **Gated (Hugging Face)** | `sam-3d-body-dinov3/model.ckpt`, `model_config.yaml`, `assets/mhr_model.pt` |

To obtain the gated Meta checkpoints:
1. Request and accept access on Hugging Face:
   - `https://huggingface.co/facebook/sam3`
   - `https://huggingface.co/facebook/sam-3d-body-dinov3`
2. Authenticate once:
   ```bash
   ./runtime_sambody4d/bin/hf auth login
   # or: export HF_TOKEN=hf_...
   ```
3. Re-run:
   ```bash
   ./scripts/setup/setup_sambody4d.sh --checkpoints-only
   ```

## RTX 3090 (24 GB VRAM) Recommendations

Upstream defaults (`batch_size: 64`, `completion.enable: true`) target an 80 GB H800. This integration defaults to:
- `batch_size: 16` (configurable via `--batch-size`)
- `completion.enable: false` (enable per run with `--occlusion-recovery` only when severe occlusions occur)

## Headless CLI Usage

Check runtime and checkpoint readiness:
```bash
./scripts/run/rgbmocap-cli.sh doctor
./scripts/run/rgbmocap-cli.sh sambody4d --status
```

Run headless 4D mesh recovery (with optional trim and headless Blender 4.5 `.blend` sequence export):
```bash
./scripts/run/rgbmocap-cli.sh sambody4d \
  --video /path/to/video.mp4 \
  --start 0.0 --end 3.0 \
  --batch-size 16 \
  --export-blend /path/to/output_4d.blend
```

You can also invoke via `run --model sambody4d`:
```bash
./scripts/run/rgbmocap-cli.sh run --model sambody4d --video /path/to/video.mp4 --start 0.0 --end 3.0 --export-blend /path/to/output_4d.blend
```

Outputs include:
- `manifest.json`: versioned output contract (`rgbmocap.sambody4d.result`, v1)
- `params/track_<id>.npz`: per-track SAM 3D Body & MHR parameters saved without pickle
- `4d_*.mp4`: rendered 4D mesh overlay video
- `mesh_4d_individual/<person_id>/*.ply`: per-frame 3D meshes
- `focal_4d_individual/<person_id>/*.json`: per-frame focal length & camera translation
- `sambody4d_summary.json`: run summary (includes `manifest` path and `tracks`)
- Optional `.blend`: animated Blender 4.5 scene importing each person's `.ply` sequence

## Output contract (manifest v1)

When a run finishes cleanly, `manifest.json` is written atomically at the output directory root with:
- `schema`: `"rgbmocap.sambody4d.result"`, `schema_version`: `1`, `status`: `"complete"`
- `video`, `run_video`, `trim` (`start`, `end`), `fps`, `batch_size`, `occlusion_recovery`, `adapter_version`, `elapsed_sec`, `created_utc`
- `engine`: `{commit, pinned, matches_pin, dirty}`
- `coordinate_systems`:
  - `ply`: `"opengl_camera: (pred_vertices+pred_cam_t) rotated 180deg about X; Y up, -Z forward, meters"`
  - `params`: `"sam_3d_body native camera frame (OpenCV x right, y down, z forward) + pred_cam_t; upstream mesh folders index per-frame order (pid+1), use track_id for identity"`
- `people`: list of tracked people, each pointing to `params_file` (`params/track_<id>.npz`), `rows`, `first_frame`, `last_frame`, `mesh_folders`, `vertex_count`, `face_count`
- `files`: `overlay_videos`, `mesh_root`, `focal_root`, `params_root`, `mesh_count`, `mesh_folders`, `blend_path`

Note the distinction between `mesh_4d_individual/<person_id>/` and `track_id`: upstream names mesh folders by the per-frame index (`pid+1`), so if a person temporarily disappears in a frame, folder numbering shifts; `params/track_<id>.npz` is keyed by the persistent SAM 3 `track_id` and records `mesh_folder` per row.

Each `params/track_<id>.npz` stores `frame_index`, `mesh_folder`, and float32 arrays (no pickle): `bbox`, `focal_length`, `pred_keypoints_3d`, `pred_keypoints_2d`, `pred_cam_t`, `pred_pose_raw`, `global_rot`, `body_pose_params`, `hand_pose_params`, `scale_params`, `shape_params`, `expr_params`, `pred_joint_coords` (127 MHR joints), `pred_global_rots`, `mhr_model_params`.

## SMPL / BVH / FBX Export (`mhr2smpl`)

Convert SAM-Body4D MHR meshes into standard 22-joint **SMPL** `.npz`, **BVH**, and binary **FBX** skeletal animations using the lightweight feedforward `MinimalMultiViewNet` from [yangtiming/Fast-SAM-3D-Body](https://github.com/yangtiming/Fast-SAM-3D-Body) (MIT License) and the barycentric MHR→SMPL mapping from [facebookresearch/MHR](https://github.com/facebookresearch/MHR) (Apache-2.0 License).

### Assets & prerequisites
- Public converter weights (~10 MB total) are fetched automatically on demand or ahead of time via:
  ```bash
  ./scripts/setup/setup_sambody4d.sh --mhr2smpl-only
  ```
  Stored under `$RGB_MOCAP_DATA/models/sambody4d/mhr2smpl/`.
- Requires `SMPL_NEUTRAL.pkl` registered at `$RGB_MOCAP_DATA/models/body_models/smpl/SMPL_NEUTRAL.pkl` (same file used by PromptHMR; import via `./scripts/run/rgbmocap-cli.sh models import smpl /path/to/SMPL_NEUTRAL.pkl`).

### Usage

Post-process an existing SAM-Body4D output directory (takes seconds; no inference re-run):
```bash
./scripts/run/rgbmocap-cli.sh sambody4d \
  --from-dir /path/to/sambody4d_output \
  --export-smpl --export-bvh --export-fbx
```
Pass `--export-dir <dir>` to customize the output location (defaults to `<output_dir>/smpl_export/`) and `--track <id>` (repeatable) to filter specific tracks.

You can also pass `--export-smpl` / `--export-bvh` / `--export-fbx` alongside `--video` to run inference and export in one step.

### Output files & limits
- `track_<id>_smpl.npz` (no pickle): dense `first_frame..last_frame` timeline with `frame_index`, `observed` (tracking gaps use last-observation hold), `global_orient [T,3]`, `body_pose [T,63]`, `betas [10]` (median shape), `betas_per_frame [T,10]`, `transl [T,3]` (Y-up meters, centroid-aligned to the MHR mesh), `rest_joints [22,3]`, `joints_3d [T,22,3]`, `fps`, `pve_mm`.
- `track_<id>.bvh`: 22-joint Y-up BVH (cm).
- `track_<id>.fbx`: 22-joint binary FBX 7.4 (`UnitScaleFactor=100`).
- `smpl_export_manifest.json`: export metadata and per-track PVE (mm).
- **Known limits**: outputs **22 body joints only** (no finger or facial animation); uses SAM-Body4D's camera coordinate frame (best suited for static cameras).

## Bridge to Standard RGB MoCap Project (`sambody4d_to_project`)

After exporting `SMPL22` parameters (`--export-smpl`), you can bridge a SAM-Body4D track into a standard GVHMR-compatible RGB MoCap workspace to unlock upstream **contact correction** (`Foot Lock` / `Body Contact` / `Stay in Place`), **character retargeting** (`FBX` / `VRM` / `PMX` / `UE5 Mannequin`), and **3D viewport inspection** in `./scripts/run/rgbmocap.sh`:

```bash
# Via scripts/run/rgbmocap-cli.sh (reads existing smpl_export/track_*_smpl.npz)
./scripts/run/rgbmocap-cli.sh sambody4d \
  --from-dir /path/to/sambody4d_output \
  --to-project /path/to/projects/sambody4d_main \
  --track 1

# Or invoke the standalone converter directly (supports --fps, --video, --overwrite, --json)
python3 tools/sambody4d_to_project.py \
  --from-dir /path/to/sambody4d_output \
  --output-project /path/to/projects/sambody4d_main \
  [--track N] [--video clip.mp4] [--fps F] [--overwrite] [--json]
```

You can also chain inference, `mhr2smpl` export, and project conversion in one command by combining `--video`, `--export-smpl`, and `--to-project <DIR>` on `./scripts/run/rgbmocap-cli.sh sambody4d`.

What the bridge produces:
- `project.json` (workspace manifest v2, `active_model: "gvhmr"`)
- `gvhmr/project.json` (take manifest v1, `imported_from: "sambody4d"`, `sambody4d_track_id`)
- `gvhmr/hmr4d_results.pt` (validated SMPL-X `smpl_params_global` / `smpl_params_incam` with zero-initialized 45-dim hands and speed-derived `net_outputs.static_conf_logits` for `[L_Ankle, L_Foot, R_Ankle, R_Foot, L_Wrist, R_Wrist]`)
- `gvhmr/initial_sources.json` (exact `[st_size, st_mtime_ns]` stamp)
- Optional `input.mp4` and `gvhmr/input.mp4` (hardlinked, symlinked, or copied from `--video` or auto-discovered from `manifest.json` / `sambody4d_summary.json` / `smpl_export_manifest.json`)

> **Note**: When converting via `./scripts/run/rgbmocap-cli.sh sambody4d --from-dir ... --to-project ...`, `track_*_smpl.npz` must already exist (run `--from-dir ... --export-smpl` first if needed). If you omit `--track`, the first discovered track is imported. Pass `--overwrite` when writing into an existing non-empty project directory.

Next steps with the bridged workspace:
```bash
# Run upstream contact correction (Foot Lock / Body Contact / Stay in Place)
./scripts/run/rgbmocap-cli.sh correct /path/to/projects/sambody4d_main \
  --model gvhmr --mode flat --auto-floor --foot-lock --body-contact --stay-in-place

# Retarget to character (FBX / VRM / PMX) or UE5 Mannequin FBX
./scripts/run/rgbmocap-cli.sh export /path/to/projects/sambody4d_main \
  --model gvhmr --fbx-profile ue5_mannequin --ue5-target quinn --output out_quinn.fbx

# Or open directly in the 3D desktop/Web Studio viewport
./scripts/run/rgbmocap.sh --project /path/to/projects/sambody4d_main
```

## Upstream pinning & tracking

`third_party/sam-body4d/` is pinned to `UPSTREAM_COMMIT` in `mocap/sambody4d_runtime.py`. Setup keeps the upstream checkout clean (external configs are written to `.setup/sambody4d/gradio-body4d.yaml` and per-run `body4d_run.yaml`).

To test upgrading the upstream checkout:
1. Fetch, install, and run the Python API contract check against a target ref (automatically rolls back to the previous commit on failure):
   ```bash
   ./scripts/setup/setup_sambody4d.sh --engine-ref origin/main
   ```
2. Run the end-to-end self-test on a short clip:
   ```bash
   ./scripts/run/rgbmocap-cli.sh sambody4d --selftest --video /path/to/clip.mp4 --seconds 1.0 --batch-size 4
   ```
3. Only after `--selftest` passes, update `UPSTREAM_COMMIT` in `mocap/sambody4d_runtime.py` and commit.

## Self-test

Run Layer 1 (runtime readiness, pin status, core checkpoints, and Python API contract checks without loading weights):
```bash
./scripts/run/rgbmocap-cli.sh sambody4d --selftest
```

Add `--video` (or set `SAMBODY4D_SELFTEST_VIDEO`) to also run Layer 2 (real GPU short-clip inference, manifest validation, PLY/npz row parity, and finite joint checks under `cache/sambody4d-selftest/`):
```bash
./scripts/run/rgbmocap-cli.sh sambody4d --selftest --video /path/to/clip.mp4 --seconds 1.0 --batch-size 4
```
Pass `--keep` to retain the temporary selftest output directory, or `--json` for machine-readable output.

## Main GUI Integration (`./scripts/run/rgbmocap.sh`)

SAM-Body4D is also selectable directly inside the main desktop / Web Studio interface under **AI Motion Model > SAM-Body4D**:

- **Settings panel**: configure **Batch Size** (`1–64`, default `16`), **Occlusion Recovery (Diffusion-VAS)**, **Track ID** (`0` = auto first track), **Also export 4D PLY Blender (.blend)**, and **Also export SMPL BVH / FBX sidecars**.
- **Readiness & Model Manager**: the readiness indicator checks the isolated `runtime_sambody4d/`, required checkpoints (highlighting gated Meta HF models), `mhr2smpl` converter weights, and `SMPL_NEUTRAL.pkl`. Open **Model Manager > SAM-Body4D** to inspect counts (`Public core`, `Public occlusion`, `Gated Meta`, `MHR2SMPL`, `SMPL_NEUTRAL.pkl`) and copy setup commands, then click **Refresh**.
- **Automatic workspace bridge**: clicking **Reconstruct 3D** runs `sambody4d_gui_worker_boot.py` (`sambody4d_reconstruct` stage), saves raw outputs under `<workspace>/sambody4d_raw/`, converts MHR to SMPL22, and bridges the selected track into a **GVHMR-compatible RGB MoCap workspace** (emitting `sambody4d_ready`). The main viewport automatically opens the bridged `gvhmr` project with **Motion Correction**, **Track Face**, character retargeting, and export unlocked.

## Gradio Web UI

Launch the interactive Gradio UI bound by default to `127.0.0.1:7860` (uses external config `.setup/sambody4d/gradio-body4d.yaml`, keeping the upstream checkout clean):
```bash
./scripts/run/rgbmocap-sambody4d-gradio.sh
```
Use SSH port forwarding (`ssh -L 7860:127.0.0.1:7860 <host>`) for remote access, or pass `--host=0.0.0.0` (unauthenticated; prints a warning). Then open `http://127.0.0.1:7860` in your browser.
