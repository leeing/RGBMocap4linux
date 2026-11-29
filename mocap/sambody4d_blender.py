"""Headless Blender script to import a per-frame SAM-Body4D PLY sequence into a .blend."""
import json
import sys
from pathlib import Path

import bpy


def main() -> None:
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


if __name__ == "__main__":
    main()
