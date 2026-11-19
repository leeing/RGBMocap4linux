# SAM-Body4D (Optional Linux Integration)

[SAM-Body4D](https://github.com/gaomingqi/sam-body4d) is a training-free 4D human mesh recovery pipeline combining **SAM 3** video tracking, optional **Diffusion-VAS** + **Depth-Anything V2** occlusion recovery, **MoGe-2** FoV estimation, and **SAM 3D Body** (MHR mesh recovery).

## Isolated Runtime Setup

SAM-Body4D uses its own isolated Python 3.12 CUDA 12.8 environment in `runtime_sambody4d/` and upstream checkout in `third_party/sam-body4d/` (both gitignored) so it never disturbs RGB MoCap's pinned core runtimes.

```bash
./setup_sambody4d.sh
```

Useful flags:
- `./setup_sambody4d.sh --checkpoints-only`: skip venv/package build and only download/check checkpoints.
- `./setup_sambody4d.sh --skip-occlusion-ckpts`: skip Diffusion-VAS and Depth-Anything V2 weights when running without occlusion recovery.
- `./setup_sambody4d.sh --ckpt-root /path/to/models/sambody4d`: override checkpoint directory (defaults to `$RGB_MOCAP_DATA/models/sambody4d`).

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
   ./setup_sambody4d.sh --checkpoints-only
   ```

## RTX 3090 (24 GB VRAM) Recommendations

Upstream defaults (`batch_size: 64`, `completion.enable: true`) target an 80 GB H800. This integration defaults to:
- `batch_size: 16` (configurable via `--batch-size`)
- `completion.enable: false` (enable per run with `--occlusion-recovery` only when severe occlusions occur)

## Headless CLI Usage

Check runtime and checkpoint readiness:
```bash
./rgbmocap-cli.sh doctor
./rgbmocap-cli.sh sambody4d --status
```

Run headless 4D mesh recovery (with optional trim and headless Blender 4.5 `.blend` sequence export):
```bash
./rgbmocap-cli.sh sambody4d \
  --video /path/to/video.mp4 \
  --start 0.0 --end 3.0 \
  --batch-size 16 \
  --export-blend /path/to/output_4d.blend
```

You can also invoke via `run --model sambody4d`:
```bash
./rgbmocap-cli.sh run --model sambody4d --video /path/to/video.mp4 --start 0.0 --end 3.0 --export-blend /path/to/output_4d.blend
```

Outputs include:
- `4d_*.mp4`: rendered 4D mesh overlay video
- `mesh_4d_individual/<person_id>/*.ply`: per-frame 3D meshes
- `focal_4d_individual/<person_id>/*.json`: per-frame focal length & camera translation
- `sambody4d_summary.json`: run metadata
- Optional `.blend`: animated Blender 4.5 scene importing each person's `.ply` sequence

## Gradio Web UI

Launch the interactive Gradio UI bound to `0.0.0.0:7860`:
```bash
./rgbmocap-sambody4d-gradio.sh
```
Then open `http://<host-ip>:7860` in your browser.
