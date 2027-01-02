"""Headless GUI worker entrypoint for SAM-Body4D reconstruction."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
import traceback
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STAGE = "sambody4d_reconstruct"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                pass


def _normalize_track_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def _build_info_message(
    *,
    raw_dir: Path,
    summary: dict[str, Any],
    smpl_summary: dict[str, Any],
    project_summary: dict[str, Any],
) -> str:
    tracks = summary.get("tracks") or []
    track_ids = [
        int(item["track_id"])
        for item in tracks
        if isinstance(item, dict) and "track_id" in item
    ]
    parts = [f"SAM-Body4D raw output: {raw_dir}"]
    if track_ids:
        id_text = ", ".join(str(tid) for tid in track_ids)
        parts.append(f"tracks: {len(track_ids)} (ids: {id_text})")
    else:
        parts.append(f"tracks: {len(tracks)}")

    imported_tid = project_summary.get("track_id")
    if imported_tid is not None:
        parts.append(f"imported track: {imported_tid}")

    blend_path = summary.get("blend_path")
    if blend_path:
        parts.append(f"blend: {blend_path}")

    bvh_paths: list[str] = []
    fbx_paths: list[str] = []
    for item in smpl_summary.get("tracks") or []:
        if not isinstance(item, dict):
            continue
        if item.get("bvh_file"):
            bvh_paths.append(str(item["bvh_file"]))
        if item.get("fbx_file"):
            fbx_paths.append(str(item["fbx_file"]))
    if bvh_paths:
        parts.append(f"bvh: {', '.join(bvh_paths)}")
    if fbx_paths:
        parts.append(f"fbx: {', '.join(fbx_paths)}")
    return " | ".join(parts)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run SAM-Body4D reconstruction, MHR-to-SMPL conversion, and project bridging for the GUI."
    )
    parser.add_argument(
        "--request",
        required=True,
        help="Path to the JSON request file created by MainWindow.",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    emit_fn: Callable[..., Any] | None = None,
) -> int:
    if emit_fn is None:
        _configure_stdio()
        from mocap.worker_progress import emit as default_emit

        emit = default_emit
    else:
        emit = emit_fn

    args = _parse_args(argv)
    started = time.monotonic()
    try:
        request_path = Path(args.request).expanduser().resolve()
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if not isinstance(request, dict):
            raise ValueError(f"Expected JSON object in request file: {request_path}")

        video = str(request.get("video") or "").strip()
        root_raw = str(request.get("root") or "").strip()
        if not video:
            raise ValueError("SAM-Body4D request is missing 'video'.")
        if not root_raw:
            raise ValueError("SAM-Body4D request is missing 'root'.")

        workspace_root = Path(root_raw).expanduser().resolve()
        raw_dir_raw = request.get("raw_dir")
        raw_dir = (
            Path(str(raw_dir_raw)).expanduser().resolve()
            if raw_dir_raw
            else (workspace_root / "sambody4d_raw")
        )
        start = float(request.get("start", 0.0) or 0.0)
        end_raw = request.get("end")
        end = float(end_raw) if end_raw is not None else None
        batch_size = int(request.get("batch_size", 16))
        occlusion_recovery = bool(request.get("occlusion_recovery", False))
        track_id = _normalize_track_id(request.get("track_id"))
        export_blend = bool(request.get("export_blend", False))
        export_bvh = bool(request.get("export_bvh", False))
        export_fbx = bool(request.get("export_fbx", False))
        ckpt_root = request.get("ckpt_root")
        overwrite = bool(request.get("overwrite", True))

        blend_target = (raw_dir / "sambody4d_4d.blend") if export_blend else None

        emit("progress", current=1, total=4, message="Running SAM-Body4D 4D mesh recovery...")
        from mocap.sambody4d_pipeline import run_sambody4d

        summary = run_sambody4d(
            video,
            output_dir=raw_dir,
            start=start,
            end=end,
            batch_size=batch_size,
            occlusion_recovery=occlusion_recovery,
            ckpt_root=ckpt_root,
            export_blend=blend_target,
            root=ROOT,
        )
        resolved_raw_dir = Path(summary["output_dir"]).resolve()

        emit("progress", current=2, total=4, message="Converting MHR meshes to SMPL...")
        from mocap.sambody4d_mhr2smpl import export_sambody4d_smpl

        smpl_summary = export_sambody4d_smpl(
            resolved_raw_dir,
            write_bvh_file=export_bvh,
            write_fbx_file=export_fbx,
            tracks=[track_id] if track_id is not None else None,
            ckpt_root=ckpt_root,
            root=ROOT,
        )

        emit("progress", current=3, total=4, message="Bridging SAM-Body4D result into RGB MoCap project...")
        from tools.sambody4d_to_project import convert_sambody4d_to_project

        project_summary = convert_sambody4d_to_project(
            resolved_raw_dir,
            workspace_root,
            track_id=track_id,
            video_path=video,
            overwrite=overwrite,
        )

        info_message = _build_info_message(
            raw_dir=resolved_raw_dir,
            summary=summary,
            smpl_summary=smpl_summary,
            project_summary=project_summary,
        )
        emit("info", message=info_message)
        emit(
            "sambody4d_ready",
            root=str(workspace_root),
            project=str((workspace_root / "gvhmr").resolve()),
            result="initial",
            raw_dir=str(resolved_raw_dir),
            tracks=summary.get("tracks", []),
        )
        emit(
            "complete",
            stage=STAGE,
            output=str(workspace_root),
            elapsed=time.monotonic() - started,
            cached=False,
        )
        return 0
    except Exception as exc:
        traceback.print_exc()
        emit("failed", stage=STAGE, message=str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
