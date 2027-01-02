from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mocap.models import BY_KEY
from tools import colab_sync, linux_cli


class TestColabSync(unittest.TestCase):
    def test_all_weight_pack_keys_exist_in_models_registry(self) -> None:
        missing = []
        for pack, keys in colab_sync.WEIGHT_PACK_KEYS.items():
            for key in keys:
                if key not in BY_KEY:
                    missing.append((pack, key))
        self.assertEqual(missing, [], f"Unknown model key(s) in WEIGHT_PACK_KEYS: {missing}")

    def test_parse_algos_new_algorithms(self) -> None:
        algos = colab_sync.parse_algos(
            ["flow_soma,soma_x", "mose3", "gemx", "prompthmr,phmr", "mamma", "vidihand2"]
        )
        self.assertEqual(
            algos,
            ["flow_soma", "soma_x", "mose3", "gemx", "prompthmr", "phmr", "mamma", "vidihand2"],
        )

    def test_needed_runtime_modules_and_weight_packs(self) -> None:
        cases = [
            ("flow_soma", ["shared", "flow"], ["common", "sam3d_body", "flow_soma"]),
            ("soma_x", ["shared", "flow"], ["common", "sam3d_body", "flow_soma"]),
            ("mose3", ["shared", "exmr", "mose3"], ["mose3"]),
            ("gemx", ["shared", "exmr", "gemx"], ["gemx"]),
            ("prompthmr", ["shared", "prompthmr"], ["prompthmr"]),
            ("phmr", ["shared", "prompthmr"], ["prompthmr"]),
            ("mamma", ["shared", "mamma"], ["mamma"]),
            ("vidihand2", ["shared", "flow", "vidihand2"], ["vidihand2"]),
        ]
        for algo, exp_mods, exp_packs in cases:
            with self.subTest(algo=algo):
                self.assertEqual(colab_sync.needed_runtime_modules([algo]), exp_mods)
                self.assertEqual(colab_sync.needed_weight_packs([algo]), exp_packs)
                self.assertEqual(
                    colab_sync.needed_weight_packs([algo], with_vggt_commercial=True),
                    [*exp_packs, "vggt_commercial"],
                )

    def test_module_hash_paths_and_presence_for_new_modules(self) -> None:
        for mod in ("mose3", "gemx", "prompthmr", "mamma", "vidihand2"):
            with self.subTest(module=mod):
                h = colab_sync.module_hash(mod)
                self.assertEqual(len(h), 8)
                self.assertEqual(h, colab_sync.module_hash(mod))
                paths = colab_sync.module_paths(mod)
                self.assertIsInstance(paths, list)

        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            (fake_root / "third_party/MoSE3/mose3/models").mkdir(parents=True)
            (fake_root / "third_party/MoSE3/mose3/models/mose3.py").write_text("# stub\n", encoding="utf-8")
            (fake_root / "runtime_gemx/gen1").mkdir(parents=True)
            (fake_root / "runtime_gemx/gen1/pyvenv.cfg").write_text("version_info = 3.12\n", encoding="utf-8")
            (fake_root / ".setup").mkdir(parents=True)
            (fake_root / ".setup/gemx-runtime.json").write_text("{}\n", encoding="utf-8")
            (fake_root / "runtime_prompthmr/gen2").mkdir(parents=True)
            (fake_root / "runtime_prompthmr/gen2/pyvenv.cfg").write_text("version_info = 3.11\n", encoding="utf-8")
            (fake_root / ".setup/prompthmr-runtime.json").write_text("{}\n", encoding="utf-8")
            (fake_root / ".setup/prompthmr-camera-runtime.json").write_text("{}\n", encoding="utf-8")
            (fake_root / "runtime_mamma/gen3").mkdir(parents=True)
            (fake_root / "runtime_mamma/gen3/pyvenv.cfg").write_text("version_info = 3.11\n", encoding="utf-8")
            (fake_root / ".setup/mamma-runtime.json").write_text("{}\n", encoding="utf-8")
            (fake_root / ".setup/vidihand2-source/deadbeef").mkdir(parents=True)

            with mock.patch.object(colab_sync, "ROOT", fake_root):
                for mod in ("mose3", "gemx", "prompthmr", "mamma", "vidihand2"):
                    self.assertTrue(colab_sync.module_present_locally(mod), mod)
                self.assertEqual(colab_sync.module_paths("mose3"), ["third_party/MoSE3"])
                self.assertEqual(colab_sync.module_paths("gemx"), ["runtime_gemx", ".setup/gemx-runtime.json"])
                self.assertEqual(
                    colab_sync.module_paths("prompthmr"),
                    [
                        "runtime_prompthmr",
                        ".setup/prompthmr-runtime.json",
                        ".setup/prompthmr-camera-runtime.json",
                    ],
                )
                self.assertEqual(colab_sync.module_paths("mamma"), ["runtime_mamma", ".setup/mamma-runtime.json"])
                self.assertEqual(colab_sync.module_paths("vidihand2"), [".setup/vidihand2-source"])

                repaired: list[Path] = []
                with mock.patch.object(colab_sync, "repair_venv_symlinks", side_effect=repaired.append):
                    colab_sync._repair_module_venvs("gemx")
                    colab_sync._repair_module_venvs("prompthmr")
                    colab_sync._repair_module_venvs("mamma")
                self.assertEqual(
                    repaired,
                    [
                        fake_root / "runtime_gemx/gen1",
                        fake_root / "runtime_prompthmr/gen2",
                        fake_root / "runtime_mamma/gen3",
                    ],
                )

    def test_plan_json_with_vggt_commercial_and_new_algos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = colab_sync.main(
                    [
                        "plan",
                        "--algo",
                        "flow_soma,mose3,gemx,prompthmr,mamma,vidihand2",
                        "--with-vggt-commercial",
                        "--drive-root",
                        tmp,
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            mod_names = [r["module"] for r in payload["runtime_modules"]]
            pack_names = [w["pack"] for w in payload["weight_packs"]]
            for m in ("shared", "flow", "exmr", "mose3", "gemx", "prompthmr", "mamma", "vidihand2"):
                self.assertIn(m, mod_names)
            for p in ("common", "sam3d_body", "flow_soma", "mose3", "gemx", "prompthmr", "mamma", "vidihand2", "vggt_commercial"):
                self.assertIn(p, pack_names)

    def test_colab_deploy_dry_run_does_not_create_data_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_data_root = Path(tmp) / "should_not_exist" / "mocap_data"
            drive_root = Path(tmp) / "drive_root"
            proc = subprocess.run(
                [
                    "bash",
                    str(ROOT / "scripts" / "cloud" / "colab_deploy.sh"),
                    "--algo",
                    "flow_soma,mose3,gemx,prompthmr,mamma,vidihand2",
                    "--with-vggt-commercial",
                    "--drive-root",
                    str(drive_root),
                    "--data-root",
                    str(missing_data_root),
                    "--dry-run",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(missing_data_root.exists())
            self.assertFalse(missing_data_root.parent.exists())
            self.assertIn("vggt_commercial", proc.stdout)
            self.assertIn("flow_soma", proc.stdout)
            self.assertIn("vidihand2", proc.stdout)


class TestLinuxCliAndScripts(unittest.TestCase):
    def test_shell_scripts_syntax_lf_executable_and_vidihand2_help(self) -> None:
        scripts = ("scripts/setup/setup_vidihand2.sh", "scripts/run/rgbmocap-cli.sh", "scripts/cloud/colab_deploy.sh")
        for name in scripts:
            path = ROOT / name
            with self.subTest(script=name):
                raw = path.read_bytes()
                self.assertNotIn(b"\r", raw, f"{name} contains CRLF line endings")
                mode = path.stat().st_mode
                self.assertTrue(mode & stat.S_IXUSR, f"{name} is not executable")
                proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)

        # Ensure ./scripts/setup/setup_vidihand2.sh --help succeeds even when runtime/ and runtime_flow/ do not exist
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "setup_vidihand2.sh"
            shutil.copy2(ROOT / "scripts" / "setup" / "setup_vidihand2.sh", copied)
            proc = subprocess.run([str(copied), "--help"], cwd=tmp, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Usage:", proc.stdout)

        proc_repo = subprocess.run([str(ROOT / "scripts" / "setup" / "setup_vidihand2.sh"), "--help"], cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(proc_repo.returncode, 0, proc_repo.stderr)
        self.assertIn("Usage:", proc_repo.stdout)

    def test_run_parser_new_flags_and_upstream_command_builder(self) -> None:
        parser = linux_cli.build_parser()
        args = parser.parse_args(
            [
                "run",
                "--video",
                "/tmp/in.mp4",
                "--model",
                "flow",
                "--body-model",
                "soma_x",
                "--camera-model",
                "vggt_commercial",
                "--moving-camera",
                "--no-hamer",
                "--correct-contacts",
                "--body-contact",
                "--hand-floor-guard",
                "--knee-pin",
                "--stay-in-place",
                "--finger-smoothing",
                "--export-fbx",
                "/tmp/out.fbx",
                "--export-bvh",
                "/tmp/out.bvh",
                "--export-blend",
                "/tmp/out.blend",
                "--force",
            ]
        )
        self.assertTrue(linux_cli._should_use_upstream_cli(args))
        steps = linux_cli._build_upstream_run_commands(
            args,
            video_path=Path("/tmp/in.mp4"),
            project_dir=Path("/tmp/proj"),
        )
        names = [s[0] for s in steps]
        self.assertEqual(names, ["reconstruct", "correct", "export_fbx", "export_bvh", "export_blend"])

        step_map = dict(steps)
        rec = step_map["reconstruct"]
        self.assertIn("flowhmr", rec)
        self.assertIn("--body-model", rec)
        self.assertIn("soma_x", rec)
        self.assertIn("--camera-model", rec)
        self.assertIn("vggt_commercial", rec)
        self.assertIn("--no-hamer", rec)
        self.assertIn("--no-correction", rec)
        self.assertIn("--json", rec)

        cor = step_map["correct"]
        for flag in (
            "--body-contact",
            "--hand-floor-guard",
            "--knee-pin",
            "--stay-in-place",
            "--finger-smoothing",
            "--foot-lock",
            "--auto-floor",
            "--json",
        ):
            self.assertIn(flag, cor)

        self.assertIn("--overwrite", step_map["export_fbx"])
        self.assertIn("--overwrite", step_map["export_bvh"])
        # Upstream cli_workflows rejects --overwrite for --format blend
        self.assertNotIn("--overwrite", step_map["export_blend"])

        gemx_args = parser.parse_args(
            ["run", "--video", "/tmp/in.mp4", "--model", "gemx", "--gemx-smoothing", "strong"]
        )
        self.assertTrue(linux_cli._should_use_upstream_cli(gemx_args))
        gemx_steps = dict(linux_cli._build_upstream_run_commands(gemx_args, video_path=Path("/tmp/in.mp4")))
        self.assertIn("--gemx-smoothing", gemx_steps["reconstruct"])
        self.assertIn("strong", gemx_steps["reconstruct"])
        self.assertNotIn("--body-model", gemx_steps["reconstruct"])
        self.assertNotIn("--camera", gemx_steps["reconstruct"])

        plain_args = parser.parse_args(["run", "--video", "/tmp/in.mp4", "--model", "exmr"])
        self.assertFalse(linux_cli._should_use_upstream_cli(plain_args))

    def test_upstream_passthrough_routing(self) -> None:
        for cmd in (
            "check",
            "reconstruct",
            "correct",
            "contacts",
            "face",
            "character",
            "export",
            "project",
            "prepare-preview",
            "preview",
            "reference-fbx",
            "stream",
            "batch",
            "open",
        ):
            self.assertEqual(linux_cli._resolve_upstream_passthrough([cmd, "--help"]), [cmd, "--help"])
        self.assertEqual(linux_cli._resolve_upstream_passthrough(["upstream", "check", "--json"]), ["check", "--json"])
        for native in ("doctor", "models", "run", "sambody4d"):
            self.assertIsNone(linux_cli._resolve_upstream_passthrough([native, "--help"]))

        # Verify rgbmocap-cli.sh routing with a fake managed runtime
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            fake_bin = fake_root / "runtime/bin"
            fake_bin.mkdir(parents=True)
            (fake_root / "tools").mkdir()
            fake_py = fake_bin / "python"
            fake_py.write_text("#!/usr/bin/env bash\nexec python3 \"$@\"\n", encoding="utf-8")
            fake_py.chmod(0o755)
            (fake_root / "cli_boot.py").write_text(
                "import json, sys; print(json.dumps({'entry': 'cli_boot', 'argv': sys.argv[1:]}))\n",
                encoding="utf-8",
            )
            (fake_root / "tools/linux_cli.py").write_text(
                "import json, sys; print(json.dumps({'entry': 'linux_cli', 'argv': sys.argv[1:]}))\n",
                encoding="utf-8",
            )
            fake_cli = fake_root / "scripts" / "run" / "rgbmocap-cli.sh"
            fake_cli.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / "scripts" / "run" / "rgbmocap-cli.sh", fake_cli)

            p1 = subprocess.run([str(fake_cli), "check", "--model", "flowhmr"], capture_output=True, text=True)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(json.loads(p1.stdout), {"entry": "cli_boot", "argv": ["check", "--model", "flowhmr"]})

            p2 = subprocess.run([str(fake_cli), "upstream", "export", "--help"], capture_output=True, text=True)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(json.loads(p2.stdout), {"entry": "cli_boot", "argv": ["export", "--help"]})

            p3 = subprocess.run([str(fake_cli), "doctor", "--json"], capture_output=True, text=True)
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertEqual(json.loads(p3.stdout), {"entry": "linux_cli", "argv": ["doctor", "--json"]})

    def test_sambody4d_to_project_wiring(self) -> None:
        parser = linux_cli.build_parser()
        args = parser.parse_args(
            [
                "sambody4d",
                "--from-dir",
                "/tmp/sb_out",
                "--to-project",
                "/tmp/proj_out",
                "--track",
                "2",
                "--overwrite",
                "--json",
            ]
        )
        fake_mod = mock.MagicMock()
        fake_mod.convert_sambody4d_to_project.return_value = {"project": "/tmp/proj_out", "track_id": 2}
        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"tools.sambody4d_to_project": fake_mod}), mock.patch("sys.stdout", buf):
            rc = linux_cli.cmd_sambody4d(args)
        self.assertEqual(rc, 0)
        fake_mod.convert_sambody4d_to_project.assert_called_once_with(
            "/tmp/sb_out",
            "/tmp/proj_out",
            track_id=2,
            video_path=None,
            fps=None,
            overwrite=True,
        )
        self.assertEqual(json.loads(buf.getvalue()), {"project": "/tmp/proj_out", "track_id": 2})

    def test_doctor_json_contains_disk_and_remote_gui(self) -> None:
        fake_usage = shutil._ntuple_diskusage(total=100 * linux_cli.GIB, used=90 * linux_cli.GIB, free=10 * linux_cli.GIB)
        fake_web_kiosk = mock.MagicMock()
        fake_web_kiosk.diagnose_gpu_rendering.return_value = {"available": True, "backend": "egl"}
        buf = io.StringIO()
        args = linux_cli.build_parser().parse_args(["doctor", "--json"])
        with (
            mock.patch.object(linux_cli.shutil, "disk_usage", return_value=fake_usage),
            mock.patch.object(linux_cli.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("openbox", "websockify") else None),
            mock.patch.dict(sys.modules, {"tools.web_kiosk_config": fake_web_kiosk}),
            mock.patch.object(linux_cli, "_activate_shared", side_effect=RuntimeError("uninstalled")),
            mock.patch("sys.stdout", buf),
        ):
            rc = linux_cli.cmd_doctor(args)
        self.assertIn(rc, (0, 1))
        payload = json.loads(buf.getvalue())
        self.assertIn("disk", payload)
        self.assertEqual(payload["disk"]["threshold_gib"], 20.0)
        self.assertTrue(payload["disk"]["root"]["low"])
        self.assertTrue(payload["disk"]["warnings"])
        self.assertIn("remote_gui", payload)
        self.assertEqual(
            set(payload["remote_gui"]["tools"].keys()),
            {"kasmvnc", "selkies", "selkies-gstreamer", "openbox", "Xtigervnc", "websockify"},
        )
        self.assertTrue(payload["remote_gui"]["tools"]["openbox"])
        self.assertFalse(payload["remote_gui"]["tools"]["selkies"])
        self.assertEqual(payload["remote_gui"]["gpu_rendering"], {"available": True, "backend": "egl"})

        # Also test graceful fallback when diagnose_gpu_rendering is missing
        with mock.patch.dict(sys.modules, {"tools.web_kiosk_config": None}):
            rg = linux_cli._detect_remote_gui()
        self.assertIn("gpu_rendering", rg)
        self.assertFalse(rg["gpu_rendering"].get("available", True))

    def test_gnm_colab_sync_and_cli_subparser(self) -> None:
        self.assertNotIn("gnm", colab_sync.WEIGHT_PACK_KEYS)
        self.assertEqual(colab_sync.parse_algos(["gnm,gnm_head"]), ["gnm", "gnm_head"])
        self.assertEqual(colab_sync.needed_runtime_modules(["gnm"]), ["gnm"])
        self.assertEqual(colab_sync.needed_weight_packs(["gnm"]), ["gnm"])

        h = colab_sync.module_hash("gnm")
        self.assertEqual(len(h), 8)
        self.assertEqual(h, colab_sync.module_hash("gnm"))

        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            py = fake_root / "runtime_gnm/bin/python"
            py.parent.mkdir(parents=True)
            py.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (fake_root / "third_party/google-gnm").mkdir(parents=True)
            (fake_root / ".setup").mkdir(parents=True)
            (fake_root / ".setup/gnm-runtime.json").write_text("{}\n", encoding="utf-8")
            with mock.patch.object(colab_sync, "ROOT", fake_root):
                self.assertTrue(colab_sync.module_present_locally("gnm"))
                self.assertEqual(
                    colab_sync.module_paths("gnm"),
                    ["runtime_gnm", "third_party/google-gnm", ".setup/gnm-runtime.json"],
                )
                repaired: list[Path] = []
                with mock.patch.object(colab_sync, "repair_venv_symlinks", side_effect=repaired.append):
                    colab_sync._repair_module_venvs("gnm")
                self.assertEqual(repaired, [fake_root / "runtime_gnm"])

            models_dir = fake_root / "models"
            (models_dir / "gnm/v4_0").mkdir(parents=True)
            (models_dir / "gnm/v4_0/gnm_head.npz").write_bytes(b"head")
            (models_dir / "gnm/glr_head_small").mkdir(parents=True)
            (models_dir / "gnm/gmr_head").mkdir(parents=True)
            (models_dir / "gnm/openxr_mapper").mkdir(parents=True)
            rels, missing = colab_sync._weight_pack_rel_paths("gnm", models_dir)
            self.assertEqual(
                rels,
                ["gnm/v4_0/gnm_head.npz", "gnm/glr_head_small", "gnm/gmr_head", "gnm/openxr_mapper"],
            )
            self.assertEqual(missing, [])

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = colab_sync.main(["plan", "--algo", "gnm", "--drive-root", tmp, "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual([r["module"] for r in payload["runtime_modules"]], ["gnm"])
            self.assertEqual([w["pack"] for w in payload["weight_packs"]], ["gnm"])

        parser = linux_cli.build_parser()
        args = parser.parse_args(
            [
                "gnm-head",
                "--video",
                "/tmp/face.mp4",
                "--to-project",
                "/tmp/proj",
                "--person",
                "1",
                "--person",
                "2",
                "--mode",
                "fit",
                "--landmark-preset",
                "vit_large",
                "--accelerator",
                "gpu",
                "--fit-steps",
                "250",
                "--start",
                "1.5",
                "--end",
                "4.0",
                "--output-dir",
                "/tmp/gnm_out",
                "--ckpt-root",
                "/tmp/gnm_ckpts",
                "--export-livelink-csv",
                "/tmp/face.csv",
                "--export-openxr-json",
                "/tmp/openxr.json",
                "--export-blend",
                "/tmp/head.blend",
                "--overwrite",
                "--json",
            ]
        )
        self.assertEqual(args.command, "gnm-head")
        self.assertEqual(args.person, [1, 2])
        self.assertEqual(args.mode, "fit")
        self.assertEqual(args.landmark_preset, "vit_large")
        self.assertEqual(args.accelerator, "gpu")
        self.assertEqual(args.fit_steps, 250)
        self.assertEqual(args.start, 1.5)
        self.assertEqual(args.end, 4.0)
        self.assertTrue(args.overwrite)
        self.assertTrue(args.json)


if __name__ == "__main__":
    unittest.main()
