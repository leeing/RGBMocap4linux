"""Pure-CPU unit tests for SAM-Body4D GUI helpers and worker boot entrypoint."""
from __future__ import annotations

import builtins
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap import sambody4d_runtime, sambody4d_ui
import sambody4d_gui_worker_boot as worker_boot

EXPECTED_READINESS_KEYS = {
    "ready",
    "title",
    "detail",
    "tooltip",
    "runtime_installed",
    "checkpoints_ready",
    "mhr2smpl_ready",
    "smpl_model_ready",
    "missing",
}


def _touch(path: Path, data: bytes = b"ok") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _setup_fake_install(
    root: Path,
    *,
    runtime: bool = True,
    public_core: bool = True,
    public_occ: bool = True,
    gated: bool = True,
    mhr2smpl_weights: bool = True,
    smpl_model: bool = True,
) -> Path:
    ckpt_root = root / "models" / "sambody4d"
    engine = root / "third_party" / "sam-body4d"
    _touch(engine / "scripts" / "offline_app.py", b"# stub\n")
    py = root / "runtime_sambody4d" / "bin" / "python"
    _touch(py, b"#!/bin/sh\n")

    if runtime:
        receipt = {
            "version": sambody4d_runtime.PROFILE_VERSION,
            "python": str(py.resolve()),
            "engine": str(engine.resolve()),
            "ckpt_root": str(ckpt_root.resolve()),
            "cuda_verified": True,
            "gpu_name": "Test GPU",
            "compute_capability": "8.6",
            "packages": {},
        }
        receipt_path = root / ".setup" / "sambody4d-runtime.json"
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    for spec in sambody4d_runtime.CHECKPOINTS:
        include = (
            gated
            if spec.gated
            else (public_occ if spec.occlusion_only else public_core)
        )
        if not include:
            continue
        target = ckpt_root / spec.rel_path
        if spec.is_dir:
            _touch(target / ".complete", b"done")
        else:
            _touch(target, b"weights")

    if mhr2smpl_weights:
        for fname in ("best_model.pth", "sample_idx.npy", "mhr2smpl_mapping.npz"):
            _touch(ckpt_root / "mhr2smpl" / fname, b"asset")

    if smpl_model:
        _touch(root / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl", b"smpl")

    return ckpt_root


def _fake_mhr2smpl_module(ckpt_root: Path, root: Path) -> types.ModuleType:
    mod = types.ModuleType("mocap.sambody4d_mhr2smpl")

    def mhr2smpl_ready(ckpt_root: str | Path | None = None, *, root: Path = ROOT) -> dict:
        base = Path(ckpt_root) / "mhr2smpl"
        files = {
            "model": base / "best_model.pth",
            "sample_idx": base / "sample_idx.npy",
            "mapping": base / "mhr2smpl_mapping.npz",
        }
        missing = [k for k, p in files.items() if not (p.is_file() and p.stat().st_size > 0)]
        smpl_path = Path(root) / "models" / "body_models" / "smpl" / "SMPL_NEUTRAL.pkl"
        smpl_ok = smpl_path.is_file() and smpl_path.stat().st_size > 0
        return {
            "dir": str(base),
            "files": {k: str(v) for k, v in files.items()},
            "missing": missing,
            "weights_ready": len(missing) == 0,
            "smpl_model": str(smpl_path.resolve()) if smpl_ok else None,
            "ready": len(missing) == 0 and smpl_ok,
        }

    mod.mhr2smpl_ready = mhr2smpl_ready  # type: ignore[attr-defined]
    return mod


class TestSAMBody4DOptions(unittest.TestCase):
    def test_defaults_and_malformed_inputs(self) -> None:
        self.assertEqual(sambody4d_ui.sambody4d_options_dict(None), sambody4d_ui.DEFAULTS)
        self.assertEqual(sambody4d_ui.sambody4d_options_dict("invalid"), sambody4d_ui.DEFAULTS)
        self.assertEqual(sambody4d_ui.sambody4d_options_dict([1, 2, 3]), sambody4d_ui.DEFAULTS)

    def test_clamping_and_coercion(self) -> None:
        self.assertEqual(
            sambody4d_ui.sambody4d_options_dict(
                {
                    "batch_size": 0,
                    "occlusion_recovery": 1,
                    "track_id": -5,
                    "export_blend": "yes",
                    "export_sidecars": 0,
                }
            ),
            {
                "batch_size": 1,
                "occlusion_recovery": True,
                "track_id": 0,
                "export_blend": True,
                "export_sidecars": False,
            },
        )
        self.assertEqual(
            sambody4d_ui.sambody4d_options_dict(
                {
                    "batch_size": 256,
                    "track_id": 99,
                    "occlusion_recovery": False,
                }
            ),
            {
                "batch_size": 64,
                "occlusion_recovery": False,
                "track_id": 16,
                "export_blend": False,
                "export_sidecars": False,
            },
        )
        self.assertEqual(
            sambody4d_ui.sambody4d_options_dict(
                {
                    "batch_size": True,
                    "track_id": "not-an-int",
                }
            ),
            sambody4d_ui.DEFAULTS,
        )

    def test_import_without_pyside6(self) -> None:
        with mock.patch.dict(sys.modules, {"PySide6": None}):
            opts = sambody4d_ui.sambody4d_options_dict({"batch_size": 8})
        self.assertEqual(opts["batch_size"], 8)


class TestSAMBody4DReadinessSummary(unittest.TestCase):
    def _summary(self, root: Path, ckpt_root: Path, *, occlusion: bool = False) -> dict:
        fake_mod = _fake_mhr2smpl_module(ckpt_root, root)
        with mock.patch.dict(sys.modules, {"mocap.sambody4d_mhr2smpl": fake_mod}):
            with mock.patch.dict("os.environ", {"RGB_MOCAP_DATA": str(root)}, clear=False):
                return sambody4d_ui.sambody4d_readiness_summary(
                    occlusion_recovery=occlusion,
                    root=root,
                    ckpt_root=ckpt_root,
                )

    def test_runtime_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, runtime=False)
            res = self._summary(root, ckpt_root)
            self.assertEqual(set(res.keys()), EXPECTED_READINESS_KEYS)
            self.assertFalse(res["ready"])
            self.assertFalse(res["runtime_installed"])
            self.assertTrue(res["checkpoints_ready"])
            self.assertTrue(res["mhr2smpl_ready"])
            self.assertTrue(res["smpl_model_ready"])
            self.assertTrue(any("./scripts/setup/setup_sambody4d.sh" in m for m in res["missing"]))

    def test_gated_checkpoints_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, gated=False)
            res = self._summary(root, ckpt_root)
            self.assertFalse(res["ready"])
            self.assertTrue(res["runtime_installed"])
            self.assertFalse(res["checkpoints_ready"])
            self.assertTrue(res["mhr2smpl_ready"])
            self.assertTrue(res["smpl_model_ready"])
            self.assertTrue(any("facebook/sam3" in m and "gated" in m.lower() for m in res["missing"]))

    def test_public_core_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, public_core=False)
            res = self._summary(root, ckpt_root)
            self.assertFalse(res["ready"])
            self.assertFalse(res["checkpoints_ready"])
            self.assertTrue(any("--checkpoints-only" in m for m in res["missing"]))

    def test_occlusion_only_required_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, public_occ=False)
            res_off = self._summary(root, ckpt_root, occlusion=False)
            self.assertTrue(res_off["ready"])
            self.assertTrue(res_off["checkpoints_ready"])
            self.assertEqual(res_off["missing"], [])

            res_on = self._summary(root, ckpt_root, occlusion=True)
            self.assertFalse(res_on["ready"])
            self.assertFalse(res_on["checkpoints_ready"])
            self.assertTrue(any("diffusion_vas_mask" in m for m in res_on["missing"]))

    def test_mhr2smpl_weights_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, mhr2smpl_weights=False)
            res = self._summary(root, ckpt_root)
            self.assertFalse(res["ready"])
            self.assertTrue(res["runtime_installed"])
            self.assertTrue(res["checkpoints_ready"])
            self.assertFalse(res["mhr2smpl_ready"])
            self.assertTrue(res["smpl_model_ready"])
            self.assertTrue(any("--mhr2smpl-only" in m for m in res["missing"]))

    def test_smpl_model_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root, smpl_model=False)
            res = self._summary(root, ckpt_root)
            self.assertFalse(res["ready"])
            self.assertTrue(res["runtime_installed"])
            self.assertTrue(res["checkpoints_ready"])
            self.assertTrue(res["mhr2smpl_ready"])
            self.assertFalse(res["smpl_model_ready"])
            self.assertTrue(any("models import smpl" in m for m in res["missing"]))

    def test_fully_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root)
            for occ in (False, True):
                res = self._summary(root, ckpt_root, occlusion=occ)
                self.assertEqual(set(res.keys()), EXPECTED_READINESS_KEYS)
                self.assertTrue(res["ready"])
                self.assertTrue(res["runtime_installed"])
                self.assertTrue(res["checkpoints_ready"])
                self.assertTrue(res["mhr2smpl_ready"])
                self.assertTrue(res["smpl_model_ready"])
                self.assertEqual(res["missing"], [])

    def test_mhr2smpl_import_error_fallback(self) -> None:
        real_import = builtins.__import__

        def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "sambody4d_mhr2smpl" or (
                level > 0 and fromlist and "mhr2smpl_ready" in fromlist
            ):
                raise ImportError("simulated missing numpy")
            return real_import(name, globals, locals, fromlist, level)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ckpt_root = _setup_fake_install(root)
            with mock.patch("builtins.__import__", side_effect=blocked_import):
                with mock.patch.dict("os.environ", {"RGB_MOCAP_DATA": str(root)}, clear=False):
                    res = sambody4d_ui.sambody4d_readiness_summary(
                        occlusion_recovery=True,
                        root=root,
                        ckpt_root=ckpt_root,
                    )
            self.assertTrue(res["ready"])
            self.assertTrue(res["mhr2smpl_ready"])
            self.assertTrue(res["smpl_model_ready"])


