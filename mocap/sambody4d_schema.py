"""Versioned SAM-Body4D output schema, MHR parameter recorder, and PLY header reader."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import numpy as np

SCHEMA = "rgbmocap.sambody4d.result"
SCHEMA_VERSION = 1

PARAM_KEYS: tuple[str, ...] = (
    "bbox",
    "focal_length",
    "pred_keypoints_3d",
    "pred_keypoints_2d",
    "pred_cam_t",
    "pred_pose_raw",
    "global_rot",
    "body_pose_params",
    "hand_pose_params",
    "scale_params",
    "shape_params",
    "expr_params",
    "pred_joint_coords",
    "pred_global_rots",
    "mhr_model_params",
)

COORDINATE_SYSTEMS: dict[str, str] = {
    "ply": "opengl_camera: (pred_vertices+pred_cam_t) rotated 180deg about X; Y up, -Z forward, meters",
    "params": (
        "sam_3d_body native camera frame (OpenCV x right, y down, z forward) + pred_cam_t; "
        "upstream mesh folders index per-frame order (pid+1), use track_id for identity"
    ),
}

REQUIRED_MANIFEST_FIELDS: tuple[str, ...] = (
    "schema",
    "schema_version",
    "status",
    "created_utc",
    "video",
    "run_video",
    "trim",
    "fps",
    "batch_size",
    "occlusion_recovery",
    "engine",
    "adapter_version",
    "coordinate_systems",
    "people",
    "files",
    "elapsed_sec",
)


def _stem_to_frame_index(frame_stem: str) -> int:
    try:
        return int(frame_stem)
    except ValueError:
        digits = "".join(ch for ch in frame_stem if ch.isdigit())
        if digits:
            return int(digits)
        raise ValueError(f"Cannot parse numeric frame index from {frame_stem!r}") from None


class ParamsRecorder:
    """Collect per-frame SAM 3D Body parameters grouped by SAM 3 track_id."""

    def __init__(self) -> None:
        self._tracks: dict[int, dict[str, Any]] = {}

    def add(self, frame_stem: str, mesh_folder: int, track_id: int, person: dict[str, Any]) -> None:
        tid = int(track_id)
        fidx = _stem_to_frame_index(str(frame_stem))
        mfolder = int(mesh_folder)

        bucket = self._tracks.get(tid)
        if bucket is None:
            bucket = {
                "frame_index": [],
                "mesh_folder": [],
                "params": {},
            }
            self._tracks[tid] = bucket

        bucket["frame_index"].append(fidx)
        bucket["mesh_folder"].append(mfolder)

        params = bucket["params"]
        for key in PARAM_KEYS:
            if key not in person or person[key] is None:
                continue
            arr = np.asarray(person[key], dtype=np.float32)
            if arr.ndim == 0:
                arr = arr.reshape(())
            if key not in params:
                params[key] = []
            params[key].append(arr)

    def save(self, params_dir: Path) -> list[dict[str, Any]]:
        params_dir = Path(params_dir)
        params_dir.mkdir(parents=True, exist_ok=True)
        summaries: list[dict[str, Any]] = []

        for tid in sorted(self._tracks):
            bucket = self._tracks[tid]
            frame_indices = np.asarray(bucket["frame_index"], dtype=np.int32)
            mesh_folders = np.asarray(bucket["mesh_folder"], dtype=np.int32)
            n_rows = int(len(frame_indices))

            arrays: dict[str, np.ndarray] = {
                "frame_index": frame_indices,
                "mesh_folder": mesh_folders,
            }
            for key, items in bucket["params"].items():
                if len(items) != n_rows:
                    raise ValueError(
                        f"Track {tid} key {key!r} has {len(items)} rows, expected {n_rows}"
                    )
                first_shape = items[0].shape
                for idx, item in enumerate(items[1:], start=1):
                    if item.shape != first_shape:
                        raise ValueError(
                            f"Track {tid} key {key!r} shape mismatch at row {idx}: "
                            f"{item.shape} != {first_shape}"
                        )
                arrays[key] = np.stack(items, axis=0)

            filename = f"track_{tid}.npz"
            out_path = params_dir / filename
            tmp_path = params_dir / f".track_{tid}.tmp.npz"
            try:
                with open(tmp_path, "wb") as fh:
                    np.savez(fh, **arrays)
                os.replace(tmp_path, out_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            summaries.append(
                {
                    "track_id": tid,
                    "file": filename,
                    "rows": n_rows,
                    "first_frame": int(frame_indices[0]),
                    "last_frame": int(frame_indices[-1]),
                    "mesh_folders": sorted({int(v) for v in mesh_folders.tolist()}),
                }
            )
        return summaries


_PLY_SCALAR_DTYPES: dict[str, str] = {
    "char": "<i1",
    "int8": "<i1",
    "uchar": "<u1",
    "uint8": "<u1",
    "short": "<i2",
    "int16": "<i2",
    "ushort": "<u2",
    "uint16": "<u2",
    "int": "<i4",
    "int32": "<i4",
    "uint": "<u4",
    "uint32": "<u4",
    "float": "<f4",
    "float32": "<f4",
    "double": "<f8",
    "float64": "<f8",
}


def read_ply_header(path: Path) -> dict[str, Any]:
    """Read ASCII header of a PLY file (up to 4 KB) without loading geometry."""
    path = Path(path)
    with open(path, "rb") as fh:
        raw = fh.read(4096)
    marker = b"end_header"
    pos = raw.find(marker)
    if pos < 0:
        raise ValueError(f"PLY header exceeds 4096 bytes or lacks end_header: {path}")
    header_text = raw[:pos].decode("ascii", errors="replace")
    lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    if not lines or lines[0] != "ply":
        raise ValueError(f"Not a valid PLY file: {path}")

    fmt = None
    vertex_count = None
    face_count = 0
    for ln in lines[1:]:
        parts = ln.split()
        if parts[0] == "format" and len(parts) >= 2:
            fmt = " ".join(parts[1:])
        elif parts[0] == "element" and len(parts) >= 3:
            if parts[1] == "vertex":
                vertex_count = int(parts[2])
            elif parts[1] == "face":
                face_count = int(parts[2])
    if fmt is None or vertex_count is None:
        raise ValueError(f"Incomplete PLY header in {path}")
    return {
        "vertex_count": vertex_count,
        "face_count": face_count,
        "format": fmt,
    }


def read_ply_mesh(path: Path, *, load_faces: bool = False) -> dict[str, Any]:
    """Read vertices (and optionally triangle faces) from a binary_little_endian PLY using pure numpy."""
    path = Path(path)
    data = path.read_bytes()
    marker = b"end_header"
    pos = data.find(marker, 0, 8192)
    if pos < 0:
        raise ValueError(f"PLY header exceeds 8192 bytes or lacks end_header: {path}")
    body_offset = pos + len(marker)
    if body_offset < len(data) and data[body_offset : body_offset + 1] == b"\r":
        body_offset += 1
    if body_offset < len(data) and data[body_offset : body_offset + 1] == b"\n":
        body_offset += 1

    header_text = data[:pos].decode("ascii", errors="replace")
    lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    if not lines or lines[0] != "ply":
        raise ValueError(f"Not a valid PLY file: {path}")

    fmt = None
    vertex_count = None
    face_count = 0
    vertex_props: list[tuple[str, str]] = []
    face_list_spec: tuple[str, str] | None = None
    current_elem: str | None = None

    for ln in lines[1:]:
        parts = ln.split()
        if parts[0] == "format" and len(parts) >= 2:
            fmt = " ".join(parts[1:])
        elif parts[0] == "element" and len(parts) >= 3:
            current_elem = parts[1]
            if current_elem == "vertex":
                vertex_count = int(parts[2])
            elif current_elem == "face":
                face_count = int(parts[2])
        elif parts[0] == "property":
            if current_elem == "vertex" and len(parts) == 3:
                dtype_code = _PLY_SCALAR_DTYPES.get(parts[1])
                if dtype_code is None:
                    raise ValueError(f"Unsupported PLY vertex property type {parts[1]!r} in {path}")
                vertex_props.append((parts[2], dtype_code))
            elif current_elem == "face" and len(parts) >= 5 and parts[1] == "list":
                cnt_code = _PLY_SCALAR_DTYPES.get(parts[2])
                idx_code = _PLY_SCALAR_DTYPES.get(parts[3])
                if cnt_code is None or idx_code is None:
                    raise ValueError(f"Unsupported PLY face list types {parts[2:4]!r} in {path}")
                face_list_spec = (cnt_code, idx_code)

    if fmt != "binary_little_endian 1.0":
        raise ValueError(f"Unsupported PLY format {fmt!r} in {path} (expected 'binary_little_endian 1.0')")
    if vertex_count is None or not vertex_props:
        raise ValueError(f"Incomplete vertex definition in PLY header: {path}")

    v_dtype = np.dtype(vertex_props)
    v_nbytes = vertex_count * v_dtype.itemsize
    if body_offset + v_nbytes > len(data):
        raise ValueError(f"Truncated PLY vertex buffer in {path}")
    v_arr = np.frombuffer(data, dtype=v_dtype, count=vertex_count, offset=body_offset)
    for axis in ("x", "y", "z"):
        if axis not in v_arr.dtype.names:
            raise ValueError(f"PLY vertex missing {axis!r} property in {path}")
    vertices = np.column_stack([v_arr["x"], v_arr["y"], v_arr["z"]]).astype(np.float32, copy=False)

    faces: np.ndarray | None = None
    if load_faces and face_count > 0:
        if face_list_spec is None:
            raise ValueError(f"PLY face list property missing in {path}")
        cnt_dt = np.dtype(face_list_spec[0])
        idx_dt = np.dtype(face_list_spec[1])
        face_offset = body_offset + v_nbytes
        tri_dt = np.dtype([("n", cnt_dt), ("idx", idx_dt, (3,))])
        if face_offset + face_count * tri_dt.itemsize == len(data):
            f_arr = np.frombuffer(data, dtype=tri_dt, count=face_count, offset=face_offset)
            if np.all(f_arr["n"] == 3):
                faces = np.asarray(f_arr["idx"], dtype=np.int32).copy()
        if faces is None:
            # General fallback for variable-length faces (fan-triangulates polygons)
            tri_list: list[tuple[int, int, int]] = []
            cursor = face_offset
            for _ in range(face_count):
                n = int(np.frombuffer(data, dtype=cnt_dt, count=1, offset=cursor)[0])
                cursor += cnt_dt.itemsize
                idxs = np.frombuffer(data, dtype=idx_dt, count=n, offset=cursor)
                cursor += n * idx_dt.itemsize
                for k in range(1, n - 1):
                    tri_list.append((int(idxs[0]), int(idxs[k]), int(idxs[k + 1])))
            faces = np.asarray(tri_list, dtype=np.int32)

    return {
        "vertices": vertices,
        "faces": faces,
        "vertex_count": vertex_count,
        "face_count": face_count,
        "format": fmt,
    }


def build_manifest(
    *,
    status: str = "complete",
    created_utc: str,
    video: str,
    run_video: str,
    trim: dict[str, Any],
    fps: float,
    batch_size: int,
    occlusion_recovery: bool,
    engine: dict[str, Any],
    adapter_version: int,
    people: list[dict[str, Any]],
    files: dict[str, Any],
    elapsed_sec: float,
    coordinate_systems: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a versioned SAM-Body4D result manifest dictionary."""
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "created_utc": created_utc,
        "video": video,
        "run_video": run_video,
        "trim": dict(trim),
        "fps": float(fps),
        "batch_size": int(batch_size),
        "occlusion_recovery": bool(occlusion_recovery),
        "engine": dict(engine),
        "adapter_version": int(adapter_version),
        "coordinate_systems": dict(COORDINATE_SYSTEMS if coordinate_systems is None else coordinate_systems),
        "people": list(people),
        "files": dict(files),
        "elapsed_sec": float(elapsed_sec),
    }


