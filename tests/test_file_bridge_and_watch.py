"""Unit and integration tests for upgraded web_file_bridge.py, watch_queue.py, and scripts/run/rgbmocap-watch.sh.

Uses only the Python 3.10+ standard library.
"""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SCRIPT = REPO_ROOT / "tools" / "web_file_bridge.py"
WATCH_SCRIPT = REPO_ROOT / "tools" / "watch_queue.py"
WATCH_SH = REPO_ROOT / "scripts" / "run" / "rgbmocap-watch.sh"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


wfb = _load_module("web_file_bridge_ext", BRIDGE_SCRIPT)
wq = _load_module("watch_queue_ext", WATCH_SCRIPT)


def _basic_auth_header(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


class WebFileBridgeUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rgbmocap_wfb_ext_")
        self.tmp = Path(self._tmp.name)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.secret_file = self.outside / "secret.txt"
        self.secret_file.write_bytes(b"SECRET-OUTSIDE-CONTENT")
        self.user = "mocap"
        self.password = "StrongPass42!"
        self.auth = {"Authorization": _basic_auth_header(self.user, self.password)}
        self.addCleanup(self._tmp.cleanup)

    def _start_server(self, **kwargs: Any) -> tuple[Any, int]:
        server = wfb.make_server(
            host="127.0.0.1",
            port=0,
            data_root=self.data_root,
            user=self.user,
            password=self.password,
            **kwargs,
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()

        def _stop() -> None:
            server.shutdown()
            thread.join(timeout=5.0)
            server.server_close()

        self.addCleanup(_stop)
        return server, server.server_port

    def _request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def test_abs_path_in_list_and_base_path_forwarded_prefix(self) -> None:
        _, port = self._start_server(base_path="/fallback/")

        uploads = self.data_root / "uploads"
        sub = uploads / "take1"
        sub.mkdir(parents=True)
        clip = sub / "demo.mp4"
        clip.write_bytes(b"MP4DATA")

        status, _, body = self._request(
            port, "GET", "/api/list?scope=uploads&path=take1", headers=self.auth
        )
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(len(data["entries"]), 1)
        entry = data["entries"][0]
        self.assertEqual(entry["abs_path"], str(clip.resolve()))

        # Root UI uses configured --base-path when X-Forwarded-Prefix is absent
        status, _, html_body = self._request(port, "GET", "/", headers=self.auth)
        self.assertEqual(status, 200)
        html_text = html_body.decode("utf-8")
        self.assertIn('const BASE_PATH = "/fallback";', html_text)
        self.assertIn("Copy Path", html_text)
        self.assertIn("buildArchiveUrl", html_text)
        self.assertIn("BASE_PATH + \"/api/list?\"", html_text)
        self.assertIn("BASE_PATH + \"/api/upload?\"", html_text)
        self.assertIn("BASE_PATH + \"/api/queue\"", html_text)
        self.assertIn("BASE_PATH + \"/api/jobs\"", html_text)
        self.assertIn("Sync to Cloud", html_text)

        # Valid X-Forwarded-Prefix overrides --base-path cleanly (trailing slash stripped)
        headers_prefix = dict(self.auth)
        headers_prefix["X-Forwarded-Prefix"] = "/_files/"
        status, _, html_body = self._request(port, "GET", "/", headers=headers_prefix)
        self.assertEqual(status, 200)
        self.assertIn('const BASE_PATH = "/_files";', html_body.decode("utf-8"))

        # Malicious or malformed X-Forwarded-Prefix falls back safely
        for bad_prefix in (
            "http://evil.example",
            "/_files/../admin",
            "//evil",
            "/_files//nested",
            "no-leading-slash",
            '/_files";alert(1);//',
        ):
            bad_headers = dict(self.auth)
            bad_headers["X-Forwarded-Prefix"] = bad_prefix
            status, _, html_body = self._request(port, "GET", "/", headers=bad_headers)
            self.assertEqual(status, 200, f"bad_prefix={bad_prefix!r}")
            self.assertIn(
                'const BASE_PATH = "/fallback";',
                html_body.decode("utf-8"),
                f"Should fall back for {bad_prefix!r}",
            )

        # Invalid --base-path rejected at make_server()
        with self.assertRaises(ValueError):
            wfb.make_server(
                host="127.0.0.1",
                port=0,
                data_root=self.data_root,
                allow_no_auth=True,
                base_path="/bad/../path",
            )

    def test_archive_zip_tar_symlinks_and_projects_readonly(self) -> None:
        _, port = self._start_server()

        # Nested directory in uploads with .partial.* and escaping symlink
        take = self.data_root / "uploads" / "session_a"
        nested = take / "sub"
        empty_sub = take / "empty_dir"
        nested.mkdir(parents=True)
        empty_sub.mkdir(parents=True)
        (take / "top.txt").write_bytes(b"TOP")
        (nested / "motion.fbx").write_bytes(b"FBX-BYTES")
        (take / ".partial.temp123").write_bytes(b"IGNORE-ME")
        (take / "escape_link.txt").symlink_to(self.secret_file)
        (take / "escape_dir_link").symlink_to(self.outside)

        # Escape dir directly under exports for 403 test
        exports = self.data_root / "exports"
        (exports / "outside_link").symlink_to(self.outside)
        single_file = exports / "solo.fbx"
        single_file.write_bytes(b"SOLO")

        # Read-only projects/ directory
        proj = self.data_root / "projects" / "demo_proj"
        (proj / "clips").mkdir(parents=True)
        (proj / "clips" / "cam.json").write_text('{"fps": 30}\n', encoding="utf-8")

        # ZIP download from uploads
        status, headers, zip_bytes = self._request(
            port,
            "GET",
            "/api/archive?scope=uploads&path=session_a&format=zip",
            headers=self.auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/zip")
        self.assertIn('filename="session_a.zip"', headers.get("content-disposition", ""))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("session_a/top.txt", names)
            self.assertIn("session_a/sub/motion.fbx", names)
            self.assertEqual(zf.read("session_a/sub/motion.fbx"), b"FBX-BYTES")
            self.assertFalse(any(".partial." in n for n in names))
            self.assertFalse(any("escape" in n for n in names))
            self.assertFalse(any("secret.txt" in n for n in names))

        # TAR download from uploads
        status, headers, tar_bytes = self._request(
            port,
            "GET",
            "/api/archive?scope=uploads&path=session_a&format=tar",
            headers=self.auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/x-tar")
        self.assertIn('filename="session_a.tar"', headers.get("content-disposition", ""))
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
            names = set(tf.getnames())
            self.assertIn("session_a/top.txt", names)
            self.assertIn("session_a/sub/motion.fbx", names)
            extracted = tf.extractfile("session_a/sub/motion.fbx")
            assert extracted is not None
            self.assertEqual(extracted.read(), b"FBX-BYTES")
            self.assertFalse(any(".partial." in n for n in names))
            self.assertFalse(any("escape" in n for n in names))
            self.assertFalse(any("secret.txt" in n for n in names))

        # HEAD on archive
        status, headers, body = self._request(
            port,
            "HEAD",
            "/api/archive?scope=uploads&path=session_a&format=zip",
            headers=self.auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/zip")
        self.assertEqual(body, b"")

        status, headers, body = self._request(
            port,
            "HEAD",
            "/api/archive?scope=uploads&path=session_a&format=tar",
            headers=self.auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/x-tar")
        self.assertEqual(body, b"")

        # projects/ archive download works (200) while delete remains 403
        status, _, proj_zip = self._request(
            port,
            "GET",
            "/api/archive?scope=projects&path=demo_proj&format=zip",
            headers=self.auth,
        )
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(proj_zip), "r") as zf:
            self.assertIn("demo_proj/clips/cam.json", zf.namelist())

        status, _, _ = self._request(
            port,
            "DELETE",
            "/api/file?scope=projects&path=demo_proj/clips/cam.json",
            headers=self.auth,
        )
        self.assertEqual(status, 403)

        # Error cases
        for qs, expected in (
            ("scope=exports&path=outside_link&format=zip", 403),
            (f"scope=exports&path={quote('../outside', safe='')}&format=zip", 403),
            ("scope=exports&path=missing_dir&format=zip", 404),
            ("scope=exports&path=solo.fbx&format=zip", 400),
            ("scope=exports&path=&format=zip", 400),
            ("scope=exports&path=solo.fbx&format=7z", 400),
            ("scope=invalid&path=foo&format=zip", 400),
        ):
            st, _, _ = self._request(port, "GET", f"/api/archive?{qs}", headers=self.auth)
            self.assertEqual(st, expected, f"qs={qs!r}")

    def test_archive_sync_unconfigured_and_drive_and_rclone(self) -> None:
        exports = self.data_root / "exports"
        take_dir = exports / "take_export"
        take_dir.mkdir(parents=True)
        (take_dir / "result.fbx").write_bytes(b"FBX-SYNC-TEST")

        # Unconfigured server returns 501 and targets=[]
        _, unconf_port = self._start_server()
        st, _, body = self._request(unconf_port, "GET", "/api/jobs", headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"targets": [], "jobs": []})

        req_headers = dict(self.auth)
        req_headers["Content-Type"] = "application/json"
        payload = json.dumps({"scope": "exports", "path": "take_export", "target": "drive"}).encode()
        st, _, _ = self._request(
            unconf_port, "POST", "/api/archive-sync", body=payload, headers=req_headers
        )
        self.assertEqual(st, 501)

        # Configured Drive target runs tools/colab_sync.py sync-output
        drive_root = self.tmp / "fake_drive"
        drive_root.mkdir()
        fake_rclone_dir = self.tmp / "fake_bin"
        rclone_log = self.tmp / "rclone_args.json"
        _write_exec(
            fake_rclone_dir / "rclone",
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
Path({str(rclone_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
print("rclone ok")
""",
        )
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{fake_rclone_dir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)

        _, port = self._start_server(
            sync_drive_root=drive_root,
            rclone_remote="gdrive:mocap/out",
        )

        # Trigger drive sync
        st, _, body = self._request(
            port, "POST", "/api/archive-sync", body=payload, headers=req_headers
        )
        self.assertEqual(st, 202)
        drive_resp = json.loads(body.decode("utf-8"))
        self.assertEqual(drive_resp["status"], "queued")
        self.assertEqual(drive_resp["target"], "drive")
        drive_job_id = drive_resp["job_id"]

        # Trigger rclone sync
        rc_payload = json.dumps(
            {"scope": "exports", "path": "take_export", "target": "rclone"}
        ).encode()
        st, _, body = self._request(
            port, "POST", "/api/archive-sync", body=rc_payload, headers=req_headers
        )
        self.assertEqual(st, 202)
        rc_job_id = json.loads(body.decode("utf-8"))["job_id"]

        # Poll until both jobs finish
        deadline = time.monotonic() + 10.0
        jobs_by_id: dict[str, dict[str, Any]] = {}
        while time.monotonic() < deadline:
            st, _, body = self._request(port, "GET", "/api/jobs", headers=self.auth)
            self.assertEqual(st, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertEqual(data["targets"], ["drive", "rclone"])
            jobs_by_id = {j["job_id"]: j for j in data["jobs"]}
            if (
                jobs_by_id.get(drive_job_id, {}).get("status") in ("done", "failed")
                and jobs_by_id.get(rc_job_id, {}).get("status") in ("done", "failed")
            ):
                break
            time.sleep(0.05)

        self.assertEqual(jobs_by_id[drive_job_id]["status"], "done", jobs_by_id[drive_job_id])
        self.assertEqual(jobs_by_id[rc_job_id]["status"], "done", jobs_by_id[rc_job_id])
        packed_tar = drive_root / "outputs" / "take_export.tar"
        self.assertTrue(packed_tar.is_file(), f"Missing packed tar at {packed_tar}")
        rclone_argv = json.loads(rclone_log.read_text(encoding="utf-8"))
        self.assertEqual(
            rclone_argv, ["copy", str(take_dir.resolve()), "gdrive:mocap/out"]
        )

        # Uploads scope & traversal rejected
        for bad_body, expected in (
            ({"scope": "uploads", "path": "take_export", "target": "drive"}, 403),
            ({"scope": "exports", "path": "../outside", "target": "drive"}, 403),
            ({"scope": "exports", "path": "does_not_exist", "target": "drive"}, 404),
            ({"scope": "exports", "path": "take_export", "target": "s3"}, 400),
        ):
            st, _, _ = self._request(
                port,
                "POST",
                "/api/archive-sync",
                body=json.dumps(bad_body).encode(),
                headers=req_headers,
            )
            self.assertEqual(st, expected, f"body={bad_body!r}")

    def test_queue_endpoint_missing_invalid_and_valid(self) -> None:
        qpath = self.tmp / "custom_queue.json"
        _, port = self._start_server(queue_state_file=qpath)

        # Missing file
        st, _, body = self._request(port, "GET", "/api/queue", headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"available": False, "jobs": []})

        # Corrupt JSON
        qpath.write_text("{not valid json", encoding="utf-8")
        st, _, body = self._request(port, "GET", "/api/queue", headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"available": False, "jobs": []})

        # Valid JSON
        qpath.write_text(
            json.dumps(
                {
                    "status": "idle",
                    "updated_at": 1700000000.0,
                    "model": "flowhmr",
                    "summary": {"pending": 0, "running": 0, "completed": 1, "failed": 0},
                    "jobs": [{"id": "j1", "rel_path": "a.mp4", "status": "completed"}],
                }
            ),
            encoding="utf-8",
        )
        st, _, body = self._request(port, "GET", "/api/queue", headers=self.auth)
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["available"])
        self.assertEqual(data["model"], "flowhmr")
        self.assertEqual(data["summary"]["completed"], 1)
        self.assertEqual(len(data["jobs"]), 1)


class WatchQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rgbmocap_watch_")
        self.tmp = Path(self._tmp.name)
        self.data_root = self.tmp / "data"
        self.inbox = self.data_root / "uploads" / "inbox"
        self.out_dir = self.data_root / "exports" / "batch"
        self.state_file = self.data_root / "cache" / "watch_queue_state.json"
        self.inbox.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _start_webhook_server(self) -> tuple[str, list[dict[str, Any]]]:
        received: list[dict[str, Any]] = []
        lock = threading.Lock()

        class HookHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                with lock:
                    received.append(
                        {
                            "path": self.path,
                            "payload": json.loads(raw.decode("utf-8")),
                        }
                    )
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        server = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()

        def _stop() -> None:
            server.shutdown()
            thread.join(timeout=5.0)
            server.server_close()

        self.addCleanup(_stop)
        return f"http://127.0.0.1:{server.server_port}/hook", received

    def test_once_ignores_partial_hidden_and_dedups_and_recovers_running(self) -> None:
        log_file = self.tmp / "runs.jsonl"
        runner_script = _write_exec(
            self.tmp / "fake_runner.py",
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
video, fbx, mode = sys.argv[1], sys.argv[2], sys.argv[3]
Path({str(log_file)!r}).open("a", encoding="utf-8").write(
    json.dumps({{"video": video, "fbx": fbx, "mode": mode}}) + "\\n"
)
Path(fbx).parent.mkdir(parents=True, exist_ok=True)
Path(fbx).write_bytes(b"FAKE-FBX")
print("ok")
""",
        )

        # Valid videos + ignored files
        clip1 = self.inbox / "clip1.mp4"
        clip1.write_bytes(b"VIDEO1")
        sub = self.inbox / "nested"
        sub.mkdir()
        clip2 = sub / "clip2.MOV"
        clip2.write_bytes(b"VIDEO2")
        (self.inbox / ".hidden.mp4").write_bytes(b"HIDE")
        (self.inbox / ".partial.upload.mp4").write_bytes(b"PARTIAL")
        (self.inbox / "notes.txt").write_text("not video", encoding="utf-8")

        runner_cmd = json.dumps(
            [sys.executable, str(runner_script), "{video}", "{fbx}", "{resource_mode}"]
        )
        base_args = [
            "--data-root",
            str(self.data_root),
            "--settle-seconds",
            "0",
            "--runner-cmd",
            runner_cmd,
            "--once",
        ]

        rc = wq.main(base_args)
        self.assertEqual(rc, 0)
        runs = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(runs), 2)
        self.assertTrue((self.out_dir / "clip1" / "clip1.fbx").is_file())
        self.assertTrue((self.out_dir / "nested" / "clip2" / "clip2.fbx").is_file())

        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["summary"]["completed"], 2)
        self.assertEqual(state["summary"]["failed"], 0)

        # Restart dedup: re-running --once skips completed files
        rc2 = wq.main(base_args)
        self.assertEqual(rc2, 0)
        runs2 = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(runs2), 2)

        # Simulate stale "running" entry on startup -> recovered to pending and executed
        state["jobs"][0]["status"] = "running"
        self.state_file.write_text(json.dumps(state), encoding="utf-8")
        rc3 = wq.main(base_args)
        self.assertEqual(rc3, 0)
        runs3 = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(runs3), 3)

        # --reprocess forces re-execution of completed files
        rc4 = wq.main([*base_args, "--reprocess"])
        self.assertEqual(rc4, 0)
        runs4 = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(runs4), 5)

    def test_oom_retries_once_with_low_vram(self) -> None:
        attempts_log = self.tmp / "oom_attempts.txt"
        runner_script = _write_exec(
            self.tmp / "oom_runner.py",
            f"""#!/usr/bin/env python3
import sys
from pathlib import Path
mode = sys.argv[1]
Path({str(attempts_log)!r}).open("a", encoding="utf-8").write(mode + "\\n")
if mode != "low_vram":
    sys.stderr.write("RuntimeError: CUDA out of memory. Tried to allocate 4.00 GiB\\n")
    sys.exit(1)
print("recovered on low_vram")
""",
        )
        (self.inbox / "heavy.mp4").write_bytes(b"HEAVY")
        runner_cmd = json.dumps([sys.executable, str(runner_script), "{resource_mode}"])

        rc = wq.main(
            [
                "--data-root",
                str(self.data_root),
                "--settle-seconds",
                "0",
                "--resource-mode",
                "auto",
                "--runner-cmd",
                runner_cmd,
                "--once",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(attempts_log.read_text(encoding="utf-8").splitlines(), ["auto", "low_vram"])
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        job = state["jobs"][0]
        self.assertEqual(job["status"], "completed")
        self.assertTrue(job["retried_low_vram"])
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(job["resource_mode"], "low_vram")

        # Already low_vram should NOT retry on OOM
        always_fail = _write_exec(
            self.tmp / "fail_runner.py",
            f"""#!/usr/bin/env python3
import sys
from pathlib import Path
Path({str(attempts_log)!r}).open("a", encoding="utf-8").write("fail_low_vram\\n")
sys.stderr.write("OutOfMemoryError: still OOM\\n")
sys.exit(1)
""",
        )
        (self.inbox / "impossible.mp4").write_bytes(b"TOO-BIG")
        attempts_log.write_text("", encoding="utf-8")
        rc2 = wq.main(
            [
                "--data-root",
                str(self.data_root),
                "--settle-seconds",
                "0",
                "--resource-mode",
                "low_vram",
                "--runner-cmd",
                json.dumps([sys.executable, str(always_fail)]),
                "--once",
            ]
        )
        self.assertEqual(rc2, 1)
        self.assertEqual(attempts_log.read_text(encoding="utf-8").splitlines(), ["fail_low_vram"])

    def test_webhooks_all_formats_and_on_idle_cmd(self) -> None:
        hook_url, received = self._start_webhook_server()
        marker = self.tmp / "idle_marker.txt"
        ok_runner = _write_exec(
            self.tmp / "ok_runner.py",
            "#!/usr/bin/env python3\nprint('done')\n",
        )
        fail_runner = _write_exec(
            self.tmp / "fail_only.py",
            "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom')\nsys.exit(2)\n",
        )
        idle_cmd_script = _write_exec(
            self.tmp / "on_idle.py",
            f"""#!/usr/bin/env python3
from pathlib import Path
Path({str(marker)!r}).open("a", encoding="utf-8").write("IDLE\\n")
""",
        )

        # When 0 jobs complete (empty inbox), --on-idle-cmd must NOT run
        rc_empty = wq.main(
            [
                "--data-root",
                str(self.data_root),
                "--settle-seconds",
                "0",
                "--runner-cmd",
                json.dumps([sys.executable, str(ok_runner)]),
                "--webhook-url",
                hook_url,
                "--webhook-format",
                "generic",
                "--on-idle-cmd",
                f"{sys.executable} {idle_cmd_script}",
                "--once",
            ]
        )
        self.assertEqual(rc_empty, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(len(received), 0)

        # Run each webhook format with one completed job
        for fmt in ("generic", "discord", "slack", "feishu"):
            received.clear()
            clip = self.inbox / f"job_{fmt}.mp4"
            clip.write_bytes(fmt.encode("utf-8"))
            sub_state = self.tmp / f"state_{fmt}.json"
            rc = wq.main(
                [
                    "--data-root",
                    str(self.data_root),
                    "--state-file",
                    str(sub_state),
                    "--settle-seconds",
                    "0",
                    "--runner-cmd",
                    json.dumps([sys.executable, str(ok_runner)]),
                    "--webhook-url",
                    hook_url,
                    "--webhook-format",
                    fmt,
                    "--on-idle-cmd",
                    f"{sys.executable} {idle_cmd_script}" if fmt == "generic" else "",
                    "--once",
                ]
            )
            self.assertEqual(rc, 0, f"fmt={fmt}")
            # Expect job_completed (and batch_idle) — note generic only has 1 new job if state isolated
            payloads = [item["payload"] for item in received]
            self.assertGreaterEqual(len(payloads), 2, f"fmt={fmt}: {payloads}")
            if fmt == "generic":
                events = [p["event"] for p in payloads]
                self.assertIn("job_completed", events)
                self.assertIn("batch_idle", events)
                self.assertTrue(marker.is_file())
            elif fmt == "discord":
                self.assertTrue(all("content" in p and isinstance(p["content"], str) for p in payloads))
            elif fmt == "slack":
                self.assertTrue(all("text" in p and isinstance(p["text"], str) for p in payloads))
            elif fmt == "feishu":
                self.assertTrue(
                    all(
                        p.get("msg_type") == "text"
                        and isinstance(p.get("content", {}).get("text"), str)
                        for p in payloads
                    )
                )

        # Verify job_failed event fires on generic webhook
        received.clear()
        (self.inbox / "bad.mp4").write_bytes(b"BAD")
        rc_fail = wq.main(
            [
                "--data-root",
                str(self.data_root),
                "--state-file",
                str(self.tmp / "state_fail.json"),
                "--settle-seconds",
                "0",
                "--runner-cmd",
                json.dumps([sys.executable, str(fail_runner)]),
                "--webhook-url",
                hook_url,
                "--webhook-format",
                "generic",
                "--once",
            ]
        )
        self.assertEqual(rc_fail, 1)
        fail_events = [item["payload"]["event"] for item in received]
        self.assertIn("job_failed", fail_events)


class WatchShellScriptTests(unittest.TestCase):
    def test_shell_syntax_help_executable_and_lf(self) -> None:
        self.assertTrue(WATCH_SH.is_file())
        mode = WATCH_SH.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "scripts/run/rgbmocap-watch.sh must be executable")

        syntax = subprocess.run(["bash", "-n", str(WATCH_SH)], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        help_res = subprocess.run([str(WATCH_SH), "--help"], capture_output=True, text=True)
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("start", help_res.stdout)
        self.assertIn("stop", help_res.stdout)
        self.assertIn("status", help_res.stdout)
        self.assertIn("once", help_res.stdout)
        self.assertIn("logs", help_res.stdout)

        for owned in (BRIDGE_SCRIPT, WATCH_SCRIPT, WATCH_SH, Path(__file__)):
            raw = owned.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {owned}")


if __name__ == "__main__":
    unittest.main()
