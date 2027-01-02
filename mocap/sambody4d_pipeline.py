"""Headless SAM-Body4D 4D human mesh recovery pipeline and Blender sequence exporter."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

from .paths import ROOT
from .sambody4d_runtime import (
    DEFAULT_BATCH_SIZE,
    checkpoint_root,
    command,
    common_repo_root,
    configuration,
    engine_state,
    format_missing_gated_instructions,
    ready_checkpoints,
    write_body4d_config,
)
from .sambody4d_schema import build_manifest, read_ply_header

ADAPTER_VERSION = 2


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


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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

    script_path = Path(root) / "mocap" / "sambody4d_blender.py"
    if not script_path.is_file():
        script_path = Path(__file__).resolve().with_name("sambody4d_blender.py")
    if not script_path.is_file():
        raise FileNotFoundError(f"Blender import module not found: {script_path}")

    payload_path = out_blend.parent / ".sambody4d_blender_payload.json"
    out_blend.parent.mkdir(parents=True, exist_ok=True)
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
        payload_path.unlink(missing_ok=True)
    return out_blend


def _scan_mesh_folders(mesh_root: Path) -> dict[int, dict[str, Any]]:
    stats: dict[int, dict[str, Any]] = {}
    if not mesh_root.is_dir():
        return stats
    for pdir in sorted([p for p in mesh_root.iterdir() if p.is_dir()], key=lambda p: p.name):
        ply_files = sorted(pdir.glob("*.ply"))
        if not ply_files:
            continue
        header = read_ply_header(ply_files[0])
        try:
            folder_id = int(pdir.name)
        except ValueError:
            continue
        stats[folder_id] = {
            "ply_count": len(ply_files),
            "vertex_count": header["vertex_count"],
            "face_count": header["face_count"],
            "format": header["format"],
        }
    return stats


def _run_runner(cmd: list[str], *, env: dict[str, str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    last_json_line: str | None = None
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                last_json_line = stripped
    finally:
        proc.stdout.close()
    returncode = proc.wait()
    if returncode != 0:
        raise RuntimeError(f"SAM-Body4D inference failed with exit code {returncode}.")
    if not last_json_line:
        raise RuntimeError("SAM-Body4D runner finished without emitting JSON summary.")
    return json.loads(last_json_line)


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
            + f". Run './scripts/setup/setup_sambody4d.sh --checkpoints-only --ckpt-root {resolved_ckpt}'."
        )

    if output_dir is None:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_dir = (
            Path(os.environ.get("RGB_MOCAP_DATA", str(root))).resolve()
            / "projects"
            / f"sambody4d_{video_path.stem}_{stamp}"
        )
    else:
        out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = out_dir / "manifest.json"
    manifest_path.unlink(missing_ok=True)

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
    runner_file = Path(root) / "mocap" / "sambody4d_runner.py"
    if not runner_file.is_file():
        runner_file = Path(__file__).resolve().with_name("sambody4d_runner.py")
    if not runner_file.is_file():
        raise FileNotFoundError(f"SAM-Body4D runner module not found: {runner_file}")

    params_dir = out_dir / "params"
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
            "--params-dir",
            params_dir,
        ],
        root=root,
    )
    runner_info = _run_runner(cmd, env=_runtime_env(engine_path), cwd=engine_path)

    overlay_videos = sorted(str(p) for p in out_dir.glob("4d_*.mp4"))
    mesh_root = out_dir / "mesh_4d_individual"
    focal_root = out_dir / "focal_4d_individual"
    mesh_files = sorted(str(p) for p in mesh_root.rglob("*.ply")) if mesh_root.is_dir() else []
    folder_stats = _scan_mesh_folders(mesh_root)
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

    people: list[dict[str, Any]] = []
    for tr in runner_info.get("tracks", []):
        mfolders = list(tr.get("mesh_folders", []))
        ply_meta = next((folder_stats[f] for f in mfolders if f in folder_stats), None)
        people.append(
            {
                "track_id": int(tr["track_id"]),
                "params_file": f"params/{tr['file']}",
                "rows": int(tr["rows"]),
                "first_frame": int(tr["first_frame"]),
                "last_frame": int(tr["last_frame"]),
                "mesh_folders": mfolders,
                "vertex_count": ply_meta["vertex_count"] if ply_meta else None,
                "face_count": ply_meta["face_count"] if ply_meta else None,
            }
        )

    elapsed = round(time.monotonic() - started, 2)
    eng_state = engine_state(engine_path, root=root)
    manifest = build_manifest(
        status="complete",
        created_utc=datetime.now(timezone.utc).isoformat(),
        video=str(video_path),
        run_video=str(run_video),
        trim={"start": float(start), "end": float(end) if end is not None else None},
        fps=float(fps),
        batch_size=int(batch_size),
        occlusion_recovery=bool(occlusion_recovery),
        engine=eng_state,
        adapter_version=ADAPTER_VERSION,
        people=people,
        files={
            "overlay_videos": overlay_videos,
            "mesh_root": str(mesh_root),
            "focal_root": str(focal_root),
            "params_root": str(params_dir),
            "mesh_count": len(mesh_files),
            "mesh_folders": {str(k): v for k, v in folder_stats.items()},
            "blend_path": str(blend_out) if blend_out else None,
        },
        elapsed_sec=elapsed,
    )
    _atomic_write_json(manifest_path, manifest)

    summary = {
        "ok": True,
        "video": str(video_path),
        "run_video": str(run_video),
        "output_dir": str(out_dir),
        "manifest": str(manifest_path),
        "ckpt_root": str(resolved_ckpt),
        "batch_size": int(batch_size),
        "occlusion_recovery": bool(occlusion_recovery),
        "overlay_videos": overlay_videos,
        "mesh_root": str(mesh_root),
        "mesh_count": len(mesh_files),
        "params_root": str(params_dir),
        "tracks": people,
        "engine": eng_state,
        "blend_path": str(blend_out) if blend_out else None,
        "elapsed_sec": elapsed,
    }
    _atomic_write_json(out_dir / "sambody4d_summary.json", summary)
    return summary