def validate_manifest(path: Path) -> list[str]:
    """Validate a manifest.json file on disk and return a list of human-readable errors."""
    path = Path(path)
    errors: list[str] = []
    if not path.is_file():
        return [f"Manifest file does not exist: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"Failed to parse manifest JSON: {exc}"]

    if not isinstance(data, dict):
        return ["Manifest root must be a JSON object"]

    for field in REQUIRED_MANIFEST_FIELDS:
        if field not in data:
            errors.append(f"Missing required field: {field}")

    if data.get("schema") != SCHEMA:
        errors.append(f"Invalid schema: {data.get('schema')!r} (expected {SCHEMA!r})")
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"Unsupported schema_version: {data.get('schema_version')!r} (expected {SCHEMA_VERSION})"
        )
    if data.get("status") != "complete":
        errors.append(f"Invalid status: {data.get('status')!r} (expected 'complete')")

    trim = data.get("trim")
    if not isinstance(trim, dict) or "start" not in trim or "end" not in trim:
        errors.append("Field 'trim' must be an object containing 'start' and 'end'")

    engine = data.get("engine")
    if not isinstance(engine, dict) or any(k not in engine for k in ("commit", "pinned", "matches_pin", "dirty")):
        errors.append("Field 'engine' must contain commit, pinned, matches_pin, and dirty")

    files = data.get("files")
    if not isinstance(files, dict) or any(
        k not in files for k in ("overlay_videos", "mesh_root", "focal_root", "params_root")
    ):
        errors.append("Field 'files' must contain overlay_videos, mesh_root, focal_root, and params_root")

    coord = data.get("coordinate_systems")
    if not isinstance(coord, dict) or "ply" not in coord or "params" not in coord:
        errors.append("Field 'coordinate_systems' must contain 'ply' and 'params'")

    people = data.get("people")
    if not isinstance(people, list) or len(people) == 0:
        errors.append("Field 'people' must be a non-empty list")
    else:
        base_dir = path.parent
        params_root_val = files.get("params_root") if isinstance(files, dict) else None
        for idx, person in enumerate(people):
            if not isinstance(person, dict):
                errors.append(f"people[{idx}] must be an object")
                continue
            pfile = person.get("params_file") or person.get("file")
            if not isinstance(pfile, str) or not pfile:
                errors.append(f"people[{idx}] missing params_file/file")
                continue
            cand = Path(pfile)
            if not cand.is_absolute():
                in_base = base_dir / cand
                if in_base.is_file():
                    cand = in_base
                elif isinstance(params_root_val, str) and params_root_val:
                    pr = Path(params_root_val)
                    if not pr.is_absolute():
                        pr = base_dir / pr
                    cand = pr / cand
                else:
                    cand = in_base
            if not cand.is_file():
                errors.append(f"people[{idx}] params file not found: {cand}")

    return errors
