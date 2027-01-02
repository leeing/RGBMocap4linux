"""Pure-CPU unit tests for Google GNM Head integration (no GPU, network, weights, or PySide6)."""
from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mocap import gnm_runtime
from mocap.gnm_ui import FACE_BACKENDS, gnm_face_readiness_summary, normalize_face_backend
from tools.setup_gnm import build_parser as build_setup_parser

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
HAS_SCIPY = importlib.util.find_spec("scipy") is not None

if HAS_NUMPY:
    import numpy as np

    from mocap.face_data import CHANNELS, POINTS, FaceArchive
    from mocap.face_export import LIVE_LINK_HEADER, character_weights, write_sidecar
    from mocap.gnm_openxr_arkit import (
        OPENXR_68_CHANNELS,
        apply_eye_look_from_rotations,
        openxr68_to_arkit52,
        rotations_to_livelink_euler,
        write_gnm_livelink_csv,
    )
    from tools.gnm_to_project import bridge_gnm_to_project


class GNMRuntimeAndUITests(unittest.TestCase):
    def test_checkpoint_specs_and_pin(self) -> None:
        self.assertEqual(len(gnm_runtime.CHECKPOINTS), 9)
        required = [c for c in gnm_runtime.CHECKPOINTS if not c.optional]
        optional = [c for c in gnm_runtime.CHECKPOINTS if c.optional]
        self.assertEqual(len(required), 7)
        self.assertEqual(len(optional), 2)
        self.assertEqual(len({c.key for c in gnm_runtime.CHECKPOINTS}), 9)
        self.assertEqual(gnm_runtime.UPSTREAM_COMMIT, "aa3c1150a8b0ab75304cd8784a840accb5a47f0c")
        self.assertEqual(gnm_runtime.PROFILE_VERSION, 1)

    def test_unconfigured_status_is_not_installed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            st = gnm_runtime.status(root=root)
            self.assertFalse(st["installed"])
            self.assertFalse(st["checkpoints"]["required_ready"])
            self.assertEqual(len(st["checkpoints"]["required_missing"]), 7)
            self.assertEqual(len(st["checkpoints"]["optional_missing"]), 2)
            self.assertIsNotNone(st["error"])

    def test_mocked_receipt_and_checkpoints_ready(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            py = root / "runtime_gnm" / "bin" / "python"
            py.parent.mkdir(parents=True)
            py.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            eng = root / "third_party" / "google-gnm"
            (eng / "gnm" / "prediction").mkdir(parents=True)
            ckpt_root = root / "models" / "gnm"
            for spec in gnm_runtime.CHECKPOINTS:
                if spec.optional:
                    continue
                target = ckpt_root / spec.rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as fh:
                    fh.truncate(spec.size)
            rcpt = gnm_runtime.receipt_path(root)
            rcpt.parent.mkdir(parents=True)
            rcpt.write_text(
                json.dumps(
                    {
                        "version": gnm_runtime.PROFILE_VERSION,
                        "python": str(py),
                        "engine": str(eng),
                        "ckpt_root": str(ckpt_root),
                        "jax_backend": "cuda",
                        "gpu_name": "Mock RTX",
                        "packages": {"ai-edge-litert": "1.0.0"},
                        "commit": gnm_runtime.UPSTREAM_COMMIT,
                    }
                ),
                encoding="utf-8",
            )
            st = gnm_runtime.status(root=root)
            self.assertTrue(st["installed"])
            self.assertEqual(st["jax_backend"], "cuda")
            self.assertTrue(st["checkpoints"]["required_ready"])
            self.assertFalse(st["checkpoints"]["all_ready"])
            cmd = gnm_runtime.face_worker_command(["--project", "/tmp/p"], root=root)
            self.assertEqual(cmd[0], str(py))
            self.assertTrue(cmd[5].endswith("gnm_worker_boot.py"))

            summary = gnm_face_readiness_summary(mode="fit", root=root)
            self.assertTrue(summary["ready"])
            self.assertEqual(summary["jax_backend"], "cuda")
            self.assertIn("Quality", summary["text"])

    def test_ui_helpers_and_readiness_missing(self) -> None:
        self.assertEqual(normalize_face_backend("gnm_fast"), "gnm_fast")
        self.assertEqual(normalize_face_backend("gnm_fit"), "gnm_fit")
        self.assertEqual(normalize_face_backend("mediapipe"), "mediapipe")
        self.assertEqual(normalize_face_backend("bogus"), "mediapipe")
        self.assertEqual(normalize_face_backend(None), "mediapipe")
        self.assertEqual(len(FACE_BACKENDS), 3)
        with TemporaryDirectory() as tmp:
            summary = gnm_face_readiness_summary(mode="fast", root=Path(tmp))
            self.assertFalse(summary["ready"])
            self.assertFalse(summary["installed"])
            self.assertIn("./scripts/setup/setup_gnm.sh", summary["text"])

    def test_setup_parser_flags(self) -> None:
        parser = build_setup_parser()
        args = parser.parse_args(
            [
                "--checkpoints-only",
                "--with-glr-large",
                "--ckpt-root",
                "/data/gnm",
                "--cpu-only",
                "--with-tensorflow",
                "--with-mitsuba",
                "--yes",
                "--force",
                "--json",
            ]
        )
        self.assertTrue(args.checkpoints_only)
        self.assertTrue(args.with_glr_large)
        self.assertEqual(args.ckpt_root, "/data/gnm")
        self.assertTrue(args.cpu_only)
        self.assertTrue(args.with_tensorflow)
        self.assertTrue(args.with_mitsuba)
        self.assertTrue(args.yes)
        self.assertTrue(args.force)
        self.assertTrue(args.json)
        args_cuda = parser.parse_args(["--skip-checkpoints", "--cuda-jax"])
        self.assertTrue(args_cuda.skip_checkpoints)
        self.assertTrue(args_cuda.cuda_jax)


@unittest.skipUnless(HAS_NUMPY, "numpy not available in this interpreter")
class GNMConversionAndBridgeTests(unittest.TestCase):
    def test_openxr_channels_unique_68(self) -> None:
        self.assertEqual(len(OPENXR_68_CHANNELS), 68)
        self.assertEqual(len(set(OPENXR_68_CHANNELS)), 68)

    def test_openxr68_to_arkit52_mappings_and_clipping(self) -> None:
        idx = {name: i for i, name in enumerate(OPENXR_68_CHANNELS)}
        c_idx = {name: i for i, name in enumerate(CHANNELS)}
        src = np.zeros((2, 3, 68), dtype=np.float32)
        src[0, 1, idx["tongue_out"]] = 0.72
        src[0, 1, idx["eyes_look_right_l"]] = 0.31
        src[0, 1, idx["eyes_look_left_l"]] = 0.42
        src[0, 1, idx["eyes_look_left_r"]] = 0.53
        src[0, 1, idx["eyes_look_right_r"]] = 0.64
        src[0, 1, idx["jaw_drop"]] = 1.4  # clipped to 1.0
        src[0, 1, idx["inner_brow_raiser_l"]] = 0.2
        src[0, 1, idx["inner_brow_raiser_r"]] = 0.6
        src[0, 1, idx["cheek_puff_l"]] = 0.1
        src[0, 1, idx["cheek_puff_r"]] = 0.5
        src[0, 1, idx["lip_funneler_lb"]] = 0.2
        src[0, 1, idx["lip_funneler_lt"]] = 0.4
        src[0, 1, idx["lip_funneler_rb"]] = 0.6
        src[0, 1, idx["lip_funneler_rt"]] = 0.8
        src[0, 1, idx["lip_pucker_l"]] = 0.3
        src[0, 1, idx["lip_pucker_r"]] = 0.7
        src[0, 1, idx["lip_suck_lb"]] = 0.2
        src[0, 1, idx["lip_suck_rb"]] = 0.6
        src[0, 1, idx["lip_suck_lt"]] = 0.1
        src[0, 1, idx["lip_suck_rt"]] = 0.9
        src[1, 0, idx["jaw_drop"]] = -0.3  # clipped to 0.0

        out = openxr68_to_arkit52(src)
        self.assertEqual(out.shape, (2, 3, 52))
        self.assertEqual(out.dtype, np.float32)
        self.assertAlmostEqual(float(out[0, 1, c_idx["tongueOut"]]), 0.72, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["eyeLookInLeft"]]), 0.31, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["eyeLookOutLeft"]]), 0.42, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["eyeLookInRight"]]), 0.53, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["eyeLookOutRight"]]), 0.64, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["jawOpen"]]), 1.0, places=5)
        self.assertAlmostEqual(float(out[1, 0, c_idx["jawOpen"]]), 0.0, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["browInnerUp"]]), 0.4, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["cheekPuff"]]), 0.3, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["mouthFunnel"]]), 0.5, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["mouthPucker"]]), 0.5, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["mouthRollLower"]]), 0.4, places=5)
        self.assertAlmostEqual(float(out[0, 1, c_idx["mouthRollUpper"]]), 0.5, places=5)

    @unittest.skipUnless(HAS_SCIPY, "scipy not available in this interpreter")
    def test_eye_look_and_eyelid_damping(self) -> None:
        idx = {name: i for i, name in enumerate(OPENXR_68_CHANNELS)}
        xr = np.zeros((1, 2, 68), dtype=np.float32)
        xr[0, 0, idx["eyes_closed_l"]] = 0.0
        xr[0, 1, idx["eyes_closed_l"]] = 0.75  # damp = 0.5
        left_rot = np.array([[[np.deg2rad(12.5), 0.0, 0.0], [np.deg2rad(25.0), 0.0, 0.0]]], dtype=np.float32)
        right_rot = np.array([[[0.0, np.deg2rad(15.0), 0.0], [0.0, -np.deg2rad(35.0), 0.0]]], dtype=np.float32)
        out = apply_eye_look_from_rotations(xr, left_rot, right_rot)
        self.assertEqual(out.shape, (1, 2, 68))
        # Frame 0: left looks down 12.5 / 25 = 0.5; right looks left (inward) 15 / 30 = 0.5
        self.assertAlmostEqual(float(out[0, 0, idx["eyes_look_down_l"]]), 0.5, places=4)
        self.assertAlmostEqual(float(out[0, 0, idx["eyes_look_left_r"]]), 0.5, places=4)
        # Frame 1: left damp = 0.5 -> look_down = 1.0 * 0.5 = 0.5; eyes_closed_l = 0.75 - 0.5*0.5 = 0.5
        self.assertAlmostEqual(float(out[0, 1, idx["eyes_look_down_l"]]), 0.5, places=4)
        self.assertAlmostEqual(float(out[0, 1, idx["eyes_closed_l"]]), 0.5, places=4)
        # Right looks right (outward) 35 / 35 = 1.0
        self.assertAlmostEqual(float(out[0, 1, idx["eyes_look_right_r"]]), 1.0, places=4)

    @unittest.skipUnless(HAS_SCIPY, "scipy not available in this interpreter")
    def test_rotations_to_livelink_and_csv_writer(self) -> None:
        rots = np.zeros((4, 4, 3), dtype=np.float32)
        rots[1, 1] = [0.1, 0.25, -0.05]  # head
        rots[1, 2] = [0.05, -0.1, 0.0]  # left_eye
        rots[1, 3] = [-0.05, 0.1, 0.0]  # right_eye
        ll_rots = rotations_to_livelink_euler(rots)
        self.assertEqual(ll_rots.shape, (4, 9))
        self.assertGreater(abs(float(ll_rots[1, 0])), 0.1)  # HeadYaw
        self.assertGreater(abs(float(ll_rots[1, 3])), 0.05)  # LeftEyeYaw

        arkit = np.zeros((4, 52), dtype=np.float32)
        t_idx = CHANNELS.index("tongueOut")
        arkit[1, t_idx] = 0.65
        arkit[2, t_idx] = 0.11  # invalid frame -> should hold frame 1
        valid = np.array([False, True, False, True], dtype=bool)
        with TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "out.csv"
            write_gnm_livelink_csv(csv_path, arkit, ll_rots, valid, fps=30.0)
            rows = list(csv.reader(csv_path.open("r", encoding="utf-8")))
            self.assertEqual(tuple(rows[0]), LIVE_LINK_HEADER)
            self.assertEqual(len(rows), 5)
            tongue_col = LIVE_LINK_HEADER.index("TongueOut")
            head_yaw_col = LIVE_LINK_HEADER.index("HeadYaw")
            self.assertEqual(int(rows[1][1]), 61)
            self.assertAlmostEqual(float(rows[1][tongue_col]), 0.0, places=5)
            self.assertAlmostEqual(float(rows[2][tongue_col]), 0.65, places=5)
            self.assertAlmostEqual(float(rows[3][tongue_col]), 0.65, places=5)  # held gap
            self.assertAlmostEqual(float(rows[4][tongue_col]), 0.0, places=5)
            self.assertAlmostEqual(float(rows[2][head_yaw_col]), float(ll_rots[1, 0]), places=5)
            self.assertAlmostEqual(float(rows[3][head_yaw_col]), float(ll_rots[1, 0]), places=5)

    def _make_synthetic_project(
        self,
        root: Path,
        *,
        frames: int = 6,
        fps: float = 30.0,
        model: str = "exmr",
        people: list[dict] | None = None,
    ) -> None:
        (root / "input.mp4").write_bytes(b"fake-mp4")
        manifest = {
            "frames": frames,
            "fps": fps,
            "start": 0.0,
            "width": 640,
            "height": 480,
            "pipeline": {"model": model},
        }
        (root / "project.json").write_text(json.dumps(manifest), encoding="utf-8")
        if people is not None:
            stat = (root / "input.mp4").stat()
            for person in people:
                pdir = root / person["preview"]
                pdir.mkdir(parents=True, exist_ok=True)
                np.savez_compressed(
                    pdir / "tracking.npz",
                    boxes=np.tile(np.array([[100, 50, 300, 400]], dtype=np.float32), (frames, 1)),
                    observed=np.ones((frames,), dtype=bool),
                )
            (root / "people.json").write_text(
                json.dumps({"version": 1, "input": [stat.st_size, stat.st_mtime_ns], "people": people}),
                encoding="utf-8",
            )

    def _make_gnm_npz(self, path: Path, ids: list[int], frames: int, mode: str = "fast") -> None:
        n = len(ids)
        arkit = np.zeros((n, frames, 52), dtype=np.float32)
        t_idx = CHANNELS.index("tongueOut")
        j_idx = CHANNELS.index("jawOpen")
        for s in range(n):
            arkit[s, :, t_idx] = 0.25 + 0.15 * s
            arkit[s, :, j_idx] = 0.4 + 0.1 * s
        ll_rots = np.zeros((n, frames, 9), dtype=np.float32)
        ll_rots[:, :, 0] = 0.2
        valid = np.ones((n, frames), dtype=bool)
        np.savez_compressed(
            path,
            ids=np.asarray(ids, dtype=np.int32),
            valid=valid,
            arkit52=arkit,
            livelink_rotations=ll_rots,
            mode=np.asarray(mode),
            arkit_names=np.asarray(CHANNELS),
        )

    def test_bridge_single_and_multi_person_without_mediapipe(self) -> None:
        cases = [
            ("exmr", None, "smplx", 10475, [1], None),
            ("flowhmr", "smplh", "smplh", 6890, [1], None),
            (
                "gemx",
                None,
                "soma",
                18056,
                [1, 2],
                [
                    {"id": 1, "name": "A", "color": "#b5b5b5", "preview": "p1"},
                    {"id": 2, "name": "B", "color": "#33aa88", "preview": "p2"},
                ],
            ),
        ]
        for model, body_model, expected_binding, expected_verts, ids, people in cases:
            with self.subTest(model=model, binding=expected_binding), TemporaryDirectory() as tmp:
                base = Path(tmp)
                proj = base / "proj"
                proj.mkdir()
                self._make_synthetic_project(proj, frames=6, model=model, people=people)
                gnm_npz = base / "gnm_face.npz"
                self._make_gnm_npz(gnm_npz, ids=ids, frames=6, mode="fit")

                with patch("mocap.face_runtime.cached_canonical", side_effect=FileNotFoundError("no mediapipe")):
                    res = bridge_gnm_to_project(gnm_npz, proj, body_model=body_model, write_sidecars=True)

                self.assertTrue(res["ok"])
                self.assertEqual(res["binding_type"], expected_binding)
                self.assertTrue(res["fallback_binding"])
                self.assertEqual(res["face_backend"], "gnm_fit")

                archive = FaceArchive(proj, verify=True)
                self.assertEqual(archive.ids, ids)
                self.assertEqual(archive.channels, CHANNELS)
                self.assertEqual(archive.binding_type, expected_binding)
                self.assertEqual(archive.indices.shape, (len(POINTS), 3))
                self.assertGreaterEqual(int(archive.indices.min()), 0)
                self.assertLess(int(archive.indices.max()), expected_verts)
                np.testing.assert_allclose(archive.weights.sum(axis=1), 1.0, atol=1e-6)

                ch, weights = character_weights(proj, smooth=False)
                self.assertEqual(ch, CHANNELS)
                self.assertEqual(weights.shape, (6, 52))
                self.assertGreater(float(weights[:, CHANNELS.index("tongueOut")].max()), 0.2)

                state = json.loads((proj / "project.json").read_text(encoding="utf-8"))
                sidecar_dest = base / "export.csv"
                written = write_sidecar(sidecar_dest, archive, proj, state, 0, False, "Person 1")
                self.assertTrue(written.is_file())
                rows = list(csv.reader(written.open("r", encoding="utf-8")))
                self.assertEqual(tuple(rows[0]), LIVE_LINK_HEADER)
                self.assertGreater(float(rows[1][LIVE_LINK_HEADER.index("TongueOut")]), 0.2)

                for pid in ids:
                    self.assertTrue((proj / f"gnm_face_person_{pid}_livelink.csv").is_file())


if __name__ == "__main__":
    unittest.main()
