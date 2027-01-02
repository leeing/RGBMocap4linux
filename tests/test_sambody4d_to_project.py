"""Tests for tools/sambody4d_to_project.py and .github/workflows/linux-ci.yml."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from mocap import motion_tools, project_workspace
from tools import sambody4d_to_project as bridge

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "linux-ci.yml"


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _make_sample_arrays(
    frames: int = 10,
    *,
    fps: float = 30.0,
    betas_shape: tuple[int, ...] = (10,),
    joints_3d: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    if betas_shape == (10,):
        betas = np.linspace(-0.5, 0.5, 10, dtype=np.float32)
    else:
        base = np.linspace(-0.5, 0.5, 10, dtype=np.float32)
        betas = np.broadcast_to(base[None, :], (frames, 10)).copy()

    arrays: dict[str, np.ndarray] = {
        "fps": np.float32(fps),
        "global_orient": np.zeros((frames, 3), dtype=np.float32),
        "body_pose": np.zeros((frames, 63), dtype=np.float32),
        "transl": np.zeros((frames, 3), dtype=np.float32),
        "betas": betas,
    }
    if joints_3d is not None:
        arrays["joints_3d"] = joints_3d.astype(np.float32)
    return arrays


class SamBody4DToProjectTests(unittest.TestCase):
    def test_discover_smpl_tracks_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Direct .npz file
            direct = root / "track_7_smpl.npz"
            np.savez(direct, **_make_sample_arrays(3))
            self.assertEqual(bridge.discover_smpl_tracks(direct), [(7, direct.resolve())])

            # 2. Root track_*_smpl.npz files
            t2 = root / "track_2_smpl.npz"
            np.savez(t2, **_make_sample_arrays(3))
            self.assertEqual(
                bridge.discover_smpl_tracks(root),
                [(2, t2.resolve()), (7, direct.resolve())],
            )

            # 3. smpl_export/ takes precedence over root
            export_dir = root / "smpl_export"
            export_dir.mkdir()
            e3 = export_dir / "track_3_smpl.npz"
            e1 = export_dir / "track_1_smpl.npz"
            np.savez(e3, **_make_sample_arrays(3))
            np.savez(e1, **_make_sample_arrays(3))
            self.assertEqual(
                bridge.discover_smpl_tracks(root),
                [(1, e1.resolve()), (3, e3.resolve())],
            )

    def test_estimate_static_conf_logits(self) -> None:
        frames = 12
        fps = 30.0
        joints = np.zeros((frames, 22, 3), dtype=np.float32)
        # Left ankle (7) and left foot (10) stay stationary; right ankle (8) & foot (11) move at 1.2 m/s
        t = np.arange(frames, dtype=np.float32) / fps
        joints[:, 8, 0] = t * 1.2
        joints[:, 11, 0] = t * 1.2

        logits = bridge.estimate_static_conf_logits(joints, frames, fps)
        self.assertEqual(logits.shape, (1, frames, 6))
        self.assertEqual(logits.dtype, np.float32)
        probs = _sigmoid(logits[0])

        # Channels: [L_Ankle, L_Foot, R_Ankle, R_Foot, L_Wrist, R_Wrist]
        self.assertTrue(np.all(probs[:, 0] > 0.8))
        self.assertTrue(np.all(probs[:, 1] > 0.8))
        self.assertTrue(np.all(probs[:, 2] < 0.2))
        self.assertTrue(np.all(probs[:, 3] < 0.2))

        # Missing joints or <22 joints return zeros
        zeros_none = bridge.estimate_static_conf_logits(None, frames, fps)
        self.assertEqual(zeros_none.shape, (1, frames, 6))
        self.assertEqual(zeros_none.dtype, np.float32)
        self.assertTrue(np.all(zeros_none == 0.0))

        zeros_short = bridge.estimate_static_conf_logits(
            np.zeros((frames, 21, 3), dtype=np.float32),
            frames,
            fps,
        )
        self.assertEqual(zeros_short.shape, (1, frames, 6))
        self.assertTrue(np.all(zeros_short == 0.0))

    def test_build_smplx_payload_broadcast_and_validation(self) -> None:
        frames = 8
        joints = np.zeros((frames, 22, 3), dtype=np.float32)
        raw = _make_sample_arrays(frames=frames, betas_shape=(10,), joints_3d=joints)

        payload = bridge.build_smplx_payload(raw)
        self.assertEqual(payload["source_model"], "sambody4d")
        self.assertEqual(payload["net_outputs"]["static_conf_logits"].shape, (1, frames, 6))
        for block_name in ("smpl_params_global", "smpl_params_incam"):
            block = payload[block_name]
            self.assertEqual(block["global_orient"].shape, (frames, 3))
            self.assertEqual(block["body_pose"].shape, (frames, 63))
            self.assertEqual(block["transl"].shape, (frames, 3))
            self.assertEqual(block["betas"].shape, (frames, 10))
            np.testing.assert_allclose(block["betas"], np.broadcast_to(raw["betas"][None, :], (frames, 10)))
            self.assertEqual(block["left_hand_pose"].shape, (frames, 45))
            self.assertEqual(block["right_hand_pose"].shape, (frames, 45))
            self.assertTrue(np.all(block["left_hand_pose"] == 0.0))
            self.assertTrue(np.all(block["right_hand_pose"] == 0.0))

        # Reject NaN and Inf cleanly
        for bad_val in (np.nan, np.inf, -np.inf):
            bad_pose = _make_sample_arrays(frames=frames)
            bad_pose["body_pose"][2, 5] = bad_val
            with self.assertRaises(ValueError):
                bridge.build_smplx_payload(bad_pose)

            bad_betas = _make_sample_arrays(frames=frames)
            bad_betas["betas"][0] = bad_val
            with self.assertRaises(ValueError):
                bridge.build_smplx_payload(bad_betas)

    def test_convert_sambody4d_to_project_end_to_end_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "sambody_out"
            export_dir = src_dir / "smpl_export"
            export_dir.mkdir(parents=True)

            frames = 15
            fps = 25.0
            joints = np.zeros((frames, 22, 3), dtype=np.float32)
            npz_path = export_dir / "track_1_smpl.npz"
            np.savez(npz_path, **_make_sample_arrays(frames=frames, fps=fps, joints_3d=joints))

            fake_video = src_dir / "clip.mp4"
            fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            (src_dir / "sambody4d_summary.json").write_text(
                json.dumps({"video": "clip.mp4"}),
                encoding="utf-8",
            )

            captured: list[dict] = []

            def fake_writer(path: Path, payload: dict) -> None:
                captured.append(payload)
                Path(path).write_bytes(b"fake-pt-payload:" + str(len(payload)).encode("ascii"))

            out_proj = root / "demo_project"
            summary = bridge.convert_sambody4d_to_project(
                src_dir,
                out_proj,
                tensor_writer=fake_writer,
            )

            self.assertEqual(summary["status"], "complete")
            self.assertEqual(summary["track_id"], 1)
            self.assertEqual(summary["frames"], frames)
            self.assertEqual(summary["fps"], fps)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["source_model"], "sambody4d")
            self.assertTrue((out_proj / "input.mp4").is_file())
            self.assertTrue((out_proj / "gvhmr" / "input.mp4").is_file())
            self.assertTrue((out_proj / "gvhmr" / "hmr4d_results.pt").is_file())
            self.assertTrue((out_proj / "gvhmr" / "initial_sources.json").is_file())

            # Validate against real mocap workspace & motion_tools checks
            workspace_state = project_workspace.read(out_proj)
            self.assertEqual(workspace_state["workspace_version"], project_workspace.VERSION)
            self.assertEqual(workspace_state["active_model"], "gvhmr")
            self.assertEqual(workspace_state["media"], "input.mp4")
            take_dir = out_proj / "gvhmr"
            self.assertEqual(motion_tools.require_supported_project(take_dir).key, "gvhmr")
            self.assertTrue(motion_tools.result_is_current(take_dir, "initial"))
            self.assertEqual(project_workspace.root_for(take_dir), out_proj.resolve())
            self.assertEqual(project_workspace.model_project(out_proj, "gvhmr"), take_dir.resolve())

            # Refuse overwrite when overwrite=False
            with self.assertRaises(FileExistsError):
                bridge.convert_sambody4d_to_project(
                    src_dir,
                    out_proj,
                    overwrite=False,
                    tensor_writer=fake_writer,
                )

            # Succeed when overwrite=True and keep initial_sources.json current
            summary2 = bridge.convert_sambody4d_to_project(
                src_dir,
                out_proj,
                fps=30.0,
                overwrite=True,
                tensor_writer=fake_writer,
            )
            self.assertEqual(summary2["fps"], 30.0)
            self.assertTrue(motion_tools.result_is_current(take_dir, "initial"))

            # Verify touching hmr4d_results.pt invalidates result_is_current
            tensor_file = take_dir / "hmr4d_results.pt"
            st = tensor_file.stat()
            os.utime(tensor_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            self.assertFalse(motion_tools.result_is_current(take_dir, "initial"))

    def test_cli_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "tools" / "sambody4d_to_project.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in ("--from-dir", "--output-project", "--track", "--video", "--fps", "--overwrite", "--json"):
            self.assertIn(flag, proc.stdout)

    def test_linux_ci_workflow_structure(self) -> None:
        self.assertTrue(CI_WORKFLOW.is_file(), f"Missing {CI_WORKFLOW}")
        raw_bytes = CI_WORKFLOW.read_bytes()
        self.assertNotIn(b"\r", raw_bytes, "linux-ci.yml must use LF line endings")
        text = raw_bytes.decode("utf-8")

        try:
            import yaml
        except ImportError:
            yaml = None

        if yaml is not None:
            doc = yaml.safe_load(text)
            self.assertIsInstance(doc, dict)
            # PyYAML may parse bare `on` as boolean True (YAML 1.1)
            triggers = doc.get("on", doc.get(True))
            self.assertIsInstance(triggers, dict)
            self.assertIn("linux-port", triggers["push"]["branches"])
            self.assertIn("feature/**", triggers["push"]["branches"])
            self.assertIn("fix/**", triggers["push"]["branches"])
            self.assertIn("linux-port", triggers["pull_request"]["branches"])
            self.assertIn("workflow_dispatch", triggers)
            self.assertEqual(doc["permissions"], {"contents": "read"})
            self.assertTrue(doc["concurrency"]["cancel-in-progress"])
            self.assertIn("shell-and-docs", doc["jobs"])
            self.assertIn("python-tests", doc["jobs"])
            shell_steps = "\n".join(s.get("run", "") for s in doc["jobs"]["shell-and-docs"]["steps"])
            py_steps = "\n".join(s.get("run", "") for s in doc["jobs"]["python-tests"]["steps"])
        else:
            for needle in (
                "workflow_dispatch:",
                "contents: read",
                "cancel-in-progress: true",
                "shell-and-docs:",
                "python-tests:",
                "- linux-port",
                "'feature/**'",
                "'fix/**'",
            ):
                self.assertIn(needle, text)
            self.assertIsNotNone(re.search(r"^\s*push:", text, re.MULTILINE))
            self.assertIsNotNone(re.search(r"^\s*pull_request:", text, re.MULTILINE))
            shell_steps = text
            py_steps = text

        for check in ("bash -n", "shellcheck -S error", "scripts/cloud/colab_deploy.sh", "flow_soma", "mose3", "gemx"):
            self.assertIn(check, shell_steps)
        for test_mod in (
            "tests/test_linux_port_fixes.py",
            "tests/test_web_kiosk.py",
            "tests/test_web_portal_and_gpu_diag.py",
            "tests/test_file_bridge_and_watch.py",
            "tests/test_colab_sync_and_cli.py",
            "tests/test_sambody4d.py",
            "tests/test_sambody4d_to_project.py",
            "--ignore=tests/test_first_person.py",
            "WEIGHT_PACK_KEYS",
            "mocap.cache_compat",
        ):
            self.assertIn(test_mod, py_steps)


if __name__ == "__main__":
    unittest.main()
