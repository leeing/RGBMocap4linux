"""GUI worker entry executed inside runtime_gnm for stage 'gnm_face_track'."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
import traceback
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.worker_progress import emit as default_emit


def _extract_boxes_data(
    project: Path,
    requested: set[int],
) -> tuple[Path, dict[str, Any] | None]:
    import numpy as np

    from mocap.face_data import capture_inputs

    media, info, tracks = capture_inputs(project)
    wanted = [key for key in tracks if not requested or key in requested]
    if not wanted:
        raise ValueError("Check a person in the People list to track their face.")

    count = int(info["frames"])
    boxes_list = []
    obs_list = []
    ids_list = []
    has_any_boxed = False

    for actor in sorted(wanted):
        source = tracks[actor]
        if isinstance(source, Path):
            with np.load(source, allow_pickle=False) as track:
                b_arr = np.asarray(track["boxes"], dtype=np.float32)
                o_arr = np.asarray(track["observed"], dtype=bool)
            if b_arr.shape != (count, 4) or o_arr.shape != (count,):
                raise ValueError(f"Person {actor} tracking has a different frame count.")
            boxes_list.append(b_arr)
            obs_list.append(o_arr)
            ids_list.append(int(actor))
            has_any_boxed = True
        elif isinstance(source, tuple) and source:
            from mocap.face_tracks import read_projected

            b_arr, o_arr = read_projected(source, info)
            if b_arr.shape != (count, 4) or o_arr.shape != (count,):
                raise ValueError(f"Person {actor} projected tracking has a different frame count.")
            boxes_list.append(np.asarray(b_arr, dtype=np.float32))
            obs_list.append(np.asarray(o_arr, dtype=bool))
            ids_list.append(int(actor))
            has_any_boxed = True
        else:
            boxes_list.append(np.zeros((count, 4), dtype=np.float32))
            obs_list.append(np.zeros((count,), dtype=bool))
            ids_list.append(int(actor))

    if not has_any_boxed:
        return media, None
    return media, {
        "ids": np.asarray(ids_list, dtype=np.int32),
        "boxes": np.stack(boxes_list, axis=0),
        "observed": np.stack(obs_list, axis=0),
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="GNM Head GUI face tracking worker.")
    ap.add_argument("--project", type=Path, required=True)
    ap.add_argument("--person", type=int, action="append", default=[])
    ap.add_argument("--mode", choices=("fast", "fit"), default="fast")
    ap.add_argument("--landmark-preset", choices=("edge_xxs", "vit_large"), default="edge_xxs")
    ap.add_argument("--accelerator", choices=("cpu", "gpu"), default="cpu")
    ap.add_argument("--fit-steps", type=int, default=400)
    ap.add_argument("--face-options", type=json.loads, default=None, help="Track Face options as JSON; saved after success.")
    ap.add_argument("--body-model", choices=("smplh", "soma_x"), default=None)
    ap.add_argument("--ckpt-root", type=Path, default=None)
    return ap


def main(argv: list[str] | None = None, emit_fn: Any = None) -> int:
    emit = default_emit if emit_fn is None else emit_fn
    args = build_parser().parse_args(argv)
    began = time.monotonic()
    try:
        from mocap.face_data import save_options
        from mocap.gnm_runner import run_inference
        from mocap.gnm_runtime import checkpoint_root, configuration, ready_checkpoints
        from tools.gnm_to_project import bridge_gnm_to_project

        project = args.project.resolve()
        cfg = configuration(ROOT)
        ckpt_dir = checkpoint_root(root=ROOT, ckpt_root=args.ckpt_root or cfg.get("ckpt_root"))
        need_large = args.landmark_preset == "vit_large"
        ckpts = ready_checkpoints(ckpt_dir, root=ROOT, include_optional=need_large)
        if not ckpts["required_ready"]:
            raise RuntimeError(
                "Missing GNM Head checkpoints: "
                + ", ".join(ckpts["required_missing"])
                + ". Run './setup_gnm.sh --checkpoints-only"
                + (" --with-glr-large" if need_large else "")
                + f" --ckpt-root {ckpt_dir}'."
            )

        requested = set(args.person)
        media, boxes_data = _extract_boxes_data(project, requested)
        out_dir = project / "gnm_out"
        summary = run_inference(
            media,
            ckpt_root=ckpt_dir,
            output_dir=out_dir,
            mode=args.mode,
            landmark_preset=args.landmark_preset,
            accelerator=args.accelerator,
            fit_steps=args.fit_steps,
            boxes_data=boxes_data,
            emit=emit,
        )
        bridge = bridge_gnm_to_project(
            summary["gnm_face_npz"],
            project,
            body_model=args.body_model,
            options=args.face_options,
            write_sidecars=True,
        )
        if args.face_options is not None:
            save_options(project, args.face_options)
        for pid, count in bridge.get("valid_counts", {}).items():
            emit("info", message=f"GNM Head ({args.mode}) Person {pid}: {count}/{bridge['frames']} frames detected.")
    except Exception as exc:
        traceback.print_exc()
        emit("failed", stage="gnm_face_track", message=str(exc))
        return 1

    emit("face_ready", project=str(args.project), count=len(bridge.get("ids", [])))
    emit(
        "complete",
        stage="gnm_face_track",
        output=str(args.project),
        elapsed=time.monotonic() - began,
        cached=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
