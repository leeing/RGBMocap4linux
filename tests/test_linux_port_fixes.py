import hashlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mocap import cache_compat, flow_backend, gemx_runtime, model_manager, models, paths, process_group, processing_guard, prompthmr_cache, resource_cache
from mocap.paths import ROOT
from mocap.storage import hard_link, sha256


class LinuxPortFixesTest(unittest.TestCase):
    def test_hard_link_preserves_mtime_and_links_inode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "source.bin"
            dst = tmp_dir / "target.bin"
            src.write_bytes(b"rgbmocap-hard-link")
            fixed_ns = (1_700_000_000_000_000_000, 1_700_000_000_123_456_789)
            os.utime(src, ns=fixed_ns)

            hard_link(src, dst)

            self.assertTrue(dst.samefile(src))
            self.assertEqual(src.stat().st_mtime_ns, fixed_ns[1])
            self.assertEqual(dst.stat().st_mtime_ns, fixed_ns[1])

    def test_linux_commit_headroom_respects_overcommit_mode(self) -> None:
        orig_open = open

        def fake_open_mode0(file, *args, **kwargs):
            if str(file) == "/proc/sys/vm/overcommit_memory":
                return mock.mock_open(read_data="0\n")()
            return orig_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fake_open_mode0):
            self.assertIsNone(processing_guard.linux_commit_headroom())

        meminfo = (
            "MemTotal:       10000000 kB\n"
            "CommitLimit:    20000000 kB\n"
            "Committed_AS:    5000000 kB\n"
        )

        def fake_open_mode2(file, *args, **kwargs):
            if str(file) == "/proc/sys/vm/overcommit_memory":
                return mock.mock_open(read_data="2\n")()
            if str(file) == "/proc/meminfo":
                return mock.mock_open(read_data=meminfo)()
            return orig_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fake_open_mode2):
            self.assertEqual(processing_guard.linux_commit_headroom(), (20_000_000 - 5_000_000) * 1024)

    def test_gemx_command_does_not_mutate_parent_ld_library_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gemx_dir = root / "runtime_gemx" / "0123456789ab-01234567"
            exmr_dir = root / "runtime_exmr"
            (gemx_dir / "bin").mkdir(parents=True)
            (gemx_dir / "engine").mkdir(parents=True)
            (exmr_dir / "bin").mkdir(parents=True)
            (gemx_dir / "bin" / "python").write_text("", encoding="utf-8")
            (exmr_dir / "bin" / "python").write_text("", encoding="utf-8")
            (gemx_dir / "engine" / "LICENSE").write_text("MIT", encoding="utf-8")
            (gemx_dir / "pyvenv.cfg").write_text(
                f"home = {exmr_dir / 'bin'}\ninclude-system-site-packages = false\n",
                encoding="utf-8",
            )
            cuda_dir = gemx_dir / "lib" / "python3.12" / "site-packages" / "nvidia" / "cublas" / "lib"
            cuda_dir.mkdir(parents=True)
            (cuda_dir / "libcublas.so.12").write_bytes(b"")

            setup_dir = root / ".setup"
            setup_dir.mkdir()
            (setup_dir / "gemx-runtime.json").write_text(
                json.dumps({"generation": "0123456789ab-01234567", "identity": "fake-id"}),
                encoding="utf-8",
            )

            sentinel = "/tmp/original_ld_sentinel"
            with mock.patch.object(gemx_runtime, "ROOT", root), \
                 mock.patch.object(gemx_runtime, "runtime_id", return_value="fake-id"), \
                 mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": sentinel}, clear=False):
                cmd = gemx_runtime.command("gemx_reconstruct", ["--project", "/tmp/p"])
                self.assertEqual(os.environ["LD_LIBRARY_PATH"], sentinel)
                self.assertIn("gemx_worker_boot.py", cmd[6])

                merged = gemx_runtime.posix_library_path(sentinel, root=root)
                self.assertIsNotNone(merged)
                assert merged is not None
                parts = merged.split(os.pathsep)
                self.assertEqual(parts[0], str(cuda_dir))
                self.assertIn(sentinel, parts)
                self.assertEqual(os.environ["LD_LIBRARY_PATH"], sentinel)

    def test_cache_compatibility_aliases_cover_modified_mocap_files(self) -> None:
        for rel in (
            "mocap/worker.py",
            "mocap/engines.py",
            "mocap/correction.py",
            "mocap/handflow_engine.py",
            "mocap/handflow.py",
            "mocap/exmr_backend.py",
            "mocap/flow_hamer.py",
            "mocap/flow_correction.py",
            "mocap/gvhmr_preprocess.py",
            "mocap/mamma_pipeline.py",
            "mocap/runtime_registry.py",
        ):
            path = ROOT / rel
            digest = sha256(path)
            self.assertIn(digest, resource_cache.PLATFORM_ONLY, msg=f"Missing PLATFORM_ONLY entry for {rel}")
            self.assertEqual(resource_cache.code_hash(path), resource_cache.PLATFORM_ONLY[digest])

        for funcs in (
            (flow_backend.camera, flow_backend.camera_interval, flow_backend.activate, flow_backend.load_tensor, flow_backend.save_tensor),
            (flow_backend.features, flow_backend._features, flow_backend.activate, flow_backend.load_tensor, flow_backend.save_tensor),
            (flow_backend.infer, flow_backend.validate_motion, flow_backend.activate, flow_backend.load_tensor, flow_backend.save_tensor),
        ):
            digest = hashlib.sha256("".join(inspect.getsource(fn) for fn in funcs).encode()).hexdigest()
            self.assertIn(digest, resource_cache.PLATFORM_ONLY)
            self.assertEqual(resource_cache.alias(digest), resource_cache.PLATFORM_ONLY[digest])

        pt_path = ROOT / "mocap/person_tracking.py"
        pt_digest = sha256(pt_path)
        self.assertIn(pt_digest, cache_compat.DISCOVERY_STORAGE_COMPAT)
        self.assertEqual(cache_compat.discovery_identity(pt_path), cache_compat.DISCOVERY_STORAGE_COMPAT[pt_digest])

        corr_digest = sha256(ROOT / "mocap/correction.py")
        self.assertIn(corr_digest, cache_compat.COMPATIBLE_CODE["correction.py"].values())

        phmr_path = ROOT / "mocap/prompthmr_pipeline.py"
        phmr_digest = sha256(phmr_path)
        self.assertIn(phmr_digest, prompthmr_cache.FASTCAM_BASELINE)
        expected_phmr = "40566879e6678fbb60a000be24208fad98e771fbbfaafdece19ebbf7d2b418df"
        self.assertEqual(prompthmr_cache.rife_video_code_hash(phmr_path), expected_phmr)
        self.assertEqual(prompthmr_cache.default_video_code_hash(phmr_path), expected_phmr)
        self.assertEqual(prompthmr_cache.inference_code_hash(phmr_path), expected_phmr)

    def test_process_group_kill_group_terminates_session_and_descendant(self) -> None:
        child_script = (
            "import subprocess, sys, time; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "print(c.pid, flush=True); "
            "time.sleep(30)"
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", child_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            assert parent.stdout is not None
            child_pid = int(parent.stdout.readline().strip())
            process_group.kill_group(parent.pid)
            parent.wait(timeout=5)
            # Reap check: child is reparented to init after parent dies, so verify /proc/<child_pid> disappears.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists(), f"Descendant PID {child_pid} survived kill_group")
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if parent.stdout:
                parent.stdout.close()
            if parent.stderr:
                parent.stderr.close()

    def test_model_locations_and_in_place_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            home = tmp_dir / "home"
            custom_models = tmp_dir / "shared_models"
            ext_dir = tmp_dir / "external"
            home.mkdir()
            custom_models.mkdir()
            ext_dir.mkdir()

            payload = b"rgbmocap-in-place-test-weight"
            digest = hashlib.sha256(payload).hexdigest()
            ext_file = ext_dir / "weight.bin"
            ext_file.write_bytes(payload)

            (home / "config").mkdir()
            (home / "config/local.json").write_text(
                json.dumps({
                    "models_dir": str(custom_models),
                    "model_files": {"bad_rel": "relative/path.bin"},
                }),
                encoding="utf-8",
            )

            resolved_dir, resolved_files = paths.model_locations(home)
            self.assertEqual(resolved_dir, custom_models)
            self.assertEqual(resolved_files, {})

            test_model = models.Model(
                "exmr_test_inplace",
                "Test In-Place Weight",
                "test_dir/weight.bin",
                "https://example.invalid",
                minimum_bytes=len(payload),
                expected_sha256=digest,
            )
            local_files = dict(resolved_files)
            with mock.patch.object(paths, "HOME", home), \
                 mock.patch.object(paths, "MODELS", custom_models), \
                 mock.patch.object(paths, "MODEL_FILES", local_files), \
                 mock.patch.object(models, "MODELS", custom_models), \
                 mock.patch.object(models, "MODEL_FILES", local_files), \
                 mock.patch.dict(models.BY_KEY, {"exmr_test_inplace": test_model}):
                dest_in_place = models.import_model_file("exmr_test_inplace", ext_file, in_place=True)
                self.assertEqual(dest_in_place, ext_file.resolve())
                self.assertFalse((custom_models / "test_dir/weight.bin").exists())
                self.assertTrue((custom_models / ".receipts/exmr_test_inplace.receipt.json").is_file())
                self.assertTrue(models.ready(test_model))
                self.assertEqual(local_files.get("exmr_test_inplace"), ext_file.resolve())

                with mock.patch.object(model_manager, "MODEL_FILES", local_files), \
                     mock.patch.object(model_manager, "BY_KEY", {"exmr_test_inplace": test_model}), \
                     mock.patch.object(model_manager, "MODELS_LIST", [test_model]):
                    with self.assertRaisesRegex(ValueError, "never deletes in-place files"):
                        model_manager.removal_plan(["exmr_test_inplace"])
                    self.assertTrue(ext_file.is_file())

                dest_copied = models.import_model_file("exmr_test_inplace", ext_file, in_place=False)
                self.assertEqual(dest_copied, custom_models / "test_dir/weight.bin")
                self.assertTrue(dest_copied.is_file())
                self.assertNotIn("exmr_test_inplace", local_files)
                self.assertTrue(models.ready(test_model))


if __name__ == "__main__":
    unittest.main()
