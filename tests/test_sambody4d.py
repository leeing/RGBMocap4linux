"""Unit tests for SAM-Body4D schema, runtime pinning, manifest validation, and hygiene."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import numpy as np

from mocap import sambody4d_contract, sambody4d_mhr2smpl, sambody4d_runtime, sambody4d_schema

REPO_ROOT = Path(__file__).resolve().parents[1]


def _fake_person(seed: float = 0.0) -> dict:
    return {
        "bbox": np.array([10.0, 20.0, 110.0, 220.0], dtype=np.float32) + seed,
        "focal_length": np.float32(500.0 + seed),
        "pred_keypoints_3d": np.ones((70, 3), dtype=np.float32) * seed,
        "pred_keypoints_2d": np.ones((70, 2), dtype=np.float32) * seed,
        "pred_cam_t": np.array([0.0, 0.1, 2.5], dtype=np.float32),
        "pred_pose_raw": np.zeros((133,), dtype=np.float32),
        "global_rot": np.zeros((3,), dtype=np.float32),
        "body_pose_params": np.zeros((133,), dtype=np.float32),
        "hand_pose_params": np.zeros((108,), dtype=np.float32),
        "scale_params": np.ones((28,), dtype=np.float32),
        "shape_params": np.zeros((45,), dtype=np.float32),
        "expr_params": np.zeros((72,), dtype=np.float32),
        "pred_joint_coords": np.ones((127, 3), dtype=np.float32) * (1.0 + seed),
        "pred_global_rots": np.broadcast_to(np.eye(3, dtype=np.float32), (127, 3, 3)).copy(),
        "mhr_model_params": np.zeros((204,), dtype=np.float32),
    }


class SamBody4DTests(unittest.TestCase):
    def test_params_recorder_groups_by_track_and_handles_missing_frames(self) -> None:
        rec = sambody4d_schema.ParamsRecorder()
        # Frame 0: track 1 (folder 1), track 2 (folder 2)
        rec.add("00000000", 1, 1, _fake_person(1.0))
        rec.add("00000000", 2, 2, _fake_person(2.0))
        # Frame 1: track 1 absent, track 2 moves to folder 1
        rec.add("00000001", 1, 2, _fake_person(3.0))
        # Frame 2: both present
        rec.add("00000002", 1, 1, _fake_person(4.0))
        rec.add("00000002", 2, 2, _fake_person(5.0))

        with tempfile.TemporaryDirectory() as tmp:
            params_dir = Path(tmp) / "params"
            tracks = rec.save(params_dir)
            self.assertEqual([t["track_id"] for t in tracks], [1, 2])
            self.assertEqual(tracks[0]["rows"], 2)
            self.assertEqual(tracks[0]["mesh_folders"], [1])
            self.assertEqual(tracks[1]["rows"], 3)
            self.assertEqual(tracks[1]["mesh_folders"], [1, 2])

            with np.load(params_dir / tracks[1]["file"], allow_pickle=False) as npz:
                self.assertEqual(npz["frame_index"].tolist(), [0, 1, 2])
                self.assertEqual(npz["mesh_folder"].tolist(), [2, 1, 2])
                self.assertEqual(npz["pred_joint_coords"].shape, (3, 127, 3))
                self.assertEqual(npz["pred_global_rots"].shape, (3, 127, 3, 3))
                self.assertEqual(npz["focal_length"].shape, (3,))

    def test_params_recorder_rejects_shape_mismatch(self) -> None:
        rec = sambody4d_schema.ParamsRecorder()
        p1 = _fake_person(1.0)
        p2 = _fake_person(2.0)
        p2["pred_joint_coords"] = np.ones((126, 3), dtype=np.float32)
        rec.add("00000000", 1, 1, p1)
        rec.add("00000001", 1, 1, p2)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rec.save(Path(tmp) / "params")

    def test_read_ply_header(self) -> None:
        header = (
            "ply\n"
            "format binary_little_endian 1.0\n"
            "comment test mesh\n"
            "element vertex 18439\n"
            "property float x\n"
            "property float y\n"
            "property float z\n"
            "element face 36874\n"
            "property list uchar int vertex_indices\n"
            "end_header\n"
        ).encode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            ply_path = Path(tmp) / "00000000.ply"
            ply_path.write_bytes(header + b"\x00" * 64)
            info = sambody4d_schema.read_ply_header(ply_path)
            self.assertEqual(info["vertex_count"], 18439)
            self.assertEqual(info["face_count"], 36874)
            self.assertEqual(info["format"], "binary_little_endian 1.0")

    def test_manifest_build_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            params_dir = out_dir / "params"
            rec = sambody4d_schema.ParamsRecorder()
            rec.add("00000000", 1, 1, _fake_person(1.0))
            tracks = rec.save(params_dir)

            manifest = sambody4d_schema.build_manifest(
                created_utc="2026-11-29T00:00:00+00:00",
                video="/tmp/in.mp4",
                run_video="/tmp/trim.mp4",
                trim={"start": 0.0, "end": 1.0},
                fps=30.0,
                batch_size=4,
                occlusion_recovery=False,
                engine={"commit": "abc", "pinned": "abc", "matches_pin": True, "dirty": False},
                adapter_version=2,
                people=[{"track_id": 1, "params_file": f"params/{tracks[0]['file']}", "rows": 1}],
                files={
                    "overlay_videos": [str(out_dir / "4d.mp4")],
                    "mesh_root": str(out_dir / "mesh_4d_individual"),
                    "focal_root": str(out_dir / "focal_4d_individual"),
                    "params_root": str(params_dir),
                },
                elapsed_sec=1.23,
            )
            mpath = out_dir / "manifest.json"
            mpath.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(sambody4d_schema.validate_manifest(mpath), [])

            # Missing params file
            (params_dir / tracks[0]["file"]).unlink()
            errs = sambody4d_schema.validate_manifest(mpath)
            self.assertTrue(any("params file not found" in e for e in errs))

            # Wrong status & missing field
            bad = dict(manifest)
            bad["status"] = "running"
            bad.pop("fps")
            mpath.write_text(json.dumps(bad), encoding="utf-8")
            errs2 = sambody4d_schema.validate_manifest(mpath)
            self.assertTrue(any("Invalid status" in e for e in errs2))
            self.assertTrue(any("Missing required field: fps" in e for e in errs2))

    def test_no_hardcoded_user_paths(self) -> None:
        targets: list[Path] = []
        targets.extend(sorted((REPO_ROOT / "mocap").glob("sambody4d_*.py")))
        targets.append(REPO_ROOT / "tools" / "setup_sambody4d.py")
        targets.append(REPO_ROOT / "scripts" / "setup" / "setup_sambody4d.sh")
        targets.append(REPO_ROOT / "scripts" / "run" / "rgbmocap-sambody4d-gradio.sh")

        forbidden = ("/root/RGBMocap4linux", "/root/.local")
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for needle in forbidden:
                self.assertNotIn(needle, text, f"{path} still contains hardcoded {needle!r}")

    def test_engine_state_pin_and_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = Path(tmp)
            git_env = {
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "-C", str(eng), "init", "-q"], check=True)
            (eng / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(eng), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(eng), "commit", "-q", "-m", "init"], env=git_env, check=True)
            head = subprocess.check_output(["git", "-C", str(eng), "rev-parse", "HEAD"], text=True).strip()

            with mock.patch.object(sambody4d_runtime, "UPSTREAM_COMMIT", head):
                st = sambody4d_runtime.engine_state(eng)
                self.assertEqual(st["commit"], head)
                self.assertTrue(st["matches_pin"])
                self.assertFalse(st["dirty"])

                (eng / "README.md").write_text("changed\n", encoding="utf-8")
                st2 = sambody4d_runtime.engine_state(eng)
                self.assertTrue(st2["dirty"])

            with mock.patch.object(sambody4d_runtime, "UPSTREAM_COMMIT", "0" * 40):
                st3 = sambody4d_runtime.engine_state(eng)
                self.assertFalse(st3["matches_pin"])

    def test_contract_shares_schema_param_keys(self) -> None:
        self.assertIs(sambody4d_contract.PARAM_KEYS, sambody4d_schema.PARAM_KEYS)

    def test_read_ply_mesh_vertices_and_faces(self) -> None:
        import struct

        verts = np.array(
            [[0.0, 0.0, 0.0], [1.0, 0.5, -0.25], [0.25, 1.5, 0.75], [-0.5, 0.25, 1.0]],
            dtype=np.float32,
        )
        faces = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int32)
        header = (
            "ply\n"
            "format binary_little_endian 1.0\n"
            f"element vertex {len(verts)}\n"
            "property float x\n"
            "property float y\n"
            "property float z\n"
            "property uchar red\n"
            "property uchar green\n"
            "property uchar blue\n"
            "property uchar alpha\n"
            f"element face {len(faces)}\n"
            "property list uchar int vertex_indices\n"
            "end_header\n"
        ).encode("ascii")
        buf = bytearray(header)
        for v in verts:
            buf.extend(struct.pack("<3f4B", float(v[0]), float(v[1]), float(v[2]), 200, 100, 50, 255))
        for f in faces:
            buf.extend(struct.pack("<B3i", 3, int(f[0]), int(f[1]), int(f[2])))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mesh.ply"
            p.write_bytes(bytes(buf))
            out = sambody4d_schema.read_ply_mesh(p, load_faces=True)
            np.testing.assert_allclose(out["vertices"], verts, atol=1e-6)
            np.testing.assert_array_equal(out["faces"], faces)

    def test_fill_timeline_gaps_holds_last_observation(self) -> None:
        fidx = np.array([2, 3, 5], dtype=np.int32)
        arr = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], dtype=np.float32)
        dense, obs, filled = sambody4d_mhr2smpl.fill_timeline_gaps(fidx, {"x": arr})
        self.assertEqual(dense.tolist(), [2, 3, 4, 5])
        self.assertEqual(obs.tolist(), [True, True, False, True])
        np.testing.assert_allclose(filled["x"][2], arr[1])
        np.testing.assert_allclose(filled["x"][3], arr[2])

    def test_smpl22_fk_and_npz_bvh_fbx_export(self) -> None:
        from mocap.export import PARENTS

        rest = np.zeros((22, 3), dtype=np.float32)
        for j in range(1, 22):
            p = int(PARENTS[j])
            rest[j] = rest[p] + np.array([0.05 * ((j % 3) - 1), 0.12, 0.02], dtype=np.float32)

        t = 8
        rng = np.random.default_rng(42)
        go = rng.normal(0.0, 0.15, size=(t, 3)).astype(np.float32)
        bp = rng.normal(0.0, 0.1, size=(t, 63)).astype(np.float32)
        betas_pf = np.zeros((t, 10), dtype=np.float32)
        betas_fixed = np.zeros((10,), dtype=np.float32)
        transl = np.stack([np.linspace(0.0, 0.5, t), np.zeros(t), np.linspace(0.0, -0.3, t)], axis=1).astype(np.float32)
        dense_frames = np.arange(t, dtype=np.int32)
        observed = np.ones(t, dtype=bool)

        with tempfile.TemporaryDirectory() as tmp:
            out = sambody4d_mhr2smpl.export_track_files(
                export_dir=Path(tmp),
                track_id=1,
                fps=30.0,
                dense_frames=dense_frames,
                observed=observed,
                global_orient=go,
                body_pose=bp,
                betas_fixed=betas_fixed,
                betas_per_frame=betas_pf,
                transl=transl,
                rest_joints=rest,
                pve_mm=35.5,
                write_bvh_file=True,
                write_fbx_file=True,
            )
            npz_path = Path(out["npz_file"])
            bvh_path = Path(out["bvh_file"])
            fbx_path = Path(out["fbx_file"])
            self.assertTrue(npz_path.is_file())
            self.assertTrue(bvh_path.is_file())
            self.assertTrue(fbx_path.is_file())

            with np.load(npz_path, allow_pickle=False) as d:
                self.assertEqual(str(d["schema"]), sambody4d_mhr2smpl.SMPL_EXPORT_SCHEMA)
                self.assertEqual(d["global_orient"].shape, (t, 3))
                self.assertEqual(d["body_pose"].shape, (t, 63))
                self.assertEqual(d["joints_3d"].shape, (t, 22, 3))
                self.assertTrue(np.isfinite(d["joints_3d"]).all())

            bvh_text = bvh_path.read_text(encoding="ascii")
            self.assertIn("HIERARCHY", bvh_text)
            self.assertIn(f"Frames: {t}", bvh_text)

            fbx_head = fbx_path.read_bytes()[:20]
            self.assertEqual(fbx_head, b"Kaydara FBX Binary  ")

    def test_kabsch_align_smpl_exact_recovery(self) -> None:
        from scipy.spatial.transform import Rotation

        rng = np.random.default_rng(7)
        v0 = rng.normal(size=(3, 200, 3)).astype(np.float32)
        j0 = np.array([0.01, -0.22, 0.03], dtype=np.float32)
        true_go = np.array([[0.1, 2.9, -0.2], [-0.4, -1.7, 0.3], [0.0, 0.0, 0.0]], dtype=np.float32)
        true_tr = np.array([[1.2, -0.5, -3.4], [-0.8, 0.2, -2.1], [0.0, 0.0, -1.5]], dtype=np.float32)
        vt = np.empty_like(v0)
        for i in range(3):
            rmat = Rotation.from_rotvec(true_go[i]).as_matrix()
            vt[i] = (v0[i] - j0) @ rmat.T + j0 + true_tr[i]

        go_est, tr_est, pve_mm = sambody4d_mhr2smpl.kabsch_align_smpl(v0, vt, j0)
        self.assertLess(pve_mm, 1e-3)
        np.testing.assert_allclose(tr_est, true_tr, atol=1e-5)
        for i in range(3):
            r_true = Rotation.from_rotvec(true_go[i]).as_matrix()
            r_est = Rotation.from_rotvec(go_est[i]).as_matrix()
            np.testing.assert_allclose(r_est, r_true, atol=1e-5)


if __name__ == "__main__":
    unittest.main()