class TestSAMBody4DGuiWorkerBoot(unittest.TestCase):
    def _run_boot(
        self,
        request: dict,
        *,
        run_mock: mock.MagicMock,
        mhr_mock: mock.MagicMock,
        proj_mock: mock.MagicMock,
    ) -> tuple[int, list[tuple[str, dict]]]:
        events: list[tuple[str, dict]] = []

        def emit_fn(kind: str, **payload) -> None:
            events.append((kind, payload))

        fake_pipeline = types.ModuleType("mocap.sambody4d_pipeline")
        fake_pipeline.run_sambody4d = run_mock  # type: ignore[attr-defined]
        fake_mhr = types.ModuleType("mocap.sambody4d_mhr2smpl")
        fake_mhr.export_sambody4d_smpl = mhr_mock  # type: ignore[attr-defined]
        fake_proj = types.ModuleType("tools.sambody4d_to_project")
        fake_proj.convert_sambody4d_to_project = proj_mock  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            req_path = Path(tmp) / "request.json"
            req_path.write_text(json.dumps(request), encoding="utf-8")
            with mock.patch.dict(
                sys.modules,
                {
                    "mocap.sambody4d_pipeline": fake_pipeline,
                    "mocap.sambody4d_mhr2smpl": fake_mhr,
                    "tools.sambody4d_to_project": fake_proj,
                },
            ):
                code = worker_boot.main(["--request", str(req_path)], emit_fn=emit_fn)
        return code, events

    def test_happy_path_with_exports_and_explicit_track(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            raw = ws / "sambody4d_raw"
            video = Path(tmp) / "clip.mp4"
            blend_expected = raw / "sambody4d_4d.blend"
            tracks = [{"track_id": 3, "rows": 10}]

            run_mock = mock.MagicMock(
                return_value={
                    "output_dir": str(raw),
                    "tracks": tracks,
                    "blend_path": str(blend_expected),
                }
            )
            mhr_mock = mock.MagicMock(
                return_value={
                    "tracks": [
                        {
                            "track_id": 3,
                            "bvh_file": str(raw / "smpl_export" / "track_3.bvh"),
                            "fbx_file": str(raw / "smpl_export" / "track_3.fbx"),
                        }
                    ]
                }
            )
            proj_mock = mock.MagicMock(return_value={"track_id": 3})

            code, events = self._run_boot(
                {
                    "video": str(video),
                    "root": str(ws),
                    "raw_dir": str(raw),
                    "start": 1.25,
                    "end": 4.5,
                    "batch_size": 8,
                    "occlusion_recovery": True,
                    "track_id": 3,
                    "export_blend": True,
                    "export_bvh": True,
                    "export_fbx": True,
                    "ckpt_root": "/custom/ckpts",
                    "overwrite": True,
                },
                run_mock=run_mock,
                mhr_mock=mhr_mock,
                proj_mock=proj_mock,
            )

            self.assertEqual(code, 0)
            self.assertEqual(
                [kind for kind, _ in events],
                ["progress", "progress", "progress", "info", "sambody4d_ready", "complete"],
            )
            self.assertEqual([(e[1]["current"], e[1]["total"]) for e in events[:3]], [(1, 4), (2, 4), (3, 4)])

            run_mock.assert_called_once_with(
                str(video),
                output_dir=raw.resolve(),
                start=1.25,
                end=4.5,
                batch_size=8,
                occlusion_recovery=True,
                ckpt_root="/custom/ckpts",
                export_blend=blend_expected.resolve(),
                root=worker_boot.ROOT,
            )
            mhr_mock.assert_called_once_with(
                raw.resolve(),
                write_bvh_file=True,
                write_fbx_file=True,
                tracks=[3],
                ckpt_root="/custom/ckpts",
                root=worker_boot.ROOT,
            )
            proj_mock.assert_called_once_with(
                raw.resolve(),
                ws.resolve(),
                track_id=3,
                video_path=str(video),
                overwrite=True,
            )

            info_msg = events[3][1]["message"]
            self.assertIn(str(raw.resolve()), info_msg)
            self.assertIn("track_3.bvh", info_msg)
            self.assertIn("track_3.fbx", info_msg)
            self.assertIn("sambody4d_4d.blend", info_msg)

            ready = events[4][1]
            self.assertEqual(ready["root"], str(ws.resolve()))
            self.assertEqual(ready["project"], str((ws / "gvhmr").resolve()))
            self.assertEqual(ready["result"], "initial")
            self.assertEqual(ready["raw_dir"], str(raw.resolve()))
            self.assertEqual(ready["tracks"], tracks)

            complete = events[5][1]
            self.assertEqual(complete["stage"], "sambody4d_reconstruct")
            self.assertEqual(complete["output"], str(ws.resolve()))
            self.assertFalse(complete["cached"])
            self.assertIsInstance(complete["elapsed"], float)

    def test_track_id_zero_maps_to_none_and_no_blend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            raw = ws / "sambody4d_raw"
            video = Path(tmp) / "clip.mp4"

            run_mock = mock.MagicMock(
                return_value={"output_dir": str(raw), "tracks": [{"track_id": 1}], "blend_path": None}
            )
            mhr_mock = mock.MagicMock(return_value={"tracks": [{"track_id": 1}]})
            proj_mock = mock.MagicMock(return_value={"track_id": 1})

            code, events = self._run_boot(
                {
                    "video": str(video),
                    "root": str(ws),
                    "raw_dir": str(raw),
                    "track_id": 0,
                    "export_blend": False,
                    "export_bvh": False,
                    "export_fbx": False,
                },
                run_mock=run_mock,
                mhr_mock=mhr_mock,
                proj_mock=proj_mock,
            )

            self.assertEqual(code, 0)
            self.assertIsNone(run_mock.call_args.kwargs["export_blend"])
            self.assertIsNone(mhr_mock.call_args.kwargs["tracks"])
            self.assertIsNone(proj_mock.call_args.kwargs["track_id"])
            self.assertEqual(events[-1][0], "complete")

    def test_failure_emits_failed_event_and_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            raw = ws / "sambody4d_raw"
            video = Path(tmp) / "clip.mp4"

            run_mock = mock.MagicMock(return_value={"output_dir": str(raw), "tracks": []})
            mhr_mock = mock.MagicMock(side_effect=RuntimeError("converter boom"))
            proj_mock = mock.MagicMock()

            code, events = self._run_boot(
                {"video": str(video), "root": str(ws), "raw_dir": str(raw)},
                run_mock=run_mock,
                mhr_mock=mhr_mock,
                proj_mock=proj_mock,
            )

            self.assertEqual(code, 1)
            proj_mock.assert_not_called()
            self.assertEqual([kind for kind, _ in events], ["progress", "progress", "failed"])
            self.assertEqual(events[-1][1]["stage"], "sambody4d_reconstruct")
            self.assertIn("converter boom", events[-1][1]["message"])


if __name__ == "__main__":
    unittest.main()
