#!/usr/bin/env python3
"""Convert SAM-Body4D SMPL export (.npz) into a standard RGB MoCap workspace.

Produces a GVHMR-compatible workspace at ``output_project`` with:
- ``project.json`` (workspace manifest v2)
- ``gvhmr/project.json`` (take manifest v1)
- ``gvhmr/hmr4d_results.pt`` (SMPL-X global/incam params + static_conf_logits)
- ``gvhmr/initial_sources.json`` (exact ``[st_size, st_mtime_ns]`` stamp)
- optional ``input.mp4`` and ``gvhmr/input.mp4`` linked or copied from source
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.project_workspace import VERSION as WORKSPACE_VERSION
from mocap.storage import atomic_json

# [L_Ankle(7), L_Foot(10), R_Ankle(8), R_Foot(11), L_Wrist(20), R_Wrist(21)]
CONTACT_JOINT_INDICES: tuple[int, ...] = (7, 10, 8, 11, 20, 21)
DEFAULT_FPS = 30.0
LOGIT_CLIP = 12.0

_TRACK_SMPL_RE = re.compile(r"^track_(\d+)_smpl\.npz$")
_TRACK_GENERIC_RE = re.compile(r"^track_(\d+)\.npz$")
_VIDEO_MANIFEST_NAMES = ("sambody4d_summary.json", "summary.json", "manifest.json")
_VIDEO_MANIFEST_KEYS = ("video", "run_video", "input_video", "source_video")

_SUBPROCESS_SAVE_SCRIPT = r"""
import os
import sys
import numpy as np
import torch

npz_path, out_path = sys.argv[1], sys.argv[2]
with np.load(npz_path, allow_pickle=False) as data:
    def tensor(key):
        return torch.from_numpy(np.ascontiguousarray(data[key]))

    global_keys = (
        "global_orient",
        "body_pose",
        "transl",
        "betas",
        "left_hand_pose",
        "right_hand_pose",
    )
    payload = {
        "smpl_params_global": {k: tensor(f"global__{k}") for k in global_keys},
        "smpl_params_incam": {k: tensor(f"incam__{k}") for k in global_keys},
        "net_outputs": {
            "static_conf_logits": tensor("net__static_conf_logits"),
        },
        "source_model": "sambody4d",
    }
torch.save(payload, out_path)
if not os.path.isfile(out_path):
    raise RuntimeError(f"torch.save did not create {out_path}")
