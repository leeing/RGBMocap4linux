"""Headless SAM-Body4D 4D human mesh recovery pipeline and Blender sequence exporter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from .paths import ROOT
from .sambody4d_runtime import (
    DEFAULT_BATCH_SIZE,
    checkpoint_root,
    command,
    configuration,
    format_missing_gated_instructions,
    ready_checkpoints,
    write_body4d_config,
)


def _runtime_env(engine_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.setdefault("PYOPENGL_PLATFORM", "egl")
    if Path("/dev/dxg").exists() and Path("/usr/lib/wsl/lib").is_dir():
        ld_parts = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
        if "/usr/lib/wsl/lib" not in ld_parts:
            env["LD_LIBRARY_PATH"] = ":".join(["/usr/lib/wsl/lib", *ld_parts])
    py_parts = [
        str(engine_path),
        str(engine_path / "models" / "sam_3d_body"),
        str(engine_path / "models" / "diffusion_vas"),
    ]
    existing_pp = [p for p in env.get("PYTHONPATH", "").split(":") if p]
    for p in existing_pp:
        if p not in py_parts:
            py_parts.append(p)
    env["PYTHONPATH"] = ":".join(py_parts)
    return env


def _probe_fps(video_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 30.0
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=r_frame_rate",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
        raw = proc.stdout.strip()
        if "/" in raw:
            num, den = raw.split("/", 1)
            val = float(num) / max(float(den), 1e-6)
            return val if val > 0 else 30.0
        if raw:
            val = float(raw)
            return val if val > 0 else 30.0
    except Exception:
        pass
    return 30.0


def _trim_video(video_path: Path, out_path: Path, start: float, end: float | None) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to trim video before running SAM-Body4D.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-ss", f"{max(0.0, float(start)):.3f}", "-i", str(video_path)]
    if end is not None:
        dur = float(end) - max(0.0, float(start))
        if dur <= 0:
            raise ValueError(f"Invalid trim window: start={start}, end={end}")
        cmd.extend(["-t", f"{dur:.3f}"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "16", "-an", str(out_path)])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"ffmpeg trim failed (exit {proc.returncode}): {proc.stderr[-500:]}")
    return out_path


def _find_blender(blender_bin: str | Path | None = None, root: Path = ROOT) -> Path | None:
    candidates: list[Path] = []
    if blender_bin:
        candidates.append(Path(blender_bin).expanduser())
    env_bl = os.environ.get("RGB_MOCAP_BLENDER")
    if env_bl:
        candidates.append(Path(env_bl).expanduser())
    candidates.append(Path(root) / "runtime_character" / "blender")
    data_env = os.environ.get("RGB_MOCAP_DATA")
    if data_env:
        candidates.append(Path(data_env).expanduser() / "runtime_character" / "blender")
    candidates.append(Path("/root/RGBMocap4linux/runtime_character/blender"))
    which_bl = shutil.which("blender")
    if which_bl:
        candidates.append(Path(which_bl))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    return None


_BLENDER_IMPORT_SCRIPT = r"""
import json
import os
import sys
from pathlib import Path
import bpy

argv = sys.argv
sep = argv.index("--")
payload = json.loads(Path(argv[sep + 1]).read_text(encoding="utf-8"))

mesh_root = Path(payload["mesh_root"])
out_blend = Path(payload["out_blend"])
fps = float(payload.get("fps", 30.0))

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.fps = max(1, int(round(fps)))

person_dirs = sorted([p for p in mesh_root.iterdir() if p.is_dir()], key=lambda p: p.name)
max_frame = 1

