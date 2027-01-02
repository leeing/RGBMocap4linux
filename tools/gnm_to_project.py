#!/usr/bin/env python3
"""Bridge Google GNM Head outputs (gnm_face.npz) into an RGB MoCap project."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any
from uuid import uuid4

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.face_data import (
    CAPTURE_OPTIONS,
    CHANNELS,
    FILE as FACE_FILE,
    POINTS,
    capture_inputs,
    face_options,
    fingerprint,
    saved_options,
    write as write_face_archive,
)
from mocap.gnm_openxr_arkit import write_gnm_livelink_csv

_EXPECTED_VERTS = {"smplx": 10475, "smplh": 6890, "soma": 18056}


def _resolve_binding_type(project_dir: Path, info: dict[str, Any], body_model: str | None) -> tuple[str, str | None]:
    model = info.get("pipeline", {}).get("model")
    resolved_body = body_model
    if resolved_body is None and model == "flowhmr":
        settings = project_dir / "flow_soma" / "settings.json"
        if settings.is_file():
            try:
                resolved_body = json.loads(settings.read_text(encoding="utf-8")).get("body_model")
            except (OSError, ValueError):
                resolved_body = None
    if model == "gemx" or (model == "flowhmr" and resolved_body == "soma_x"):
        return "soma", resolved_body
    if model == "flowhmr":
        return "smplh", resolved_body
    return "smplx", resolved_body


def _build_surface_binding(
    info: dict[str, Any],
    binding_type: str,
    body_model: str | None,
) -> tuple[np.ndarray, np.ndarray, bool]:
    expected_verts = _EXPECTED_VERTS[binding_type]
    try:
        from mocap.face_runtime import cached_canonical
        from mocap.face_surface import read_canonical, surface_binding

        canonical = read_canonical(cached_canonical())
        name, indices, weights = surface_binding(info, canonical, body_model=body_model)
        idx_arr = np.asarray(indices, dtype=np.int32)
        w_arr = np.asarray(weights, dtype=np.float32)
        if (
            name == binding_type
            and idx_arr.shape == (len(POINTS), 3)
            and w_arr.shape == (len(POINTS), 3)
            and int(idx_arr.min()) >= 0
            and int(idx_arr.max()) < expected_verts
        ):
            return idx_arr, w_arr, False
    except Exception:
        pass

    indices = np.zeros((len(POINTS), 3), dtype=np.int32)
    weights = np.tile(np.array([1.0, 0.0, 0.0], dtype=np.float32), (len(POINTS), 1))
    return indices, weights, True


def _copy_atomic(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def bridge_gnm_to_project(
    gnm_face_npz: str | Path,
    project_dir: str | Path,
    *,
    body_model: str | None = None,
    options: dict[str, Any] | None = None,
    write_sidecars: bool = True,
) -> dict[str, Any]:
    """Write GNM Head predictions into project_dir/face_capture.npz plus optional sidecars."""
    src_npz = Path(gnm_face_npz).expanduser().resolve()
    project = Path(project_dir).expanduser().resolve()
    if not src_npz.is_file():
        raise FileNotFoundError(f"GNM face archive not found: {src_npz}")

    with np.load(src_npz, allow_pickle=False) as z:
        ids = np.asarray(z["ids"], dtype=np.int32)
        valid = np.asarray(z["valid"], dtype=bool)
        arkit52 = np.asarray(z["arkit52"], dtype=np.float32)
        livelink_rotations = (
            np.asarray(z["livelink_rotations"], dtype=np.float32)
            if "livelink_rotations" in z
            else np.zeros((len(ids), valid.shape[1], 9), dtype=np.float32)
        )
        mode_raw = str(z["mode"]) if "mode" in z else "fast"
        if "arkit_names" in z:
            arkit_names = [str(n) for n in z["arkit_names"].tolist()]
            if arkit_names != CHANNELS:
                remap = [arkit_names.index(name) for name in CHANNELS]
                arkit52 = arkit52[..., remap]

    media, info, tracks = capture_inputs(project)
    expected_frames = int(info["frames"])
    fps = float(info["fps"])
    num_people = len(ids)

    if ids.ndim != 1 or len(set(ids.tolist())) != num_people:
        raise ValueError(f"Invalid or duplicate person IDs in {src_npz}: {ids.tolist()}")
    if valid.shape != (num_people, expected_frames):
        raise ValueError(
            f"GNM frame count mismatch: valid has shape {valid.shape}, expected ({num_people}, {expected_frames})."
        )
    if arkit52.shape != (num_people, expected_frames, len(CHANNELS)):
        raise ValueError(
            f"GNM arkit52 shape mismatch: got {arkit52.shape}, expected ({num_people}, {expected_frames}, {len(CHANNELS)})."
        )
    if livelink_rotations.shape != (num_people, expected_frames, 9):
        raise ValueError(
            f"GNM livelink_rotations shape mismatch: got {livelink_rotations.shape}, expected ({num_people}, {expected_frames}, 9)."
        )

    chosen = saved_options(project, info) if options is None else face_options(options)
    identity = fingerprint(project, media, info, tracks, options=chosen)
    binding_type, resolved_body = _resolve_binding_type(project, info, body_model)
    indices, weights, used_fallback_binding = _build_surface_binding(info, binding_type, resolved_body)
    offsets = np.zeros((num_people, expected_frames, len(POINTS), 2), dtype=np.float32)
    arkit_clipped = np.clip(arkit52, 0.0, 1.0).astype(np.float32, copy=False)
    backend_tag = f"gnm_{mode_raw}" if not mode_raw.startswith("gnm_") else mode_raw

    write_face_archive(
        project,
        identity=identity,
        ids=ids,
        channels=np.asarray(CHANNELS),
        valid=valid,
        values=arkit_clipped,
        offsets=offsets,
        indices=indices,
        weights=weights,
        binding_type=binding_type,
        capture_options=np.asarray([key for key in CAPTURE_OPTIONS if chosen[key]], dtype=str),
        face_backend=np.asarray(backend_tag),
    )

    sidecar_csvs: list[str] = []
    copied_gnm_npz: str | None = None
    if write_sidecars:
        dst_npz = project / "gnm_face.npz"
        _copy_atomic(src_npz, dst_npz)
        copied_gnm_npz = str(dst_npz)
        for slot, pid in enumerate(ids.tolist()):
            csv_path = project / f"gnm_face_person_{int(pid)}_livelink.csv"
            write_gnm_livelink_csv(
                csv_path,
                arkit_clipped[slot],
                livelink_rotations[slot],
                valid[slot],
                fps=fps,
            )
            sidecar_csvs.append(str(csv_path))

    return {
        "ok": True,
        "project": str(project),
        "face_capture": str(project / FACE_FILE),
        "gnm_face_npz": copied_gnm_npz or str(src_npz),
        "sidecar_csvs": sidecar_csvs,
        "ids": [int(i) for i in ids.tolist()],
        "frames": expected_frames,
        "binding_type": binding_type,
        "fallback_binding": used_fallback_binding,
        "face_backend": backend_tag,
        "valid_counts": {str(int(pid)): int(valid[i].sum()) for i, pid in enumerate(ids.tolist())},
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Bridge GNM Head gnm_face.npz into an RGB MoCap project.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-dir", type=Path, help="Directory containing gnm_face.npz.")
    src.add_argument("--gnm-npz", type=Path, help="Path to gnm_face.npz.")
    ap.add_argument("--project", type=Path, required=True, help="Target RGB MoCap project directory.")
    ap.add_argument("--body-model", choices=("smplh", "soma_x"), default=None)
    ap.add_argument("--no-sidecars", action="store_true", help="Do not copy gnm_face.npz or write Live Link CSVs.")
    ap.add_argument("--json", action="store_true", help="Print JSON result.")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    npz_path = args.gnm_npz if args.gnm_npz is not None else (args.from_dir / "gnm_face.npz")
    result = bridge_gnm_to_project(
        npz_path,
        args.project,
        body_model=args.body_model,
        write_sidecars=not args.no_sidecars,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[OK] Bridged GNM Head ({result['face_backend']}) -> {result['face_capture']} "
            f"(binding={result['binding_type']}, fallback={result['fallback_binding']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
