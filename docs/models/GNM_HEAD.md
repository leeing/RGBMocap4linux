# Google GNM Head (Optional Facial Tracking Integration)

[Google GNM (Gaussian Neural Model) Head](https://github.com/google/GNM) is an Apache 2.0 3D head and facial expression tracker. This fork integrates **GNM Head v4.0** as an optional, fully isolated Linux runtime (`runtime_gnm/`) that plugs into both the headless CLI (`./scripts/run/rgbmocap-cli.sh gnm-head`) and the Main GUI (`Track Face > Face Engine`).

> **Note on GNM Body v4 Preview**: Upstream GNM currently provides a head/face video predictor (`glr_head` + `gmr_head` + `gnm_head` + OpenXR expression mapper). **GNM Body v4 Preview has no video predictor yet** and is not integrated here.

## License

- Code and model weights in `google/GNM`, `google/gnm-v4`, `google/glr-v4`, `google/gmr-v4`, and `google/gnm-expression-mapper-v4` are released under the **Apache 2.0** license (verify upstream model cards before redistribution).

## Isolated Runtime Setup (`./scripts/setup/setup_gnm.sh`)

GNM Head runs inside its own Python 3.12 environment (`runtime_gnm/`) with an upstream checkout pinned in `mocap/gnm_runtime.py` (`third_party/google-gnm/`, commit `aa3c1150a8b0ab75304cd8784a840accb5a47f0c`). Both directories are gitignored so core RGB MoCap environments remain untouched.

By default, setup installs a **slim LiteRT + JAX stack** (`ai-edge-litert`, `optax`, `chex`, `einops`, `opencv-python-headless`, `huggingface-hub`, etc.) **without TensorFlow (~1.98 GiB) or Mitsuba/DrJit bloat**:

```bash
./scripts/setup/setup_gnm.sh
```

Useful flags:
- `./scripts/setup/setup_gnm.sh --skip-checkpoints`: build only the `runtime_gnm/` venv and checkout (used by `scripts/cloud/colab_deploy.sh --algo gnm`).
- `./scripts/setup/setup_gnm.sh --checkpoints-only`: skip venv installation and download/verify checkpoints into `$RGB_MOCAP_DATA/models/gnm`.
- `./scripts/setup/setup_gnm.sh --with-glr-large`: also download the optional `glr_head_large` ViT-Large landmark detector (~1.48 GiB).
- `./scripts/setup/setup_gnm.sh --ckpt-root /path/to/models/gnm`: override the checkpoint directory (also honors `GNM_CACHE_DIR` / `GNM_CKPT_ROOT`).
- `./scripts/setup/setup_gnm.sh --cpu-only` / `--cuda-jax`: force CPU-only JAX or explicitly install `jax[cuda12]`.
- `./scripts/setup/setup_gnm.sh --with-tensorflow` / `--with-mitsuba`: opt into optional upstream dependencies if needed.

### Checkpoints

All checkpoints are stored under `$RGB_MOCAP_DATA/models/gnm/`:

| Key | Access | Path | Approx. Size |
| --- | --- | --- | --- |
| `gnm_head` | Required (auto) | `v4_0/gnm_head.npz` | ~51 MiB |
| `glr_head_small` (`model.tflite` + `metadata.json`) | Required (auto) | `glr_head_small/` | ~32 MiB |
| `gmr_head` (`model.tflite` + `metadata.json`) | Required (auto) | `gmr_head/` | ~1.74 GiB |
| `openxr_mapper` (`model.tflite` + `metadata.json`) | Required (auto) | `openxr_mapper/` | ~2.6 MiB |
| `glr_head_large` (`model.tflite` + `metadata.json`) | Optional (`--with-glr-large`) | `glr_head_large/` | ~1.48 GiB |

## Presets: Fast vs. Quality

| Mode / GUI Option | Pipeline | Notes |
| --- | --- | --- |
| **Fast** (`--mode fast`, GUI: `GNM Head — Fast (GMR + OpenXR)`) | GLR landmarks + GMR Head LiteRT regressor + OpenXR expression mapper | Fastest turnaround; recommended default for most clips. |
| **Quality** (`--mode fit`, GUI: `GNM Head — Quality (JAX Fit)`) | GLR landmarks + JAX optimization (`--fit-steps`, default `400`) + OpenXR expression mapper | Higher accuracy and tighter alignment at higher compute cost. |

Landmark detector presets:
- `edge_xxs` (default): uses `glr_head_small` (~32 MiB).
- `vit_large`: uses optional `glr_head_large` (~1.48 GiB; fetch with `./scripts/setup/setup_gnm.sh --checkpoints-only --with-glr-large`).

## CPU vs. CUDA JAX & Memory Budget

- `./scripts/setup/setup_gnm.sh` automatically detects an NVIDIA GPU and selects CUDA JAX (`jax[cuda12]`) unless `--cpu-only` is passed; pass `--cuda-jax` to request CUDA explicitly.
- Headless CLI defaults to `--accelerator cpu` so it can run safely alongside heavy PyTorch body-tracking jobs without competing for VRAM. Pass `--accelerator gpu` for accelerated JAX fitting when VRAM is available.
- **Memory budget warning**: Plan for roughly **~11 GiB host RAM** headroom during inference/fitting (especially in `fit` mode or alongside `vit_large`). Avoid running GNM Head concurrently with another heavy model on memory-constrained machines.

## OpenXR 68 → ARKit 52, `tongueOut` & Live Link CSV

- GNM Head predicts the **68 OpenXR facial expression channels** (`OPENXR_68_CHANNELS` in `mocap/gnm_openxr_arkit.py`), including five tongue channels (`tongue_out`, `tongue_left`, `tongue_right`, `tongue_up`, `tongue_down`).
- `openxr68_to_arkit52()` maps OpenXR expressions to the 52 ARKit blendshapes used by RGB MoCap — including a **real `tongueOut` channel** derived from GNM's tongue prediction rather than a zero placeholder.
- Eye-look channels are computed from tracked eyeball rotations (`apply_eye_look_from_rotations()`), and `write_gnm_livelink_csv()` exports **Unreal Live Link CSV with full head and eye rotations** (`rotations_to_livelink_euler()`).

## Headless CLI Usage (`./scripts/run/rgbmocap-cli.sh gnm-head`)

Inspect runtime and checkpoint readiness:

```bash
./scripts/run/rgbmocap-cli.sh doctor
./scripts/run/rgbmocap-cli.sh gnm-head --status
./scripts/run/rgbmocap-cli.sh gnm-head --status --json
```

Run standalone on a video with exports:

```bash
./scripts/run/rgbmocap-cli.sh gnm-head \
  --video /path/to/clip.mp4 \
  --start 0.0 --end 5.0 \
  --mode fast \
  --landmark-preset edge_xxs \
  --accelerator cpu \
  --export-livelink-csv /path/to/face_livelink.csv \
  --export-openxr-json /path/to/face_openxr68.json \
  --export-blend /path/to/gnm_head.blend
```

Run against an existing RGB MoCap project (reusing tracked person bounding boxes and bridging face results into the project):

```bash
./scripts/run/rgbmocap-cli.sh gnm-head \
  --project /path/to/projects/demo \
  --person 1 \
  --mode fit \
  --fit-steps 400 \
  --accelerator gpu \
  --export-livelink-csv /path/to/person1_livelink.csv
```

Use `--to-project <DIR>` to bridge standalone video output into a specific target project directory, `--output-dir <DIR>` to override the output folder (default `<project>/gnm_out` or `projects/gnm_<stem>_<ts>`), and `--overwrite` to replace an existing `gnm_face.npz`.

## Main GUI Usage (`Track Face > Face Engine`)

1. Open a video or project in `./scripts/run/rgbmocap.sh`.
2. Under **Track Face**, select **Face Engine**:
   - `MediaPipe (Fast, CPU)` (upstream default)
   - `GNM Head — Fast (GMR + OpenXR)`
   - `GNM Head — Quality (JAX Fit)`
3. MediaPipe-specific toggles (`Sensitive Detection`, `Jaw from Lips`) are automatically hidden when a GNM engine is selected; **Steady Blinks** remains available.
4. Readiness status is displayed directly below the selector. Check **Track Face** (or run reconstruction with it checked) to execute the `gnm_face_track` stage inside `runtime_gnm/` via `gnm_worker_boot.py`.

The bridged face data integrates seamlessly with the 3D preview overlay, **Set Neutral / Reset**, and character/Live Link face export.

## Blender `.blend` Export

Passing `--export-blend OUT.blend` runs headless Blender (`mocap/gnm_blender.py`, auto-locating `runtime_character/blender`, `$RGB_MOCAP_BLENDER`, or `blender` on `PATH`) to import the animated GNM Head vertex sequence as Shape Keys (preserving UDIM UVs when present) under the `GNM_Head` collection.

## Google Colab Single-File Cache (`scripts/cloud/colab_deploy.sh`)

GNM Head is cached as an isolated single archive (`rt_gnm_<hash8>.tar.zst` and `weights_gnm.tar`, outside `WEIGHT_PACK_KEYS`):

```bash
bash scripts/cloud/colab_deploy.sh --algo gnm --drive-root /content/drive/MyDrive/RGBMocap --dry-run
bash scripts/cloud/colab_deploy.sh --algo gnm --drive-root /content/drive/MyDrive/RGBMocap
```