for pdir in person_dirs:
    ply_files = sorted(pdir.glob("*.ply"))
    if not ply_files:
        continue
    coll = bpy.data.collections.new(f"SAMBody4D_Person_{pdir.name}")
    scene.collection.children.link(coll)
    base_obj = None
    use_shape_keys = True
    frame_objs = []

    for frame_idx, ply_path in enumerate(ply_files, start=1):
        try:
            bpy.ops.wm.ply_import(filepath=str(ply_path))
        except RuntimeError:
            continue
        obj = bpy.context.active_object
        if obj is None or len(obj.data.vertices) == 0:
            if obj is not None:
                mesh_data = obj.data
                bpy.data.objects.remove(obj, do_unlink=True)
                bpy.data.meshes.remove(mesh_data, do_unlink=True)
            continue
        max_frame = max(max_frame, frame_idx)
        if base_obj is None:
            base_obj = obj
            base_obj.name = f"Person_{pdir.name}_4D"
            for c in list(base_obj.users_collection):
                c.objects.unlink(base_obj)
            coll.objects.link(base_obj)
            base_obj.shape_key_add(name="Basis", from_mix=False)
            sk = base_obj.shape_key_add(name=f"f_{frame_idx:05d}", from_mix=False)
            sk.value = 1.0
            sk.keyframe_insert(data_path="value", frame=frame_idx)
            if frame_idx > 1:
                sk.value = 0.0
                sk.keyframe_insert(data_path="value", frame=frame_idx - 1)
            sk.value = 0.0
            sk.keyframe_insert(data_path="value", frame=frame_idx + 1)
            frame_objs.append((frame_idx, base_obj))
            continue

        if use_shape_keys and len(obj.data.vertices) == len(base_obj.data.vertices):
            sk = base_obj.shape_key_add(name=f"f_{frame_idx:05d}", from_mix=False)
            coords = [0.0] * (len(obj.data.vertices) * 3)
            obj.data.vertices.foreach_get("co", coords)
            sk.data.foreach_set("co", coords)
            sk.value = 0.0
            sk.keyframe_insert(data_path="value", frame=frame_idx - 1)
            sk.value = 1.0
            sk.keyframe_insert(data_path="value", frame=frame_idx)
            sk.value = 0.0
            sk.keyframe_insert(data_path="value", frame=frame_idx + 1)
            mesh_data = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh_data, do_unlink=True)
        else:
            use_shape_keys = False
            obj.name = f"Person_{pdir.name}_f{frame_idx:05d}"
            for c in list(obj.users_collection):
                c.objects.unlink(obj)
            coll.objects.link(obj)
            obj.hide_viewport = True
            obj.hide_render = True
            obj.keyframe_insert(data_path="hide_viewport", frame=max(1, frame_idx - 1))
            obj.keyframe_insert(data_path="hide_render", frame=max(1, frame_idx - 1))
            obj.hide_viewport = False
            obj.hide_render = False
            obj.keyframe_insert(data_path="hide_viewport", frame=frame_idx)
            obj.keyframe_insert(data_path="hide_render", frame=frame_idx)
            obj.hide_viewport = True
            obj.hide_render = True
            obj.keyframe_insert(data_path="hide_viewport", frame=frame_idx + 1)
            obj.keyframe_insert(data_path="hide_render", frame=frame_idx + 1)

scene.frame_start = 1
scene.frame_end = max_frame
out_blend.parent.mkdir(parents=True, exist_ok=True)
bpy.ops.wm.save_as_mainfile(filepath=str(out_blend))
print(f"Saved Blender 4D mesh sequence ({max_frame} frames, {len(person_dirs)} person(s)): {out_blend}")
"""


def export_meshes_to_blend(
    mesh_root: Path,
    out_blend: Path,
    *,
    fps: float = 30.0,
    blender_bin: str | Path | None = None,
    root: Path = ROOT,
) -> Path:
    blender = _find_blender(blender_bin=blender_bin, root=root)
    if blender is None:
        raise RuntimeError(
            "Headless Blender binary not found (checked runtime_character/blender and PATH)."
        )
    if not mesh_root.is_dir():
        raise FileNotFoundError(f"SAM-Body4D mesh directory not found: {mesh_root}")

    script_path = out_blend.parent / ".sambody4d_blender_import.py"
    payload_path = out_blend.parent / ".sambody4d_blender_payload.json"
    out_blend.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(_BLENDER_IMPORT_SCRIPT, encoding="utf-8")
    payload_path.write_text(
        json.dumps({"mesh_root": str(mesh_root), "out_blend": str(out_blend), "fps": fps}, indent=2),
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            [str(blender), "--background", "--factory-startup", "--python", str(script_path), "--", str(payload_path)],
            capture_output=True,
            text=True,
            timeout=600.0,
        )
        if proc.returncode != 0 or not out_blend.is_file():
            raise RuntimeError(
                f"Headless Blender export failed (exit {proc.returncode}):\n{proc.stderr[-800:] or proc.stdout[-800:]}"
            )
    finally:
        script_path.unlink(missing_ok=True)
        payload_path.unlink(missing_ok=True)
    return out_blend


_RUNNER_SCRIPT = r"""
import argparse
import json
import os
import sys
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--engine", required=True)
ap.add_argument("--config", required=True)
ap.add_argument("--video", required=True)
ap.add_argument("--output-dir", required=True)
args = ap.parse_args()

