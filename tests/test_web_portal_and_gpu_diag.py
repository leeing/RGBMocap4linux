"""Unit and integration tests for web_portal_proxy, GPU diagnostics, and Docker files.

Uses only the Python 3.10+ standard library.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
import os
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
CONFIG_SCRIPT = TOOLS_DIR / "web_kiosk_config.py"
PORTAL_SCRIPT = TOOLS_DIR / "web_portal_proxy.py"
DOCKERFILE = REPO_ROOT / "Dockerfile"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
DOCKERIGNORE_FILE = REPO_ROOT / ".dockerignore"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


wkc = _load_module("web_kiosk_config", CONFIG_SCRIPT)
wpp = _load_module("web_portal_proxy", PORTAL_SCRIPT)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _basic_auth(user: str, password: str) -> str:
    raw = f"{user}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_encode_frame(payload: bytes, *, opcode: int = 1, masked: bool = False) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if masked:
        mask = b"\x37\xfa\x21\x3d"
        header.extend(mask)
        masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bytes(header) + masked_payload
    return bytes(header) + payload


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading WebSocket frame")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock: socket.socket) -> tuple[int, bytes]:
    b0, b1 = _recv_exact(sock, 2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, 8))
    mask = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _generate_self_signed_cert(out_dir: Path) -> tuple[Path, Path]:
    cert_path = out_dir / "cert.pem"
    key_path = out_dir / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


class _MockStreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if "websocket" in self.headers.get("Upgrade", "").lower():
            ws_key = self.headers.get("Sec-WebSocket-Key", "")
            accept = _ws_accept(ws_key)
            auth = self.headers.get("Authorization", "")
            cookie = self.headers.get("Cookie", "")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                "\r\n"
            ).encode("ascii")
            # Send an immediate greeting frame in the same write to verify upstream remainder forwarding.
            greeting = json.dumps({"event": "ready", "auth": auth, "cookie": cookie}).encode("utf-8")
            self.connection.sendall(resp + _ws_encode_frame(greeting))
            self.close_connection = True
            try:
                while True:
                    opcode, payload = _ws_read_frame(self.connection)
                    if opcode == 8:  # close
                        self.connection.sendall(_ws_encode_frame(b"", opcode=8))
                        break
                    echo = b"ECHO:" + payload
                    self.connection.sendall(_ws_encode_frame(echo, opcode=opcode))
            except OSError:
                pass
            return

        payload = json.dumps(
            {
                "service": "stream",
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "cookie": self.headers.get("Cookie", ""),
                "xfp": self.headers.get("X-Forwarded-Proto", ""),
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True


class _MockFilesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    range_data = b"0123456789ABCDEF"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self) -> None:
        if self.path.startswith("/redirect-root"):
            self.send_response(302)
            self.send_header("Location", "/uploads/clip.mp4")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if self.path.startswith("/redirect-prefixed"):
            self.send_response(302)
            self.send_header("Location", "/_files/already")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if self.path.startswith("/redirect-origin"):
            port = self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/from-origin?ok=1")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if self.path.startswith("/redirect-external"):
            self.send_response(302)
            self.send_header("Location", "https://example.com/outside")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if self.path.startswith("/range-file"):
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                start_s, end_s = rng[6:].split("-", 1)
                start = int(start_s)
                end = int(end_s)
                body = self.range_data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.range_data)}")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(self.range_data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(self.range_data)
            self.close_connection = True
            return
        if self.path.startswith("/chunked-resp"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            for part in (b"hello-", b"stream-", b"world"):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            self.close_connection = True
            return

        self._send_json(
            200,
            {
                "service": "files",
                "method": "GET",
                "path": self.path,
                "prefix": self.headers.get("X-Forwarded-Prefix", ""),
                "auth": self.headers.get("Authorization", ""),
                "cookie": self.headers.get("Cookie", ""),
            },
        )

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.range_data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_POST(self) -> None:
        hasher = hashlib.sha256()
        total = 0
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            while True:
                line = self.rfile.readline(65536)
                size = int(line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline(65536) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                rem = size
                while rem > 0:
                    chunk = self.rfile.read(min(rem, 65536))
                    hasher.update(chunk)
                    total += len(chunk)
                    rem -= len(chunk)
                self.rfile.readline(16)
        else:
            rem = int(self.headers.get("Content-Length", "0"))
            while rem > 0:
                chunk = self.rfile.read(min(rem, 65536))
                if not chunk:
                    break
                hasher.update(chunk)
                total += len(chunk)
                rem -= len(chunk)

        self._send_json(
            200,
            {
                "path": self.path,
                "bytes": total,
                "sha256": hasher.hexdigest(),
                "prefix": self.headers.get("X-Forwarded-Prefix", ""),
                "auth": self.headers.get("Authorization", ""),
            },
        )

    def do_DELETE(self) -> None:
        self._send_json(
            200,
            {
                "method": "DELETE",
                "path": self.path,
                "prefix": self.headers.get("X-Forwarded-Prefix", ""),
            },
        )


def _start_threaded_server(server: ThreadingHTTPServer) -> threading.Thread:
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


class GpuDiagnosisAndPortalCmdTests(unittest.TestCase):
    REQUIRED_KEYS = {
        "profile",
        "recommended_gl_driver",
        "recommend_hw3d",
        "has_virtualgl",
        "dri_nodes",
        "gpu_names",
        "reason",
        "hints",
    }

    def test_wsl2_d3d12_with_and_without_lib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wsl_dir = Path(tmp)
            (wsl_dir / "libd3d12.so").write_bytes(b"")
            res = wkc.diagnose_gpu_rendering(
                dxg_exists=True,
                wsl_lib_dir=wsl_dir,
                dri_nodes=[],
                nvidia_smi_output="NVIDIA GeForce RTX 4090\n",
                has_vglrun=False,
                vendor_map={},
            )
            self.assertEqual(set(res.keys()), self.REQUIRED_KEYS)
            self.assertEqual(res["profile"], "wsl2_d3d12")
            self.assertEqual(res["recommended_gl_driver"], "d3d12")
            self.assertFalse(res["recommend_hw3d"])
            self.assertFalse(res["has_virtualgl"])
            self.assertEqual(res["gpu_names"], ["NVIDIA GeForce RTX 4090"])

            empty_dir = Path(tmp) / "empty"
            empty_dir.mkdir()
            res_missing = wkc.diagnose_gpu_rendering(
                dxg_exists=True,
                wsl_lib_dir=empty_dir,
                dri_nodes=[],
                nvidia_smi_output="",
                has_vglrun=False,
                vendor_map={},
            )
            self.assertEqual(res_missing["profile"], "wsl2_d3d12")
            self.assertEqual(res_missing["recommended_gl_driver"], "llvmpipe")
            self.assertFalse(res_missing["recommend_hw3d"])

    def test_nvidia_headless_datacenter(self) -> None:
        res = wkc.diagnose_gpu_rendering(
            dxg_exists=False,
            wsl_lib_dir="/nonexistent",
            dri_nodes=[],
            nvidia_smi_output="NVIDIA A100-SXM4-80GB\nNVIDIA A100-SXM4-80GB\n",
            has_vglrun=False,
            vendor_map={},
        )
        self.assertEqual(res["profile"], "nvidia_headless_datacenter")
        self.assertEqual(res["recommended_gl_driver"], "llvmpipe")
        self.assertFalse(res["recommend_hw3d"])
        self.assertEqual(len(res["gpu_names"]), 2)

    def test_nvidia_desktop_dri(self) -> None:
        res = wkc.diagnose_gpu_rendering(
            dxg_exists=False,
            wsl_lib_dir="/nonexistent",
            dri_nodes=["/dev/dri/renderD128"],
            nvidia_smi_output="NVIDIA GeForce RTX 4080\n",
            has_vglrun=True,
            vendor_map={"/dev/dri/renderD128": "0x10de"},
        )
        self.assertEqual(res["profile"], "nvidia_desktop_dri")
        self.assertEqual(res["recommended_gl_driver"], "llvmpipe")
        self.assertFalse(res["recommend_hw3d"])
        self.assertTrue(res["has_virtualgl"])

    def test_amd_intel_dri3(self) -> None:
        for vendor in ("0x1002", "0x8086"):
            res = wkc.diagnose_gpu_rendering(
                dxg_exists=False,
                wsl_lib_dir="/nonexistent",
                dri_nodes=["/dev/dri/renderD128"],
                nvidia_smi_output="",
                has_vglrun=False,
                vendor_map={"renderD128": vendor},
            )
            self.assertEqual(res["profile"], "amd_intel_dri3")
            self.assertEqual(res["recommended_gl_driver"], "system")
            self.assertTrue(res["recommend_hw3d"])
            self.assertTrue(any("--hw3d" in h for h in res["hints"]))

    def test_cpu_llvmpipe_and_unknown_vendor(self) -> None:
        res_cpu = wkc.diagnose_gpu_rendering(
            dxg_exists=False,
            wsl_lib_dir="/nonexistent",
            dri_nodes=[],
            nvidia_smi_output="",
            has_vglrun=False,
            vendor_map={},
        )
        self.assertEqual(res_cpu["profile"], "cpu_llvmpipe")
        self.assertEqual(res_cpu["recommended_gl_driver"], "llvmpipe")
        self.assertFalse(res_cpu["recommend_hw3d"])

        res_unk = wkc.diagnose_gpu_rendering(
            dxg_exists=False,
            wsl_lib_dir="/nonexistent",
            dri_nodes=["/dev/dri/renderD128"],
            nvidia_smi_output="",
            has_vglrun=False,
            vendor_map={"/dev/dri/renderD128": "0x1af4"},
        )
        self.assertEqual(res_unk["profile"], "cpu_llvmpipe")
        self.assertFalse(res_unk["recommend_hw3d"])

    def test_diagnose_gpu_cli_json_and_text(self) -> None:
        proc_json = subprocess.run(
            [sys.executable, str(CONFIG_SCRIPT), "diagnose-gpu", "--json"],
            check=True,
            capture_output=True,
            text=True,
        )
        parsed = json.loads(proc_json.stdout)
        self.assertEqual(set(parsed.keys()), self.REQUIRED_KEYS)
        self.assertIn(
            parsed["profile"],
            {"wsl2_d3d12", "nvidia_headless_datacenter", "nvidia_desktop_dri", "amd_intel_dri3", "cpu_llvmpipe"},
        )
        proc_text = subprocess.run(
            [sys.executable, str(CONFIG_SCRIPT), "diagnose-gpu"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("GPU Profile", proc_text.stdout)
        self.assertIn("Recommended GL Driver", proc_text.stdout)

    def test_portal_cmd_cli_nul_and_validation(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(CONFIG_SCRIPT),
                "portal-cmd",
                "--script",
                str(PORTAL_SCRIPT),
                "--listen-host",
                "0.0.0.0",
                "--listen-port",
                "6900",
                "--upstream-stream-url",
                "https://127.0.0.1:6901",
                "--upstream-files-url",
                "https://127.0.0.1:6902",
                "--user",
                "alice",
                "--passwd-file",
                "/tmp/pw",
                "--ssl",
                "1",
                "--cert",
                "/tmp/cert.pem",
                "--key",
                "/tmp/key.pem",
                "--backend",
                "selkies",
                "--title",
                "My Studio",
                "--nul",
            ],
            check=True,
            capture_output=True,
        )
        argv = [part.decode("utf-8") for part in proc.stdout.split(b"\0") if part]
        self.assertEqual(argv[0], sys.executable)
        self.assertIn(str(PORTAL_SCRIPT), argv)
        self.assertIn("--upstream-stream-url", argv)
        self.assertIn("--upstream-files-url", argv)
        self.assertIn("--ssl-cert", argv)
        self.assertIn("--ssl-key", argv)
        self.assertIn("--password-file", argv)
        self.assertIn("selkies", argv)
        self.assertIn("My Studio", argv)

        bad = subprocess.run(
            [
                sys.executable,
                str(CONFIG_SCRIPT),
                "portal-cmd",
                "--script",
                str(PORTAL_SCRIPT),
                "--upstream-stream-url",
                "https://127.0.0.1:6901",
                "--passwd-file",
                "/tmp/pw",
                "--ssl",
                "1",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 2)


class WebPortalProxyIntegrationTests(unittest.TestCase):
    USER = "rgbmocap"
    PASSWORD = "s3cr3t-password!"

    def setUp(self) -> None:
        self.stream_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockStreamHandler)
        self.stream_port = self.stream_srv.server_address[1]
        _start_threaded_server(self.stream_srv)

        self.files_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockFilesHandler)
        self.files_port = self.files_srv.server_address[1]
        _start_threaded_server(self.files_srv)

        cfg = wpp.PortalConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_stream=wpp.parse_upstream_url(f"http://127.0.0.1:{self.stream_port}"),
            upstream_files=wpp.parse_upstream_url(f"http://127.0.0.1:{self.files_port}"),
            user=self.USER,
            password=self.PASSWORD,
            ssl_cert="",
            ssl_key="",
            backend="kasmvnc",
            title="RGB MoCap Web Studio",
        )
        self.portal_srv = wpp.create_server(cfg)
        self.portal_port = self.portal_srv.server_address[1]
        _start_threaded_server(self.portal_srv)

    def tearDown(self) -> None:
        for srv in (self.portal_srv, self.files_srv, self.stream_srv):
            srv.shutdown()
            srv.server_close()

    def _req(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[http.client.HTTPResponse, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.portal_port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp, data
        finally:
            conn.close()

    def _login_cookie(self) -> tuple[str, str]:
        form = urlencode({"username": self.USER, "password": self.PASSWORD}).encode("utf-8")
        resp, _ = self._req(
            "POST",
            "/_portal/login",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"},
            body=form,
        )
        self.assertEqual(resp.status, 302)
        self.assertEqual(resp.headers.get("Location"), "/_portal/")
        set_cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]
        return cookie_pair, set_cookie

    def test_healthz_login_and_auth_enforcement(self) -> None:
        resp, data = self._req("GET", "/_portal/healthz")
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(data), {"ok": True, "backend": "kasmvnc"})

        resp_head, data_head = self._req("HEAD", "/_portal/healthz")
        self.assertEqual(resp_head.status, 200)
        self.assertEqual(data_head, b"")

        resp_login, login_html = self._req("GET", "/_portal/login")
        self.assertEqual(resp_login.status, 200)
        self.assertIn(b"password", login_html)
        self.assertNotIn(b"http://", login_html)
        self.assertNotIn(b"https://", login_html)

        for html_path in ("/_portal", "/_portal/", "/"):
            r, _ = self._req("GET", html_path, headers={"Accept": "text/html"})
            self.assertEqual(r.status, 302, html_path)
            self.assertTrue((r.headers.get("Location") or "").startswith("/_portal/login"))

        for api_path in ("/", "/_files/", "/_files/api/list"):
            r, _ = self._req("GET", api_path, headers={"Accept": "application/json"})
            self.assertEqual(r.status, 401, api_path)
            self.assertIn("Basic", r.headers.get("WWW-Authenticate", ""))

        # Wrong Basic Auth rejected
        r_bad, _ = self._req(
            "GET",
            "/_files/test",
            headers={"Authorization": _basic_auth(self.USER, "wrong")},
        )
        self.assertEqual(r_bad.status, 401)

        # Bad login rejected
        r_bad_login, _ = self._req(
            "POST",
            "/_portal/login",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"},
            body=urlencode({"username": self.USER, "password": "nope"}).encode("utf-8"),
        )
        self.assertEqual(r_bad_login.status, 401)
        self.assertIsNone(r_bad_login.headers.get("Set-Cookie"))

        # Valid Basic Auth succeeds and injects loopback Basic Auth upstream
        r_ok, ok_body = self._req(
            "GET",
            "/_files/api/list?scope=uploads",
            headers={"Authorization": _basic_auth(self.USER, self.PASSWORD)},
        )
        self.assertEqual(r_ok.status, 200)
        info = json.loads(ok_body)
        self.assertEqual(info["path"], "/api/list?scope=uploads")
        self.assertEqual(info["prefix"], "/_files")
        self.assertEqual(info["auth"], _basic_auth(self.USER, self.PASSWORD))

    def test_cookie_portal_shell_files_streaming_and_logout_revocation(self) -> None:
        cookie_pair, _ = self._login_cookie()

        # Portal shell
        resp_shell, shell_html = self._req("GET", "/_portal/", headers={"Cookie": cookie_pair})
        self.assertEqual(resp_shell.status, 200)
        self.assertIn(b'src="/"', shell_html)
        self.assertIn(b'src="/_files/"', shell_html)
        self.assertIn(b'action="/_portal/logout"', shell_html)
        self.assertNotIn(b"https://", shell_html)
        self.assertNotIn(b"http://", shell_html)

        # Stream HTTP proxy with loopback Basic Auth injection and stripped portal cookie
        resp_stream, stream_body = self._req(
            "GET",
            "/app/status?x=1",
            headers={"Cookie": f"{cookie_pair}; other=val"},
        )
        self.assertEqual(resp_stream.status, 200)
        stream_info = json.loads(stream_body)
        self.assertEqual(stream_info["path"], "/app/status?x=1")
        self.assertEqual(stream_info["auth"], _basic_auth(self.USER, self.PASSWORD))
        self.assertNotIn("rgbmocap_portal_session", stream_info["cookie"])
        self.assertIn("other=val", stream_info["cookie"])

        # File Bridge proxy + Location rewrites
        r_root, _ = self._req("GET", "/_files/redirect-root", headers={"Cookie": cookie_pair})
        self.assertEqual(r_root.status, 302)
        self.assertEqual(r_root.headers.get("Location"), "/_files/uploads/clip.mp4")

        r_pref, _ = self._req("GET", "/_files/redirect-prefixed", headers={"Cookie": cookie_pair})
        self.assertEqual(r_pref.headers.get("Location"), "/_files/already")

        r_orig, _ = self._req("GET", "/_files/redirect-origin", headers={"Cookie": cookie_pair})
        self.assertEqual(r_orig.headers.get("Location"), "/_files/from-origin?ok=1")

        r_ext, _ = self._req("GET", "/_files/redirect-external", headers={"Cookie": cookie_pair})
        self.assertEqual(r_ext.headers.get("Location"), "https://example.com/outside")

        # Range 206 + HEAD + DELETE + chunked response
        r_rng, rng_body = self._req(
            "GET",
            "/_files/range-file",
            headers={"Cookie": cookie_pair, "Range": "bytes=2-5"},
        )
        self.assertEqual(r_rng.status, 206)
        self.assertEqual(rng_body, b"2345")
        self.assertEqual(r_rng.headers.get("Content-Range"), "bytes 2-5/16")

        r_head, head_body = self._req("HEAD", "/_files/range-file", headers={"Cookie": cookie_pair})
        self.assertEqual(r_head.status, 200)
        self.assertEqual(head_body, b"")
        self.assertEqual(r_head.headers.get("Content-Length"), "16")

        r_del, del_body = self._req("DELETE", "/_files/api/delete?name=a", headers={"Cookie": cookie_pair})
        self.assertEqual(r_del.status, 200)
        self.assertEqual(json.loads(del_body)["method"], "DELETE")

        r_chk, chk_body = self._req("GET", "/_files/chunked-resp", headers={"Cookie": cookie_pair})
        self.assertEqual(r_chk.status, 200)
        self.assertEqual(chk_body, b"hello-stream-world")

        # Large fixed-length streaming upload (2 MiB)
        payload = (b"RGBMOCAP" * 262144)  # 2 MiB
        expected_sha = hashlib.sha256(payload).hexdigest()
        r_up, up_body = self._req(
            "POST",
            "/_files/api/upload?scope=uploads",
            headers={"Cookie": cookie_pair, "Content-Type": "application/octet-stream"},
            body=payload,
        )
        self.assertEqual(r_up.status, 200)
        up_info = json.loads(up_body)
        self.assertEqual(up_info["bytes"], len(payload))
        self.assertEqual(up_info["sha256"], expected_sha)
        self.assertEqual(up_info["prefix"], "/_files")

        # Chunked streaming request upload
        raw_conn = socket.create_connection(("127.0.0.1", self.portal_port), timeout=10)
        try:
            part1 = b"chunk-alpha-"
            part2 = b"chunk-beta"
            req = (
                "POST /_files/api/upload HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.portal_port}\r\n"
                f"Cookie: {cookie_pair}\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
                f"{len(part1):x}\r\n".encode("ascii")
                + part1
                + b"\r\n"
                + f"{len(part2):x}\r\n".encode("ascii")
                + part2
                + b"\r\n0\r\n\r\n"
            )
            raw_conn.sendall(req)
            chunks = []
            while True:
                buf = raw_conn.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
            full = b"".join(chunks)
            _, body_bytes = full.split(b"\r\n\r\n", 1)
            chk_up = json.loads(body_bytes)
            self.assertEqual(chk_up["bytes"], len(part1) + len(part2))
            self.assertEqual(chk_up["sha256"], hashlib.sha256(part1 + part2).hexdigest())
        finally:
            raw_conn.close()

        # Logout revokes cookie server-side
        r_out, _ = self._req(
            "POST",
            "/_portal/logout",
            headers={"Cookie": cookie_pair, "Accept": "text/html"},
        )
        self.assertEqual(r_out.status, 302)
        self.assertIn("Max-Age=0", r_out.headers.get("Set-Cookie", ""))

        # Replaying old revoked cookie fails on /_portal/, /_files/test, and WS
        r_replay_html, _ = self._req(
            "GET",
            "/_portal/",
            headers={"Cookie": cookie_pair, "Accept": "text/html"},
        )
        self.assertEqual(r_replay_html.status, 302)

        r_replay_api, _ = self._req(
            "GET",
            "/_files/test",
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(r_replay_api.status, 401)

    def test_websocket_auth_and_bidirectional_echo(self) -> None:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")

        # Unauthenticated WS upgrade MUST return 401 (never 302)
        sock_unauth = socket.create_connection(("127.0.0.1", self.portal_port), timeout=10)
        try:
            sock_unauth.sendall(
                (
                    "GET /websockify HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.portal_port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            resp_bytes = sock_unauth.recv(4096)
            self.assertTrue(resp_bytes.startswith(b"HTTP/1.1 401"))
        finally:
            sock_unauth.close()

        # Authenticated WS upgrade via cookie
        cookie_pair, _ = self._login_cookie()
        sock = socket.create_connection(("127.0.0.1", self.portal_port), timeout=10)
        try:
            sock.sendall(
                (
                    "GET /websockify HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.portal_port}\r\n"
                    f"Cookie: {cookie_pair}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                self.assertTrue(chunk, "EOF waiting for 101 Switching Protocols")
                buf.extend(chunk)
            sep = buf.index(b"\r\n\r\n")
            head = bytes(buf[:sep]).decode("latin-1")
            remainder = bytes(buf[sep + 4 :])
            self.assertTrue(head.startswith("HTTP/1.1 101"))
            self.assertIn(f"Sec-WebSocket-Accept: {_ws_accept(ws_key)}", head)

            # Read initial greeting frame (may already sit in remainder)
            if remainder:
                b0, b1 = remainder[0], remainder[1]
                length = b1 & 0x7F
                greeting_raw = remainder[2 : 2 + length]
                if len(greeting_raw) < length:
                    greeting_raw += _recv_exact(sock, length - len(greeting_raw))
                self.assertEqual(b0 & 0x0F, 1)
            else:
                opcode, greeting_raw = _ws_read_frame(sock)
                self.assertEqual(opcode, 1)
            greeting = json.loads(greeting_raw)
            self.assertEqual(greeting["event"], "ready")
            self.assertEqual(greeting["auth"], _basic_auth(self.USER, self.PASSWORD))
            self.assertNotIn("rgbmocap_portal_session", greeting["cookie"])

            # Send frame and verify bidirectional echo
            sock.sendall(_ws_encode_frame(b"hello-rfb-ws", masked=True))
            op, echo = _ws_read_frame(sock)
            self.assertEqual(op, 1)
            self.assertEqual(echo, b"ECHO:hello-rfb-ws")

            sock.sendall(_ws_encode_frame(b"", opcode=8, masked=True))
            close_op, _ = _ws_read_frame(sock)
            self.assertEqual(close_op, 8)
        finally:
            sock.close()

    def test_files_503_when_unconfigured_and_sigterm_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / "pw"
            pw_file.write_text(self.PASSWORD + "\n", encoding="utf-8")
            os.chmod(pw_file, 0o600)

            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(PORTAL_SCRIPT),
                    "--listen-host",
                    "127.0.0.1",
                    "--listen-port",
                    str(port),
                    "--upstream-stream-url",
                    f"http://127.0.0.1:{self.stream_port}",
                    "--user",
                    self.USER,
                    "--password-file",
                    str(pw_file),
                    "--backend",
                    "selkies",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = False
                for _ in range(50):
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                        conn.request("GET", "/_portal/healthz")
                        resp = conn.getresponse()
                        body = json.loads(resp.read())
                        conn.close()
                        if resp.status == 200 and body == {"ok": True, "backend": "selkies"}:
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.05)
                self.assertTrue(ready, "web_portal_proxy subprocess did not become ready")

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "GET",
                    "/_files/api/list",
                    headers={"Authorization": _basic_auth(self.USER, self.PASSWORD)},
                )
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 503)
            finally:
                proc.send_signal(signal.SIGTERM)
                proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)

    @unittest.skipUnless(shutil.which("openssl"), "openssl not available")
    def test_tls_portal_and_self_signed_loopback_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert, key = _generate_self_signed_cert(Path(tmp))
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))

            https_stream = ThreadingHTTPServer(("127.0.0.1", 0), _MockStreamHandler)
            https_stream.socket = tls_ctx.wrap_socket(https_stream.socket, server_side=True)
            stream_port = https_stream.server_address[1]
            _start_threaded_server(https_stream)

            cfg = wpp.PortalConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_stream=wpp.parse_upstream_url(f"https://127.0.0.1:{stream_port}"),
                upstream_files=None,
                user=self.USER,
                password=self.PASSWORD,
                ssl_cert=str(cert),
                ssl_key=str(key),
                backend="kasmvnc",
                title="TLS Studio",
            )
            portal = wpp.create_server(cfg)
            portal_port = portal.server_address[1]
            _start_threaded_server(portal)
            try:
                client_ctx = ssl.create_default_context()
                client_ctx.check_hostname = False
                client_ctx.verify_mode = ssl.CERT_NONE
                conn = http.client.HTTPSConnection("127.0.0.1", portal_port, timeout=10, context=client_ctx)
                form = urlencode({"username": self.USER, "password": self.PASSWORD}).encode("utf-8")
                conn.request(
                    "POST",
                    "/_portal/login",
                    body=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                resp = conn.getresponse()
                resp.read()
                set_cookie = resp.headers.get("Set-Cookie", "")
                conn.close()
                self.assertEqual(resp.status, 302)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Lax", set_cookie)
                self.assertIn("Secure", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

                conn = http.client.HTTPSConnection("127.0.0.1", portal_port, timeout=10, context=client_ctx)
                conn.request("GET", "/tls-check", headers={"Cookie": cookie_pair})
                resp = conn.getresponse()
                info = json.loads(resp.read())
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(info["path"], "/tls-check")
                self.assertEqual(info["xfp"], "https")
                self.assertEqual(info["auth"], _basic_auth(self.USER, self.PASSWORD))
            finally:
                portal.shutdown()
                portal.server_close()
                https_stream.shutdown()
                https_stream.server_close()


class DockerConfigStructureTests(unittest.TestCase):
    def test_dockerfile_invariants(self) -> None:
        raw = DOCKERFILE.read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        for expected in (
            "ARG BASE_IMAGE=nvidia/cuda:12.8.0-runtime-ubuntu24.04",
            "ARG INSTALL_ALGO=flow",
            "ARG WITH_BLENDER=0",
            "ARG KASMVNC_VERSION=1.5.2",
            "ARG PREINSTALL_RUNTIME=0",
            "RGB_MOCAP_DATA=/data",
            "EXPOSE 6900 6901 6902",
            'CMD ["./scripts/web/rgbmocap-web.sh", "start", "--single-port", "--listen-all", "--foreground"]',
            "kasmvncserver",
            "uv/install.sh",
            "scripts/setup/install_linux.sh",
        ):
            self.assertIn(expected, text)

    def test_compose_invariants(self) -> None:
        raw = COMPOSE_FILE.read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        for expected in (
            "rgbmocap:",
            "driver: nvidia",
            "capabilities: [gpu]",
            '"6900:6900"',
            "./data:/data",
            "RGB_MOCAP_DATA: /data",
            "WEB_PASSWORD: ${WEB_PASSWORD:-}",
            'shm_size: "8gb"',
        ):
            self.assertIn(expected, text)

    def test_dockerignore_invariants(self) -> None:
        raw = DOCKERIGNORE_FILE.read_bytes()
        self.assertNotIn(b"\r", raw)
        lines = {line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()}
        for expected in (
            ".git",
            "runtime*/",
            "models/",
            "projects/",
            "cache/",
            "uploads/",
            "exports/",
            "character_scenes/",
            ".venv*",
            "__pycache__/",
            "*.pyc",
        ):
            self.assertIn(expected, lines)


if __name__ == "__main__":
    unittest.main()