"""


def _parse_track_id_from_file(path: Path) -> int:
    match = _TRACK_SMPL_RE.match(path.name) or _TRACK_GENERIC_RE.match(path.name)
    if match:
        return int(match.group(1))
    try:
        with np.load(path, allow_pickle=False) as data:
            if "track_id" in data:
                return int(np.asarray(data["track_id"]).reshape(-1)[0])
    except (OSError, ValueError, IndexError):
        pass
    return 1


def discover_smpl_tracks(source: Path) -> list[tuple[int, Path]]:
    """Discover SAM-Body4D SMPL ``.npz`` track files sorted by track id.

    Supports:
    - direct ``.npz`` file path
    - ``<dir>/smpl_export/track_*_smpl.npz``
    - ``<dir>/track_*_smpl.npz``
    """
    src = Path(source).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"SAM-Body4D source path does not exist: {src}")

    if src.is_file():
        if src.suffix.lower() != ".npz":
            raise ValueError(f"Expected a SMPL .npz file, got: {src}")
        return [(_parse_track_id_from_file(src), src.resolve())]

    if not src.is_dir():
        raise ValueError(f"Unsupported SAM-Body4D source path: {src}")

    search_dirs = [src / "smpl_export", src]
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        found: list[tuple[int, Path]] = []
        for candidate in directory.glob("track_*_smpl.npz"):
            if not candidate.is_file():
                continue
            match = _TRACK_SMPL_RE.match(candidate.name)
            if match:
                found.append((int(match.group(1)), candidate.resolve()))
        if found:
            found.sort(key=lambda item: (item[0], str(item[1])))
            return found
    return []


def estimate_static_conf_logits(
    joints_3d: np.ndarray | None,
    frames: int,
    fps: float,
    *,
    vel_threshold: float = 0.15,
    slope: float = 25.0,
) -> np.ndarray:
    """Estimate ``(1, N, 6)`` float32 static-contact logits from 3D joint speeds.

    Output channel order matches RGB MoCap GVHMR expectations:
    ``[L_Ankle(7), L_Foot(10), R_Ankle(8), R_Foot(11), L_Wrist(20), R_Wrist(21)]``.
    Returns zeros when ``joints_3d`` is ``None`` or has fewer than 22 joints.
    """
    n = int(frames)
    if n < 0:
        raise ValueError(f"frames must be non-negative, got {frames}")
    fps_val = float(fps)
    if not math.isfinite(fps_val) or fps_val <= 0.0:
        raise ValueError(f"fps must be finite and positive, got {fps}")
    thresh = float(vel_threshold)
    slope_val = float(slope)
    if not math.isfinite(thresh) or thresh < 0.0:
        raise ValueError(f"vel_threshold must be finite and non-negative, got {vel_threshold}")
    if not math.isfinite(slope_val) or slope_val <= 0.0:
        raise ValueError(f"slope must be finite and positive, got {slope}")

    if n == 0 or joints_3d is None:
        return np.zeros((1, n, 6), dtype=np.float32)

    joints = np.asarray(joints_3d, dtype=np.float64)
    if joints.ndim != 3 or joints.shape[0] != n or joints.shape[2] != 3:
        raise ValueError(f"Expected joints_3d with shape ({n}, >=22, 3), got {joints.shape}")
    if joints.shape[1] < 22:
        return np.zeros((1, n, 6), dtype=np.float32)
    if not np.isfinite(joints).all():
        raise ValueError("joints_3d contains NaN or Inf values")
    if n < 2:
        return np.zeros((1, n, 6), dtype=np.float32)

    selected = joints[:, CONTACT_JOINT_INDICES, :]
    # Match mocap/correction.py finite-difference speed convention (m/s).
    step_speed = np.linalg.norm(np.diff(selected, axis=0), axis=-1) * fps_val
    speed = np.empty((n, 6), dtype=np.float64)
    speed[1:] = step_speed
    speed[0] = step_speed[0]

    logits = np.clip((thresh - speed) * slope_val, -LOGIT_CLIP, LOGIT_CLIP).astype(np.float32)
    return np.ascontiguousarray(logits[None, :, :], dtype=np.float32)


def _validate_float_array(name: str, raw: Any, expected_shape: tuple[int, ...]) -> np.ndarray:
    arr = np.asarray(raw, dtype=np.float32)
    if arr.shape != expected_shape:
        raise ValueError(f"Expected {name} with shape {expected_shape}, got {arr.shape}")
    if not np.isfinite(arr).all():
        raise ValueError(f"{name} contains NaN or Inf values")
    return np.ascontiguousarray(arr.copy(), dtype=np.float32)


def _resolve_fps(data: Mapping[str, Any], explicit_fps: float | None) -> float:
    if explicit_fps is not None:
        fps_val = float(explicit_fps)
    elif "fps" in data:
        fps_arr = np.asarray(data["fps"], dtype=np.float64).reshape(-1)
        if fps_arr.size == 0:
            raise ValueError("fps array in input data is empty")
        fps_val = float(fps_arr[0])
    else:
        fps_val = DEFAULT_FPS
    if not math.isfinite(fps_val) or fps_val <= 0.0:
        raise ValueError(f"fps must be finite and positive, got {fps_val}")
    return fps_val


def build_smplx_payload(
    data: Mapping[str, np.ndarray],
    *,
    fps: float | None = None,
) -> dict[str, Any]:
    """Validate SAM-Body4D SMPL arrays and build a GVHMR-style SMPL-X payload."""
    required = ("global_orient", "body_pose", "transl", "betas")
    missing = [key for key in required if key not in data]
    if missing:
        raise ValueError(f"Missing required SMPL array(s): {', '.join(missing)}")

    go_raw = np.asarray(data["global_orient"], dtype=np.float32)
    if go_raw.ndim != 2 or go_raw.shape[1] != 3 or go_raw.shape[0] < 1:
        raise ValueError(f"Expected global_orient with shape (N, 3) and N >= 1, got {go_raw.shape}")
    frames = int(go_raw.shape[0])

    global_orient = _validate_float_array("global_orient", go_raw, (frames, 3))
    body_pose = _validate_float_array("body_pose", data["body_pose"], (frames, 63))
    transl = _validate_float_array("transl", data["transl"], (frames, 3))

    betas_raw = np.asarray(data["betas"], dtype=np.float32)
    if not np.isfinite(betas_raw).all():
        raise ValueError("betas contains NaN or Inf values")
    if betas_raw.shape == (10,):
        betas = np.ascontiguousarray(
            np.broadcast_to(betas_raw[None, :], (frames, 10)).copy(),
            dtype=np.float32,
        )
    elif betas_raw.shape == (frames, 10):
        betas = np.ascontiguousarray(betas_raw.copy(), dtype=np.float32)
    else:
        raise ValueError(f"Expected betas with shape (10,) or ({frames}, 10), got {betas_raw.shape}")

    fps_val = _resolve_fps(data, fps)
    joints_3d = data["joints_3d"] if "joints_3d" in data else None
    static_conf_logits = estimate_static_conf_logits(joints_3d, frames, fps_val)

    left_hand_pose = np.zeros((frames, 45), dtype=np.float32)
    right_hand_pose = np.zeros((frames, 45), dtype=np.float32)

    smpl_params_global: dict[str, np.ndarray] = {
        "global_orient": global_orient,
        "body_pose": body_pose,
        "transl": transl,
        "betas": betas,
        "left_hand_pose": left_hand_pose,
        "right_hand_pose": right_hand_pose,
    }
    smpl_params_incam = {key: value.copy() for key, value in smpl_params_global.items()}

    return {
        "smpl_params_global": smpl_params_global,
        "smpl_params_incam": smpl_params_incam,
        "net_outputs": {
            "static_conf_logits": static_conf_logits,
        },
        "source_model": "sambody4d",
    }


def _resolve_manifest_path(raw_value: Any, base_dir: Path) -> Path | None:
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    candidate = Path(raw_value).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve()


def _discover_video(
    source_path: Path,
    npz_path: Path,
    explicit_video: Path | str | None,
) -> Path | None:
    if explicit_video is not None:
        vp = Path(explicit_video).expanduser().resolve()
        if not vp.is_file():
            raise FileNotFoundError(f"Video file not found: {vp}")
        return vp

    queue: list[Path] = []
    for base in (npz_path.parent, source_path if source_path.is_dir() else source_path.parent):
        resolved = base.resolve()
        queue.append(resolved)
        if resolved.name == "smpl_export":
            queue.append(resolved.parent)

    visited: set[Path] = set()
    while queue:
        directory = queue.pop(0)
        if directory in visited or not directory.is_dir():
            continue
        visited.add(directory)

        direct_video = directory / "input.mp4"
        if direct_video.is_file():
            return direct_video.resolve()

        for manifest_name in _VIDEO_MANIFEST_NAMES:
            manifest_path = directory / manifest_name
            if not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict):
                continue
            for key in _VIDEO_MANIFEST_KEYS:
                candidate = _resolve_manifest_path(manifest.get(key), directory)
                if candidate is not None and candidate.is_file():
                    return candidate

        export_manifest_path = directory / "smpl_export_manifest.json"
        if export_manifest_path.is_file():
            try:
                export_manifest = json.loads(export_manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(export_manifest, dict):
                src_dir = _resolve_manifest_path(export_manifest.get("source_dir"), directory)
                if src_dir is not None and src_dir.is_dir() and src_dir not in visited:
                    queue.append(src_dir)
    return None


def _probe_video_dimensions(video_path: Path | None) -> tuple[int, int]:
    if video_path is None or shutil.which("ffprobe") is None:
        return (0, 0)
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return (0, 0)
        streams = json.loads(proc.stdout).get("streams", [])
        if not streams:
            return (0, 0)
        width = int(streams[0].get("width", 0) or 0)
        height = int(streams[0].get("height", 0) or 0)
        return (max(0, width), max(0, height))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return (0, 0)


def _link_or_copy(src: Path, dst: Path, *, overwrite: bool) -> str:
    if dst.exists() or dst.is_symlink():
        try:
            if src.exists() and dst.exists() and os.path.samefile(src, dst):
                return "existing"
        except OSError:
            pass
        if not overwrite:
            raise FileExistsError(f"Video destination already exists: {dst}")
        dst.unlink()

    before = os.stat(src)
    try:
        os.link(src, dst)
        if os.stat(src).st_mtime_ns != before.st_mtime_ns:
            os.utime(src, ns=(before.st_atime_ns, before.st_mtime_ns))
        return "hardlink"
    except OSError:
        pass

    try:
        os.symlink(src.resolve(), dst)
        return "symlink"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def _to_torch(value: Any, torch_mod: Any) -> Any:
    if isinstance(value, np.ndarray):
        return torch_mod.from_numpy(np.ascontiguousarray(value))
    if isinstance(value, Mapping):
        return {k: _to_torch(v, torch_mod) for k, v in value.items()}
    return value


def _write_tensor_atomic(
    target: Path,
    payload: dict[str, Any],
    tensor_writer: Callable[[Path, dict[str, Any]], Any] | None = None,
) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.unlink(missing_ok=True)
    try:
        if tensor_writer is not None:
            tensor_writer(tmp_path, payload)
            if not tmp_path.is_file():
                raise RuntimeError(f"Custom tensor_writer did not create expected file: {tmp_path}")
            os.replace(tmp_path, target)
            return "custom"

        try:
            import torch
        except ImportError:
            torch = None

        if torch is not None:
            torch.save(_to_torch(payload, torch), tmp_path)
            if not tmp_path.is_file():
                raise RuntimeError(f"torch.save did not create expected file: {tmp_path}")
            os.replace(tmp_path, target)
            return "torch"

        runtime_py = ROOT / "runtime" / "bin" / "python"
        if runtime_py.is_file() and os.access(runtime_py, os.X_OK):
            with tempfile.TemporaryDirectory(prefix=".sambody4d_pt_") as tmp_dir:
                npz_tmp = Path(tmp_dir) / "payload.npz"
                flat: dict[str, np.ndarray] = {}
                for key, val in payload["smpl_params_global"].items():
                    flat[f"global__{key}"] = val
                for key, val in payload["smpl_params_incam"].items():
                    flat[f"incam__{key}"] = val
                flat["net__static_conf_logits"] = payload["net_outputs"]["static_conf_logits"]
                np.savez(npz_tmp, **flat)
                proc = subprocess.run(
                    [str(runtime_py), "-c", _SUBPROCESS_SAVE_SCRIPT, str(npz_tmp), str(tmp_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip()
                    raise RuntimeError(
                        f"Failed to save hmr4d_results.pt via {runtime_py}: {detail or 'unknown error'}"
                    )
            if not tmp_path.is_file():
                raise RuntimeError(f"Subprocess {runtime_py} did not create expected file: {tmp_path}")
            os.replace(tmp_path, target)
            return "runtime_python"

        raise RuntimeError(
            "PyTorch is unavailable in the current Python interpreter and "
            f"{runtime_py} was not found. Run with a PyTorch environment (e.g. "
            "'./scripts/setup/install_linux.sh' then './runtime/bin/python'), or pass a custom tensor_writer."
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def convert_sambody4d_to_project(
    source_dir: Path | str,
    output_project: Path | str,
    *,
    track_id: int | None = None,
    video_path: Path | str | None = None,
    fps: float | None = None,
    overwrite: bool = False,
    tensor_writer: Callable[[Path, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Convert a SAM-Body4D SMPL export into an RGB MoCap GVHMR-compatible workspace."""
    src = Path(source_dir).expanduser()
    tracks = discover_smpl_tracks(src)
    if not tracks:
        raise FileNotFoundError(
            f"No SAM-Body4D SMPL track (*_smpl.npz) found in {src}. "
            "Run mhr2smpl export first (e.g. './scripts/run/rgbmocap-cli.sh sambody4d --from-dir ... --export-smpl')."
        )

    if track_id is None:
        selected_track_id, npz_path = tracks[0]
    else:
        wanted = int(track_id)
        match = next((item for item in tracks if item[0] == wanted), None)
        if match is None:
            available = ", ".join(str(item[0]) for item in tracks)
            raise ValueError(f"Track {wanted} not found under {src}. Available tracks: {available}")
        selected_track_id, npz_path = match

    out = Path(output_project).expanduser().resolve()
    if out.exists() and not out.is_dir():
        raise FileExistsError(f"Output project path exists and is not a directory: {out}")
    if out.is_dir() and any(out.iterdir()) and not overwrite:
        raise FileExistsError(
            f"Output project directory is not empty: {out}. "
            "Pass overwrite=True (or --overwrite) to replace it."
        )

    with np.load(npz_path, allow_pickle=False) as npz:
        raw_data = {key: npz[key] for key in npz.files}

    fps_val = _resolve_fps(raw_data, fps)
    payload = build_smplx_payload(raw_data, fps=fps_val)
    frames = int(payload["smpl_params_global"]["body_pose"].shape[0])
    duration = frames / fps_val

    video_src = _discover_video(src, npz_path, video_path)
    width, height = _probe_video_dimensions(video_src)

    take_dir = out / "gvhmr"
    take_dir.mkdir(parents=True, exist_ok=True)

    tensor_path = take_dir / "hmr4d_results.pt"
    tensor_backend = _write_tensor_atomic(tensor_path, payload, tensor_writer=tensor_writer)
    tensor_stat = tensor_path.stat()
    initial_sources_path = take_dir / "initial_sources.json"
    atomic_json(
        initial_sources_path,
        {"hmr4d_results.pt": [tensor_stat.st_size, tensor_stat.st_mtime_ns]},
    )

    video_link_mode: str | None = None
    media_rel: str | None = None
    source_path_str = str(npz_path)
    if video_src is not None:
        root_video = out / "input.mp4"
        take_video = take_dir / "input.mp4"
        video_link_mode = _link_or_copy(video_src, root_video, overwrite=overwrite)
        _link_or_copy(root_video, take_video, overwrite=overwrite)
        media_rel = "input.mp4"
        source_path_str = str(video_src)

    source_info: dict[str, Any] = {
        "path": source_path_str,
        "width": width,
        "height": height,
        "fps": fps_val,
        "frames": frames,
        "duration": duration,
    }

    workspace_manifest: dict[str, Any] = {
        "workspace_version": WORKSPACE_VERSION,
        "name": out.name,
        "source": source_info,
        "media": media_rel,
        "time_offset": 0.0,
        "active_model": "gvhmr",
        "models": {"gvhmr": {"active": "gvhmr"}},
        "reference": "gvhmr",
        "view": {},
        "origins": [],
    }
    take_manifest: dict[str, Any] = {
        "version": 1,
        "source": source_info,
        "start": 0.0,
        "end": duration,
        "fps": fps_val,
        "frames": frames,
        "width": width,
        "height": height,
        "camera": "static",
        "stages": {
            "sambody4d_import": {
                "status": "complete",
                "track_id": int(selected_track_id),
            }
        },
        "timeline": {
            "start": 0.0,
            "step": 1.0 / fps_val,
            "frames": frames,
        },
        "pipeline": {
            "model": "gvhmr",
            "result": "initial",
        },
        "workspace_root": "..",
        "imported_from": "sambody4d",
        "sambody4d_track_id": int(selected_track_id),
    }

    atomic_json(out / "project.json", workspace_manifest)
    atomic_json(take_dir / "project.json", take_manifest)

    return {
        "status": "complete",
        "output_project": str(out),
        "take_dir": str(take_dir),
        "source_npz": str(npz_path),
        "track_id": int(selected_track_id),
        "frames": frames,
        "fps": fps_val,
        "duration": duration,
        "width": width,
        "height": height,
        "video_linked": str(out / "input.mp4") if video_src is not None else None,
        "video_link_mode": video_link_mode,
        "tensor_file": str(tensor_path),
        "tensor_backend": tensor_backend,
        "initial_sources_file": str(initial_sources_path),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert a SAM-Body4D SMPL export (.npz) into an RGB MoCap project workspace."
    )
    parser.add_argument(
        "--from-dir",
        required=True,
        help="SAM-Body4D output directory, smpl_export directory, or direct track_*_smpl.npz path.",
    )
    parser.add_argument(
        "--output-project",
        required=True,
        help="Target RGB MoCap workspace directory to create.",
    )
    parser.add_argument(
        "--track",
        type=int,
        default=None,
        help="Track ID to import (defaults to the first discovered track).",
    )
    parser.add_argument(
        "--video",
        default=None,
        help="Optional source video path to link/copy into the workspace.",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="Override frame rate (defaults to the .npz fps value or 30.0).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow writing into an existing non-empty output project directory.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        summary = convert_sambody4d_to_project(
            args.from_dir,
            args.output_project,
            track_id=args.track,
            video_path=args.video,
            fps=args.fps,
            overwrite=args.overwrite,
        )
    except (FileNotFoundError, FileExistsError, ValueError, RuntimeError) as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"Imported SAM-Body4D track {summary['track_id']} "
            f"({summary['frames']} frames @ {summary['fps']:.3f} fps) -> {summary['output_project']}"
        )
        print(f"Take directory : {summary['take_dir']}")
        print(f"Tensor file    : {summary['tensor_file']} ({summary['tensor_backend']})")
        if summary["video_linked"]:
            print(f"Video          : {summary['video_linked']} ({summary['video_link_mode']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