engine = Path(args.engine).resolve()
for _p in (str(engine), str(engine / "models" / "sam_3d_body"), str(engine / "models" / "diffusion_vas")):
    if _p not in sys.path:
        sys.path.append(_p)
os.chdir(str(engine))

import cv2
import numpy as np
import torch
from PIL import Image
from scripts.offline_app import OfflineApp, read_frame_at

predictor = OfflineApp(config_path=args.config)
predictor.OUTPUT_DIR = str(Path(args.output_dir).resolve())
os.makedirs(predictor.OUTPUT_DIR, exist_ok=True)

video_path = str(Path(args.video).resolve())
cap = cv2.VideoCapture(video_path)
fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
cap.release()
if width <= 0 or height <= 0:
    raise RuntimeError(f"Failed to read video dimensions from {video_path}")

predictor.RUNTIME["video_fps"] = fps
starting_frame_idx = 0
outputs = []
for f_idx in range(max(1, total_frames)):
    frame_img = read_frame_at(video_path, f_idx)
    if frame_img is None:
        break
    outputs = predictor.sam3_3d_body_model.process_one_image(np.array(frame_img), bbox_thr=0.6)
    if len(outputs) > 0:
        starting_frame_idx = f_idx
        break

if not outputs:
    raise RuntimeError(f"No humans detected in {video_path} (bbox_thr=0.6).")

inference_state = predictor.predictor.init_state(video_path=video_path)
predictor.predictor.clear_all_points_in_video(inference_state)
predictor.RUNTIME["inference_state"] = inference_state
predictor.RUNTIME["out_obj_ids"] = []

for obj_id, output in enumerate(outputs):
    xmin, ymin, xmax, ymax = output["bbox"]
    rel_box = np.array([[xmin / width, ymin / height, xmax / width, ymax / height]], dtype=np.float32)
    _, predictor.RUNTIME["out_obj_ids"], _, _ = predictor.predictor.add_new_points_or_box(
        inference_state=predictor.RUNTIME["inference_state"],
        frame_idx=starting_frame_idx,
        obj_id=obj_id + 1,
        box=rel_box,
    )

predictor.on_mask_generation(start_frame_idx=0)
# Prune leading frames with empty masks so frame 0 of 4D generation never has a
# zero-area bbox that would poison mhr_shape_scale_dict with NaNs.
_img_dir = Path(predictor.OUTPUT_DIR) / "images"
_msk_dir = Path(predictor.OUTPUT_DIR) / "masks"
for _msk_path in sorted(_msk_dir.glob("*.png")):
    if np.array(Image.open(_msk_path).convert("P")).max() == 0:
        _msk_path.unlink(missing_ok=True)
        (_img_dir / f"{_msk_path.stem}.jpg").unlink(missing_ok=True)
    else:
        break
with torch.autocast("cuda", enabled=False):
    predictor.on_4d_generation()

