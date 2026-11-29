"""Isolated-runtime worker entrypoint for headless SAM-Body4D inference."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

_SELF_DIR = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if p != _SELF_DIR]
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

from mocap.sambody4d_schema import ParamsRecorder


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run SAM-Body4D inside the isolated runtime.")
    ap.add_argument("--engine", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--video", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--params-dir", required=True)
    args = ap.parse_args(argv)

    engine = Path(args.engine).resolve()
    for path_str in (
        str(engine),
        str(engine / "models" / "sam_3d_body"),
        str(engine / "models" / "diffusion_vas"),
    ):
        if path_str not in sys.path:
            sys.path.append(path_str)
    os.chdir(str(engine))

    import cv2
    import numpy as np
    import torch
    from PIL import Image
    import scripts.offline_app as offline_app

    print("[sambody4d] stage=init", flush=True)
    predictor = offline_app.OfflineApp(config_path=args.config)
    stray_dir = predictor.OUTPUT_DIR
    out_dir = Path(args.output_dir).resolve()
    predictor.OUTPUT_DIR = str(out_dir)
    os.makedirs(predictor.OUTPUT_DIR, exist_ok=True)
    if stray_dir and Path(stray_dir).resolve() != out_dir:
        try:
            os.rmdir(stray_dir)
        except OSError:
            pass

    video_path = str(Path(args.video).resolve())
    cap = cv2.VideoCapture(video_path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Failed to read video dimensions from {video_path}")

    print(f"[sambody4d] stage=detect frames={total_frames} fps={fps:.3f}", flush=True)
    predictor.RUNTIME["video_fps"] = fps
    starting_frame_idx = 0
    outputs = []
    for f_idx in range(max(1, total_frames)):
        frame_img = offline_app.read_frame_at(video_path, f_idx)
        if frame_img is None:
            break
        outputs = predictor.sam3_3d_body_model.process_one_image(np.array(frame_img), bbox_thr=0.6)
        if len(outputs) > 0:
            starting_frame_idx = f_idx
            break

    if not outputs:
        raise RuntimeError(f"No humans detected in {video_path} (bbox_thr=0.6).")

    print(
        f"[sambody4d] stage=track detected_people={len(outputs)} start_frame={starting_frame_idx}",
        flush=True,
    )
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
    img_dir = Path(predictor.OUTPUT_DIR) / "images"
    msk_dir = Path(predictor.OUTPUT_DIR) / "masks"
    for msk_path in sorted(msk_dir.glob("*.png")):
        if np.array(Image.open(msk_path).convert("P")).max() == 0:
            msk_path.unlink(missing_ok=True)
            (img_dir / f"{msk_path.stem}.jpg").unlink(missing_ok=True)
        else:
            break

    print("[sambody4d] stage=generate", flush=True)
    recorder = ParamsRecorder()
    original_save_mesh_results = offline_app.save_mesh_results

    def wrapped_save_mesh_results(
        outputs,
        faces,
        save_dir,
        focal_dir,
        image_path,
        id_current,
    ):
        original_save_mesh_results(
            outputs=outputs,
            faces=faces,
            save_dir=save_dir,
            focal_dir=focal_dir,
            image_path=image_path,
            id_current=id_current,
        )
        if outputs is None:
            return
        frame_stem = Path(image_path).stem
        for pid, person in enumerate(outputs):
            if id_current is None or pid >= len(id_current):
                raise RuntimeError(f"Missing track id for pid={pid} on frame {frame_stem}: id_current={id_current!r}")
            raw_tid = id_current[pid]
            if isinstance(raw_tid, bool) or isinstance(raw_tid, (list, tuple, dict)) or raw_tid is None:
                raise RuntimeError(f"Unexpected non-integer track id {raw_tid!r} for pid={pid} on frame {frame_stem}")
            try:
                tid = int(raw_tid)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"Unexpected track id {raw_tid!r} for pid={pid} on frame {frame_stem}"
                ) from exc
            recorder.add(frame_stem, pid + 1, tid, person)

    offline_app.save_mesh_results = wrapped_save_mesh_results
    try:
        with torch.autocast("cuda", enabled=False):
            predictor.on_4d_generation()
    finally:
        offline_app.save_mesh_results = original_save_mesh_results

    print("[sambody4d] stage=params", flush=True)
    tracks = recorder.save(Path(args.params_dir).resolve())

    print(
        json.dumps(
            {
                "output_dir": predictor.OUTPUT_DIR,
                "detected_people": len(outputs),
                "starting_frame_idx": starting_frame_idx,
                "fps": fps,
                "tracks": tracks,
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
