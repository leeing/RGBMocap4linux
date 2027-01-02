"""Headless Blender script to import a GNM Head vertex sequence into a .blend using Shape Keys."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import bpy
import numpy as np


def _apply_udim_uvs(mesh: bpy.types.Mesh, triangle_uvs_udim: np.ndarray) -> None:
    if triangle_uvs_udim.ndim != 3 or triangle_uvs_udim.shape[1:] != (3, 2):
        return
    num_polys = len(mesh.polygons)
    if triangle_uvs_udim.shape[0] != num_polys:
        return
    uv_layer = mesh.uv_layers.new(name="UVMap")
    flat = triangle_uvs_udim.astype(np.float32, copy=False).reshape(-1)
    if len(uv_layer.data) * 2 == flat.size:
        uv_layer.data.foreach_set("uv", flat.tolist())


def main() -> None:
    argv = sys.argv
    sep = argv.index("--")
    payload = json.loads(Path(argv[sep + 1]).read_text(encoding="utf-8"))

    vertices_npz = Path(payload["vertices_npz"])
    out_blend = Path(payload["out_blend"])
    person_names = payload.get("person_names") or []

    with np.load(vertices_npz, allow_pickle=False) as archive:
        raw_verts = np.asarray(archive["vertices"], dtype=np.float32)
        triangles = np.asarray(archive["triangles"], dtype=np.int32)
        uv_udim = np.asarray(archive["triangle_uvs_udim"], dtype=np.float32) if "triangle_uvs_udim" in archive else None
        ids = np.asarray(archive["ids"], dtype=np.int32).tolist() if "ids" in archive else None
        npz_fps = float(archive["fps"]) if "fps" in archive else 30.0

    fps = float(payload.get("fps", npz_fps))
    if raw_verts.ndim == 3:
        raw_verts = raw_verts[np.newaxis, ...]
    if raw_verts.ndim != 4 or raw_verts.shape[-1] != 3:
        raise ValueError(f"Expected vertices shape (N, T, V, 3) or (T, V, 3), got {raw_verts.shape}.")

    num_people, num_frames, num_verts, _ = raw_verts.shape
    if ids is None or len(ids) != num_people:
        ids = list(range(1, num_people + 1))

    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = max(1, int(round(fps)))

    coll = bpy.data.collections.new("GNM_Head")
    scene.collection.children.link(coll)

    max_frame = max(1, num_frames)
    faces = triangles.tolist()

    for p_idx in range(num_people):
        label = (
            str(person_names[p_idx])
            if p_idx < len(person_names) and person_names[p_idx]
            else f"Person_{ids[p_idx]}"
        )
        verts_seq = raw_verts[p_idx]
        if num_frames == 0:
            continue

        mesh = bpy.data.meshes.new(f"{label}_GNM_Head_Mesh")
        mesh.from_pydata(verts_seq[0].tolist(), [], faces)
        mesh.update()
        if uv_udim is not None:
            _apply_udim_uvs(mesh, uv_udim)

        obj = bpy.data.objects.new(f"{label}_GNM_Head", mesh)
        coll.objects.link(obj)
        obj.shape_key_add(name="Basis", from_mix=False)

        for frame_idx in range(1, num_frames + 1):
            sk = obj.shape_key_add(name=f"f_{frame_idx:05d}", from_mix=False)
            coords = verts_seq[frame_idx - 1].reshape(-1)
            if coords.size == num_verts * 3:
                sk.data.foreach_set("co", coords.tolist())
            if frame_idx > 1:
                sk.value = 0.0
                sk.keyframe_insert(data_path="value", frame=frame_idx - 1)
            sk.value = 1.0
            sk.keyframe_insert(data_path="value", frame=frame_idx)
            sk.value = 0.0
            sk.keyframe_insert(data_path="value", frame=frame_idx + 1)

    scene.frame_start = 1
    scene.frame_end = max_frame
    out_blend.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(out_blend))
    print(f"Saved Blender GNM Head sequence ({max_frame} frames, {num_people} person(s)): {out_blend}")


if __name__ == "__main__":
    main()