print(json.dumps({
    "output_dir": predictor.OUTPUT_DIR,
    "detected_people": len(outputs),
    "starting_frame_idx": starting_frame_idx,
    "fps": fps,
}))
"""


def run_sambody4d(
    video: str | Path,
    *,
    output_dir: str | Path | None = None,
    start: float = 0.0,
    end: float | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    occlusion_recovery: bool = False,
    ckpt_root: str | Path | None = None,
    export_blend: str | Path | None = None,
    blender_bin: str | Path | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    started = time.monotonic()
    video_path = Path(video).expanduser().resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Input video not found: {video_path}")

    cfg = configuration(root)
    engine_path = Path(cfg["engine"]).resolve()
    resolved_ckpt = checkpoint_root(root=root, ckpt_root=ckpt_root or cfg.get("ckpt_root"))
    ckpts = ready_checkpoints(resolved_ckpt, root=root, include_occlusion=occlusion_recovery)
    if not ckpts["required_ready"]:
        if ckpts["gated_missing"]:
            raise RuntimeError(format_missing_gated_instructions(resolved_ckpt, ckpts["gated_missing"]))
        raise RuntimeError(
            "Missing required SAM-Body4D public checkpoints: "
            + ", ".join(ckpts["required_missing"])
            + f". Run './setup_sambody4d.sh --checkpoints-only --ckpt-root {resolved_ckpt}'."
        )

    if output_dir is None:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_dir = (Path(os.environ.get("RGB_MOCAP_DATA", str(root))).resolve() / "projects" / f"sambody4d_{video_path.stem}_{stamp}")
    else:
        out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    run_video = video_path
    if start > 0.0 or end is not None:
        run_video = _trim_video(video_path, out_dir / "input_trimmed.mp4", start=start, end=end)
    elif video_path.suffix.lower() != ".mp4":
        run_video = _trim_video(video_path, out_dir / "input_converted.mp4", start=0.0, end=None)

    run_cfg = write_body4d_config(
        out_dir / "body4d_run.yaml",
        resolved_ckpt,
        out_dir,
        batch_size=batch_size,
        occlusion_recovery=occlusion_recovery,
    )
    runner_file = out_dir / ".sambody4d_run.py"
    runner_file.write_text(_RUNNER_SCRIPT, encoding="utf-8")

    cmd = command(
        [
            runner_file,
            "--engine",
            engine_path,
            "--config",
            run_cfg,
            "--video",
            run_video,
            "--output-dir",
            out_dir,
        ],
        root=root,
    )
    try:
        proc = subprocess.run(cmd, env=_runtime_env(engine_path), cwd=str(engine_path))
        if proc.returncode != 0:
            raise RuntimeError(f"SAM-Body4D inference failed with exit code {proc.returncode}.")
    finally:
        runner_file.unlink(missing_ok=True)

    overlay_videos = sorted(str(p) for p in out_dir.glob("4d_*.mp4"))
    mesh_root = out_dir / "mesh_4d_individual"
    mesh_files = sorted(str(p) for p in mesh_root.rglob("*.ply")) if mesh_root.is_dir() else []
    fps = _probe_fps(run_video)

    blend_out: Path | None = None
    if export_blend is not None:
        if not mesh_files:
            raise RuntimeError(f"No .ply meshes were generated under {mesh_root}; cannot export Blender scene.")
        blend_out = export_meshes_to_blend(
            mesh_root,
            Path(export_blend).expanduser().resolve(),
            fps=fps,
            blender_bin=blender_bin,
            root=root,
        )

    summary = {
        "ok": True,
        "video": str(video_path),
        "run_video": str(run_video),
        "output_dir": str(out_dir),
        "ckpt_root": str(resolved_ckpt),
        "batch_size": int(batch_size),
        "occlusion_recovery": bool(occlusion_recovery),
        "overlay_videos": overlay_videos,
        "mesh_root": str(mesh_root),
        "mesh_count": len(mesh_files),
        "blend_path": str(blend_out) if blend_out else None,
        "elapsed_sec": round(time.monotonic() - started, 2),
    }
    (out_dir / "sambody4d_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
