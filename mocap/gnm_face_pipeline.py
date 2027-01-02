"""Host-side orchestrator for Google GNM Head prediction, exports, and project bridging."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import uuid4

import numpy as np

from .face_data import capture_inputs
from .gnm_openxr_arkit import write_gnm_livelink_csv
from .gnm_runtime import (
    checkpoint_root,
    command as gnm_command,
    common_repo_root,
    configuration,
    ready_checkpoints,
)
from .paths import ROOT


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _trim_video(video_path: Path, out_path: Path, start: float, end: float | None) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to trim video before running GNM Head.")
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
    main_root = common_repo_root(Path(root))
    if main_root is not None and main_root != Path(root).resolve():
        candidates.append(main_root / "runtime_character" / "blender")
    which_bl = shutil.which("blender")
    if which_bl:
        candidates.append(Path(which_bl))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    return None


def _export_blend(
    vertices_npz: Path,
    out_blend: Path,
    *,
    fps: float,
    person_ids: list[int],
    root: Path = ROOT,
    blender_bin: str | Path | None = None,
) -> Path:
    blender = _find_blender(blender_bin=blender_bin, root=root)
    if blender is None:
        raise RuntimeError(
            "Headless Blender binary not found (checked runtime_character/blender and PATH)."
        )
    script_path = Path(root) / "mocap" / "gnm_blender.py"
    if not script_path.is_file():
        script_path = Path(__file__).resolve().with_name("gnm_blender.py")
    out_blend.parent.mkdir(parents=True, exist_ok=True)
    payload_path = out_blend.parent / f".gnm_blender_{uuid4().hex}.json"
    payload_path.write_text(
        json.dumps(
            {
                "vertices_npz": str(vertices_npz),
                "out_blend": str(out_blend),
                "fps": float(fps),
                "person_names": [f"Person_{pid}" for pid in person_ids],
            },
            indent=2,
        ),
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
                f"Headless Blender GNM export failed (exit {proc.returncode}):\n"
                f"{proc.stderr[-800:] or proc.stdout[-800:]}"
            )
    finally:
        payload_path.unlink(missing_ok=True)
    return out_blend


def _serialize_project_boxes(
    project_dir: Path,
    persons: list[int] | None,
    tmp_dir: Path,
) -> tuple[Path, Path | None]:
    media, info, tracks = capture_inputs(project_dir)
    requested = set(persons) if persons else None
    wanted = [pid for pid in tracks if requested is None or pid in requested]
    if not wanted:
        raise ValueError("No matching persons found in project tracks.")

    count = int(info["frames"])
    boxes_list: list[np.ndarray] = []
    obs_list: list[np.ndarray] = []
    ids_list: list[int] = []
    has_any_boxed = False

    for pid in sorted(wanted):
        source = tracks[pid]
        if isinstance(source, Path):
            with np.load(source, allow_pickle=False) as tr:
                b_arr = np.asarray(tr["boxes"], dtype=np.float32)
                o_arr = np.asarray(tr["observed"], dtype=bool)
            if b_arr.shape != (count, 4) or o_arr.shape != (count,):
                raise ValueError(f"Person {pid} tracking has unexpected frame count.")
            boxes_list.append(b_arr)
            obs_list.append(o_arr)
            ids_list.append(int(pid))
            has_any_boxed = True
        elif isinstance(source, tuple) and source:
            from .face_tracks import read_projected

            b_arr, o_arr = read_projected(source, info)
            boxes_list.append(np.asarray(b_arr, dtype=np.float32))
            obs_list.append(np.asarray(o_arr, dtype=bool))
            ids_list.append(int(pid))
            has_any_boxed = True
        else:
            # Unboxed single-person project can fall back to standalone GNM detection.
            boxes_list.append(np.zeros((count, 4), dtype=np.float32))
            obs_list.append(np.zeros((count,), dtype=bool))
            ids_list.append(int(pid))

    if not has_any_boxed:
        return media, None

    boxes_path = tmp_dir / "boxes.npz"
    np.savez_compressed(
        boxes_path,
        ids=np.asarray(ids_list, dtype=np.int32),
        boxes=np.stack(boxes_list, axis=0),
        observed=np.stack(obs_list, axis=0),
    )
    return media, boxes_path


def _run_runner(cmd: list[str], *, cwd: Path) -> dict[str, Any]:
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    last_json: str | None = None
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                last_json = stripped
    finally:
        proc.stdout.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"GNM Head runner exited with code {rc}.")
    if not last_json:
        raise RuntimeError("GNM Head runner finished without emitting a JSON summary.")
    result = json.loads(last_json)
    if not result.get("ok"):
        raise RuntimeError(f"GNM Head runner failed: {result.get('error', 'unknown error')}")
    return result


def _write_openxr_json(gnm_face_npz: Path, dest: Path) -> Path:
    with np.load(gnm_face_npz, allow_pickle=False) as z:
        ids = [int(i) for i in z["ids"].tolist()]
        openxr_names = [str(n) for n in z["openxr_names"].tolist()]
        valid = z["valid"].astype(bool)
        openxr68 = z["openxr68"].astype(np.float32)
        fps = float(z["fps"])
        frames = int(z["frames"])
        mode = str(z["mode"])
    payload = {
        "mode": mode,
        "fps": fps,
        "frames": frames,
        "channels": openxr_names,
        "people": [
            {
                "id": pid,
                "valid": valid[slot].tolist(),
                "values": np.round(openxr68[slot], 6).tolist(),
            }
            for slot, pid in enumerate(ids)
        ],
    }
    _atomic_write_json(dest, payload)
    return dest


def run_gnm_head(
    video: str | Path | None = None,
    *,
    project: str | Path | None = None,
    to_project: str | Path | None = None,
    persons: list[int] | None = None,
    output_dir: str | Path | None = None,
    mode: str = "fast",
    landmark_preset: str = "edge_xxs",
    accelerator: str = "cpu",
    fit_steps: int = 400,
    start: float = 0.0,
    end: float | None = None,
    ckpt_root: str | Path | None = None,
    export_livelink_csv: str | Path | None = None,
    export_openxr_json: str | Path | None = None,
    export_blend: str | Path | None = None,
    overwrite: bool = False,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Run Google GNM Head inference and optionally export CSV/JSON/Blend or bridge to a project."""
    started = time.monotonic()
    if video is None and project is None:
        raise ValueError("Provide either video or project.")
    if mode not in ("fast", "fit"):
        raise ValueError(f"Invalid GNM mode {mode!r}; expected 'fast' or 'fit'.")

    cfg = configuration(root)
    resolved_ckpt = checkpoint_root(root=root, ckpt_root=ckpt_root or cfg.get("ckpt_root"))
    need_large = landmark_preset == "vit_large"
    ckpts = ready_checkpoints(resolved_ckpt, root=root, include_optional=need_large)
    if not ckpts["required_ready"]:
        raise RuntimeError(
            "Missing GNM Head checkpoints: "
            + ", ".join(ckpts["required_missing"])
            + f". Run './scripts/setup/setup_gnm.sh --checkpoints-only{' --with-glr-large' if need_large else ''} --ckpt-root {resolved_ckpt}'."
        )

    project_path = Path(project).expanduser().resolve() if project is not None else None
    bridge_target = (
        Path(to_project).expanduser().resolve()
        if to_project is not None
        else project_path
    )

    if output_dir is None:
        if project_path is not None:
            out_dir = project_path / "gnm_out"
        else:
            assert video is not None
            stem = Path(video).stem
            stamp = time.strftime("%Y%m%d_%H%M%S")
            out_dir = Path(os.environ.get("RGB_MOCAP_DATA", str(root))).resolve() / "projects" / f"gnm_{stem}_{stamp}"
    else:
        out_dir = Path(output_dir).expanduser().resolve()

    if out_dir.exists() and not overwrite and (out_dir / "gnm_face.npz").is_file() and project_path is None:
        raise FileExistsError(f"Output already exists at {out_dir / 'gnm_face.npz'}; pass overwrite=True to replace.")
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gnm_run_") as tmp_name:
        tmp_dir = Path(tmp_name)
        boxes_path: Path | None = None
        if project_path is not None:
            run_video, boxes_path = _serialize_project_boxes(project_path, persons, tmp_dir)
        else:
            assert video is not None
            video_path = Path(video).expanduser().resolve()
            if not video_path.is_file():
                raise FileNotFoundError(f"Input video not found: {video_path}")
            run_video = video_path
            if start > 0.0 or end is not None:
                run_video = _trim_video(video_path, out_dir / "input_trimmed.mp4", start=start, end=end)

        runner_file = Path(root) / "mocap" / "gnm_runner.py"
        if not runner_file.is_file():
            runner_file = Path(__file__).resolve().with_name("gnm_runner.py")

        runner_args: list[str | Path] = [
            runner_file,
            "--video",
            run_video,
            "--ckpt-root",
            resolved_ckpt,
            "--output-dir",
            out_dir,
            "--mode",
            mode,
            "--landmark-preset",
            landmark_preset,
            "--accelerator",
            accelerator,
            "--fit-steps",
            str(int(fit_steps)),
        ]
        if boxes_path is not None:
            runner_args.extend(["--boxes-npz", boxes_path])
        vertices_tmp = (out_dir / "gnm_vertices.npz") if export_blend is not None else None
        if vertices_tmp is not None:
            runner_args.extend(["--eval-vertices-out", vertices_tmp])

        runner_info = _run_runner(gnm_command(runner_args, root=root), cwd=Path(root))

    gnm_face_npz = Path(runner_info["gnm_face_npz"])
    fps = float(runner_info.get("fps", 30.0))
    person_ids = [int(i) for i in runner_info.get("ids", [1])]

    csv_written: str | None = None
    if export_livelink_csv is not None:
        csv_dest = Path(export_livelink_csv).expanduser().resolve()
        with np.load(gnm_face_npz, allow_pickle=False) as z:
            write_gnm_livelink_csv(
                csv_dest,
                z["arkit52"][0],
                z["livelink_rotations"][0],
                z["valid"][0],
                fps=fps,
            )
        csv_written = str(csv_dest)

    openxr_written: str | None = None
    if export_openxr_json is not None:
        openxr_dest = Path(export_openxr_json).expanduser().resolve()
        openxr_written = str(_write_openxr_json(gnm_face_npz, openxr_dest))

    blend_written: str | None = None
    if export_blend is not None and vertices_tmp is not None and vertices_tmp.is_file():
        blend_written = str(
            _export_blend(
                vertices_tmp,
                Path(export_blend).expanduser().resolve(),
                fps=fps,
                person_ids=person_ids,
                root=root,
            )
        )

    bridge_info: dict[str, Any] | None = None
    if bridge_target is not None:
        from tools.gnm_to_project import bridge_gnm_to_project

        bridge_info = bridge_gnm_to_project(gnm_face_npz, bridge_target, write_sidecars=True)

    elapsed = round(time.monotonic() - started, 2)
    summary: dict[str, Any] = {
        "ok": True,
        "output_dir": str(out_dir),
        "gnm_face_npz": str(gnm_face_npz),
        "mode": mode,
        "landmark_preset": landmark_preset,
        "accelerator": runner_info.get("accelerator", accelerator),
        "ids": person_ids,
        "frames": int(runner_info.get("frames", 0)),
        "fps": fps,
        "valid_counts": runner_info.get("valid_counts", {}),
        "livelink_csv": csv_written,
        "openxr_json": openxr_written,
        "blend_path": blend_written,
        "bridge": bridge_info,
        "elapsed_sec": elapsed,
    }
    _atomic_write_json(out_dir / "gnm_summary.json", summary)
    return summary
