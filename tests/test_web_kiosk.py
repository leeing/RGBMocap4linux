"""Unit and integration tests for the RGB MoCap Linux Web Kiosk stack.

Covers ``tools/web_kiosk_config.py``, ``tools/web_file_bridge.py``, and
``scripts/web/rgbmocap-web.sh`` using only the Python 3.10+ standard library.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
import os
import shlex
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
CONFIG_SCRIPT = TOOLS_DIR / "web_kiosk_config.py"
BRIDGE_SCRIPT = TOOLS_DIR / "web_file_bridge.py"
LAUNCHER_SCRIPT = REPO_ROOT / "scripts" / "web" / "rgbmocap-web.sh"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


wkc = _load_module("web_kiosk_config", CONFIG_SCRIPT)
wfb = _load_module("web_file_bridge", BRIDGE_SCRIPT)


def _basic_auth_header(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _free_tcp_ports(count: int = 1) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(sock.getsockname()[1])
    finally:
        for sock in sockets:
            sock.close()
    return ports


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _local(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _find_app_rules(root: ET.Element) -> list[ET.Element]:
    apps = next((child for child in root if _local(child.tag) == "applications"), None)
    if apps is None:
        return []
    return [child for child in apps if _local(child.tag) == "application"]


def _child_map(elem: ET.Element) -> dict[str, str]:
    return {_local(child.tag): (child.text or "").strip() for child in elem}


def _assert_kiosk_app_rules(tc: unittest.TestCase, xml_text: str) -> ET.Element:
    tc.assertNotIn("ns0:", xml_text)
    tc.assertNotIn("xmlns:ns0", xml_text)
    root = ET.fromstring(xml_text)
    tc.assertEqual(root.tag, f"{{{wkc.OPENBOX_RC_NS}}}openbox_config")

    rules = _find_app_rules(root)
    normal_matches = [
        elem
        for elem in rules
        if elem.get("title") == "RGB MoCap*" and elem.get("type") == "normal"
    ]
    tc.assertEqual(len(normal_matches), 1, "Expected exactly one RGB MoCap* rule")
    normal_fields = _child_map(normal_matches[0])
    tc.assertEqual(normal_fields.get("decor"), "no")
    tc.assertEqual(normal_fields.get("maximized"), "yes")
    tc.assertEqual(normal_fields.get("focus"), "yes")

    dialog_matches = [
        elem for elem in rules if elem.get("type") == "dialog" and wkc._is_kiosk_dialog_rule(elem)
    ]
    tc.assertEqual(len(dialog_matches), 1, "Expected exactly one kiosk dialog rule")
    dlg = dialog_matches[0]
    dlg_fields = _child_map(dlg)
    tc.assertEqual(dlg_fields.get("decor"), "yes")
    tc.assertEqual(dlg_fields.get("focus"), "yes")
    pos = next(c for c in dlg if _local(c.tag) == "position")
    tc.assertEqual(pos.attrib, {"force": "no"})
    tc.assertEqual(_child_map(pos), {"x": "center", "y": "center"})
    return root


def _read_http_status_line(raw: bytes) -> tuple[int, str]:
    head = raw.split(b"\r\n\r\n", 1)[0]
    first_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = first_line.split(" ", 2)
    return int(parts[1]), first_line


def _raw_http_request(host: str, port: int, payload: bytes, *, close_after_send: bool = True) -> bytes:
    with socket.create_connection((host, port), timeout=5.0) as sock:
        sock.settimeout(5.0)
        sock.sendall(payload)
        if close_after_send:
            sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def _run_py(script: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        capture_output=True,
        check=False,
    )


def _parse_nul_argv(raw: bytes) -> list[str]:
    if not raw:
        return []
    assert raw.endswith(b"\0"), f"Expected trailing NUL byte, got {raw!r}"
    return [part.decode("utf-8") for part in raw[:-1].split(b"\0")]


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


class WebKioskConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rgbmocap_wkc_")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_openbox_rc_without_base_uses_minimal_fallback(self) -> None:
        menu_path = self.tmp / "menu.xml"
        out_path = self.tmp / "rc-fallback.xml"
        missing_base = self.tmp / "does-not-exist.xml"

        res = _run_py(
            CONFIG_SCRIPT,
            "openbox-rc",
            "--menu",
            str(menu_path),
            "--out",
            str(out_path),
            "--base",
            str(missing_base),
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        xml_text = out_path.read_text(encoding="utf-8")
        root = _assert_kiosk_app_rules(self, xml_text)

        menu_elem = next(c for c in root if _local(c.tag) == "menu")
        file_elems = [c for c in menu_elem if _local(c.tag) == "file"]
        self.assertEqual([c.text for c in file_elems], [str(menu_path)])

        direct_xml = wkc.build_openbox_rc_xml(menu_path, base_path=None)
        _assert_kiosk_app_rules(self, direct_xml)

    def test_openbox_rc_with_namespaced_and_non_namespaced_base(self) -> None:
        menu_path = self.tmp / "kiosk-menu.xml"
        ns_base = self.tmp / "ns-rc.xml"
        ns_base.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<openbox_config xmlns="http://openbox.org/3.4/rc">\n'
            "  <theme><name>CustomTheme</name></theme>\n"
            "  <menu><file>/old/menu.xml</file><file>/old/other.xml</file></menu>\n"
            "  <applications>\n"
            '    <application class="CustomApp"><desktop>1</desktop></application>\n'
            '    <application title="RGB MoCap*"><decor>yes</decor></application>\n'
            "  </applications>\n"
            "</openbox_config>\n",
            encoding="utf-8",
        )
        ns_out = self.tmp / "ns-out.xml"
        res_ns = _run_py(
            CONFIG_SCRIPT,
            "openbox-rc",
            "--menu",
            str(menu_path),
            "--out",
            str(ns_out),
            "--base",
            str(ns_base),
        )
        self.assertEqual(res_ns.returncode, 0, res_ns.stderr.decode("utf-8", "replace"))
        ns_text = ns_out.read_text(encoding="utf-8")
        ns_root = _assert_kiosk_app_rules(self, ns_text)
        theme_name = ns_root.find(
            f"{{{wkc.OPENBOX_RC_NS}}}theme/{{{wkc.OPENBOX_RC_NS}}}name"
        )
        self.assertIsNotNone(theme_name)
        self.assertEqual(theme_name.text, "CustomTheme")
        self.assertTrue(any(e.get("class") == "CustomApp" for e in _find_app_rules(ns_root)))
        menu_files = [
            e.text
            for e in ns_root.findall(f"{{{wkc.OPENBOX_RC_NS}}}menu/{{{wkc.OPENBOX_RC_NS}}}file")
        ]
        self.assertEqual(menu_files, [str(menu_path)])

        plain_base = self.tmp / "plain-rc.xml"
        plain_base.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<openbox_config>\n"
            "  <theme><name>PlainTheme</name></theme>\n"
            "  <menu><file>/legacy/menu.xml</file></menu>\n"
            "</openbox_config>\n",
            encoding="utf-8",
        )
        plain_out = self.tmp / "plain-out.xml"
        res_plain = _run_py(
            CONFIG_SCRIPT,
            "openbox-rc",
            "--menu",
            str(menu_path),
            "--out",
            str(plain_out),
            "--base",
            str(plain_base),
        )
        self.assertEqual(res_plain.returncode, 0, res_plain.stderr.decode("utf-8", "replace"))
        plain_text = plain_out.read_text(encoding="utf-8")
        plain_root = _assert_kiosk_app_rules(self, plain_text)
        plain_theme = plain_root.find(
            f"{{{wkc.OPENBOX_RC_NS}}}theme/{{{wkc.OPENBOX_RC_NS}}}name"
        )
        self.assertIsNotNone(plain_theme)
        self.assertEqual(plain_theme.text, "PlainTheme")

        # Idempotency: feeding the generated output back as --base must be byte-identical.
        idem_out = self.tmp / "idem-out.xml"
        res_idem = _run_py(
            CONFIG_SCRIPT,
            "openbox-rc",
            "--menu",
            str(menu_path),
            "--out",
            str(idem_out),
            "--base",
            str(ns_out),
        )
        self.assertEqual(res_idem.returncode, 0, res_idem.stderr.decode("utf-8", "replace"))
        self.assertEqual(idem_out.read_text(encoding="utf-8"), ns_text)

    def test_openbox_rc_malformed_base_and_illegal_chars(self) -> None:
        bad_base = self.tmp / "bad.xml"
        bad_base.write_text("<openbox_config><broken>", encoding="utf-8")
        out_path = self.tmp / "recovered.xml"
        wkc.write_openbox_rc(self.tmp / "m.xml", out_path, base_path=bad_base)
        _assert_kiosk_app_rules(self, out_path.read_text(encoding="utf-8"))

        with self.assertRaises(ValueError):
            wkc.build_openbox_rc_xml("bad\x01menu.xml", base_path=None)

    def test_openbox_menu_xml_escaping_and_shell_safety(self) -> None:
        marker = self.tmp / "pwned_marker"
        hostile_root = self.tmp / f"dir ' \" & < > $(touch {marker})"
        hostile_log = self.tmp / f"app ' \" & < > $(touch {marker}).log"
        hostile_url = f"https://example.test/files?a=1&b=<x>\"'$(touch {marker})"
        out_no_url = self.tmp / "menu-no-url.xml"
        out_with_url = self.tmp / "menu-url.xml"

        res1 = _run_py(
            CONFIG_SCRIPT,
            "openbox-menu",
            "--root",
            str(hostile_root),
            "--app-log",
            str(hostile_log),
            "--out",
            str(out_no_url),
        )
        self.assertEqual(res1.returncode, 0, res1.stderr.decode("utf-8", "replace"))
        root1 = ET.fromstring(out_no_url.read_text(encoding="utf-8"))
        ns = {"ob": wkc.OPENBOX_MENU_NS}
        labels1 = [elem.get("label", "") for elem in root1.findall(".//ob:item", ns)]
        self.assertFalse(any(lbl.startswith("File Bridge:") for lbl in labels1))

        res2 = _run_py(
            CONFIG_SCRIPT,
            "openbox-menu",
            "--root",
            str(hostile_root),
            "--app-log",
            str(hostile_log),
            "--out",
            str(out_with_url),
            "--files-url",
            hostile_url,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr.decode("utf-8", "replace"))
        root2 = ET.fromstring(out_with_url.read_text(encoding="utf-8"))
        items2 = root2.findall(".//ob:item", ns)
        labels2 = [elem.get("label", "") for elem in items2]
        self.assertIn(f"File Bridge: {hostile_url}", labels2)

        commands = [elem.text or "" for elem in root2.findall(".//ob:command", ns)]
        self.assertGreaterEqual(len(commands), 4)

        # Verify launch command preserves literal path inside bash -lc quoting.
        launch_tokens = shlex.split(commands[0])
        self.assertEqual(launch_tokens[:2], ["/bin/bash", "-lc"])
        self.assertEqual(
            launch_tokens[2],
            f"cd {shlex.quote(str(hostile_root))} && exec ./scripts/run/rgbmocap.sh >>{shlex.quote(str(hostile_log))} 2>&1",
        )
        syntax = subprocess.run(["/bin/bash", "-n", "-c", launch_tokens[2]], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", "replace"))

        # Execute the File Bridge notification command with a stub notify-send and verify no injection.
        stub_bin = self.tmp / "stub_bin"
        _write_exec(stub_bin / "notify-send", "#!/bin/sh\nexit 0\n")
        files_cmd = commands[3]
        files_tokens = shlex.split(files_cmd)
        self.assertEqual(files_tokens[0], "sh")
        self.assertEqual(files_tokens[1], "-c")
        self.assertEqual(files_tokens[-1], hostile_url)
        exec_env = dict(os.environ)
        exec_env["PATH"] = f"{stub_bin}:{exec_env.get('PATH', '')}"
        executed = subprocess.run(
            files_tokens,
            env=exec_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(executed.stdout, f"{hostile_url}\n")
        self.assertFalse(marker.exists(), "Shell command substitution was executed!")

    def test_kasmvnc_cmd_flags_validation_and_roundtrip(self) -> None:
        base_args = [
            "--xvnc",
            "/usr/bin/Xvnc",
            "--display",
            ":2",
            "--geometry",
            "1920x1080",
            "--bind",
            "127.0.0.1",
            "--port",
            "6901",
            "--www",
            "/tmp/kasm www dir",
            "--passwd-file",
            "/tmp/kasm passwd",
            "--fps",
            "60",
            "--desktop",
            "RGB MoCap (test)",
        ]
        res_ssl_json = _run_py(
            CONFIG_SCRIPT,
            "kasmvnc-cmd",
            *base_args,
            "--ssl",
            "1",
            "--cert",
            "/tmp/cert.pem",
            "--key",
            "/tmp/key.pem",
            "--hw3d",
            "1",
            "--dri-node",
            "/dev/dri/renderD128",
        )
        self.assertEqual(res_ssl_json.returncode, 0, res_ssl_json.stderr.decode("utf-8", "replace"))
        argv_json = json.loads(res_ssl_json.stdout.decode("utf-8"))

        res_ssl_nul = _run_py(
            CONFIG_SCRIPT,
            "kasmvnc-cmd",
            *base_args,
            "--ssl",
            "1",
            "--cert",
            "/tmp/cert.pem",
            "--key",
            "/tmp/key.pem",
            "--hw3d",
            "1",
            "--dri-node",
            "/dev/dri/renderD128",
            "--nul",
        )
        self.assertEqual(res_ssl_nul.returncode, 0, res_ssl_nul.stderr.decode("utf-8", "replace"))
        argv_nul = _parse_nul_argv(res_ssl_nul.stdout)
        self.assertEqual(argv_json, argv_nul)

        self.assertEqual(argv_json[0], "/usr/bin/Xvnc")
        self.assertEqual(argv_json[1], ":2")
        self.assertIn("-AcceptSetDesktopSize=1", argv_json)
        self.assertEqual(argv_json[argv_json.index("-interface") + 1], "127.0.0.1")
        self.assertEqual(argv_json[argv_json.index("-websocketPort") + 1], "6901")
        self.assertEqual(argv_json[argv_json.index("-sslOnly") + 1], "1")
        self.assertEqual(argv_json[argv_json.index("-cert") + 1], "/tmp/cert.pem")
        self.assertEqual(argv_json[argv_json.index("-key") + 1], "/tmp/key.pem")
        self.assertIn("-hw3d", argv_json)
        self.assertEqual(argv_json[argv_json.index("-drinode") + 1], "/dev/dri/renderD128")

        # Listen-all + ssl=0 + hw3d=0
        cmd_plain = wkc.build_kasmvnc_cmd(
            xvnc="/usr/bin/Xvnc",
            display=":4",
            geometry="1280x720",
            bind="0.0.0.0",
            port=7001,
            www="/usr/share/kasmvnc/www",
            passwd_file="/tmp/kp",
            fps=30,
            ssl=0,
            hw3d=0,
        )
        self.assertEqual(cmd_plain[cmd_plain.index("-interface") + 1], "0.0.0.0")
        self.assertEqual(cmd_plain[cmd_plain.index("-sslOnly") + 1], "0")
        self.assertNotIn("-cert", cmd_plain)
        self.assertNotIn("-key", cmd_plain)
        self.assertNotIn("-hw3d", cmd_plain)
        self.assertNotIn("-drinode", cmd_plain)

        # Validation failures via CLI
        err_hw3d = _run_py(CONFIG_SCRIPT, "kasmvnc-cmd", *base_args, "--ssl", "0", "--hw3d", "1")
        self.assertEqual(err_hw3d.returncode, 2)
        err_cert = _run_py(CONFIG_SCRIPT, "kasmvnc-cmd", *base_args, "--ssl", "1", "--key", "/k")
        self.assertEqual(err_cert.returncode, 2)
        err_key = _run_py(CONFIG_SCRIPT, "kasmvnc-cmd", *base_args, "--ssl", "1", "--cert", "/c")
        self.assertEqual(err_key.returncode, 2)

        for bad_port in (0, 65536, -1, True):
            with self.assertRaises(ValueError):
                wkc.build_kasmvnc_cmd(
                    xvnc="Xvnc",
                    display=":2",
                    geometry="1920x1080",
                    bind="127.0.0.1",
                    port=bad_port,
                    www="/w",
                    passwd_file="/p",
                    fps=60,
                    ssl=0,
                )
        for bad_fps in (0, 241, -10, False):
            with self.assertRaises(ValueError):
                wkc.build_kasmvnc_cmd(
                    xvnc="Xvnc",
                    display=":2",
                    geometry="1920x1080",
                    bind="127.0.0.1",
                    port=6901,
                    www="/w",
                    passwd_file="/p",
                    fps=bad_fps,
                    ssl=0,
                )
        for bad_geom in ("1920", "0x1080", "1920x0", "1920X1080", "abc"):
            with self.assertRaises(ValueError):
                wkc.build_kasmvnc_cmd(
                    xvnc="Xvnc",
                    display=":2",
                    geometry=bad_geom,
                    bind="127.0.0.1",
                    port=6901,
                    www="/w",
                    passwd_file="/p",
                    fps=60,
                    ssl=0,
                )

    def test_selkies_cmd_modern_and_gstreamer(self) -> None:
        modern_loopback = wkc.build_selkies_cmd(
            variant="modern",
            bin_path="/usr/local/bin/selkies",
            bind="127.0.0.1",
            port=8080,
            user="alice",
            passwd_file="/tmp/pw",
            fps=60,
            mode="websockets",
            encoder="h264enc",
            ssl=1,
            cert="/tmp/cert.pem",
            key="/tmp/key.pem",
            audio=1,
            audio_device="rgbmocap_out.monitor",
        )
        self.assertIn("--addr=127.0.0.1", modern_loopback)
        self.assertNotIn("--public", modern_loopback)
        self.assertIn("--mode=websockets", modern_loopback)
        self.assertIn("--enable-https=true", modern_loopback)
        self.assertIn("--https-cert=/tmp/cert.pem", modern_loopback)
        self.assertIn("--https-key=/tmp/key.pem", modern_loopback)
        self.assertIn("--audio-enabled=true", modern_loopback)
        self.assertIn("--audio-device-name=rgbmocap_out.monitor", modern_loopback)
        self.assertIn("--basic-auth-password-file=/tmp/pw", modern_loopback)

        modern_public = wkc.build_selkies_cmd(
            variant="modern",
            bin_path="/usr/local/bin/selkies",
            bind="0.0.0.0",
            port=8080,
            user="alice",
            passwd_file="/tmp/pw",
            fps=30,
            mode="webrtc",
            encoder="vp8enc",
            ssl=0,
            audio=0,
        )
        self.assertIn("--public", modern_public)
        self.assertFalse(any(arg.startswith("--addr=") for arg in modern_public))
        self.assertIn("--mode=webrtc", modern_public)
        self.assertIn("--enable-https=false", modern_public)
        self.assertFalse(any(arg.startswith("--https-cert=") for arg in modern_public))
        self.assertIn("--audio-enabled=false", modern_public)
        self.assertFalse(any(arg.startswith("--audio-device-name=") for arg in modern_public))

        gst_audio = wkc.build_selkies_cmd(
            variant="gstreamer",
            bin_path="/usr/local/bin/selkies-gstreamer",
            bind="0.0.0.0",
            port=8080,
            user="alice",
            passwd_file="/tmp/secret-pass-file",
            fps=60,
            mode="websockets",
            encoder="x264enc",
            ssl=1,
            audio=1,
            web_root="/opt/selkies/www",
        )
        self.assertIn("--audio_channels=2", gst_audio)
        self.assertNotIn("--enable_audio=false", gst_audio)
        self.assertIn("--web_root=/opt/selkies/www", gst_audio)
        self.assertFalse(any("password" in arg.lower() for arg in gst_audio))
        self.assertFalse(any("/tmp/secret-pass-file" in arg for arg in gst_audio))

        gst_no_audio = wkc.build_selkies_cmd(
            variant="gstreamer",
            bin_path="/usr/local/bin/selkies-gstreamer",
            bind="127.0.0.1",
            port=8080,
            user="alice",
            passwd_file="/tmp/secret-pass-file",
            fps=60,
            mode="websockets",
            encoder="x264enc",
            ssl=0,
            audio=0,
        )
        self.assertIn("--enable_audio=false", gst_no_audio)
        self.assertNotIn("--audio_channels=2", gst_no_audio)
        self.assertFalse(any(arg.startswith("--web_root=") for arg in gst_no_audio))
        self.assertFalse(any("password" in arg.lower() for arg in gst_no_audio))

        # CLI JSON vs --nul round-trip
        cli_args = [
            "selkies-cmd",
            "--variant",
            "modern",
            "--bin",
            "/usr/bin/selkies",
            "--bind",
            "0.0.0.0",
            "--port",
            "8080",
            "--user",
            "rgbmocap",
            "--passwd-file",
            "/tmp/pass file",
            "--fps",
            "60",
            "--mode",
            "webrtc",
            "--encoder",
            "h264enc",
            "--ssl",
            "0",
            "--audio",
            "0",
        ]
        res_json = _run_py(CONFIG_SCRIPT, *cli_args)
        res_nul = _run_py(CONFIG_SCRIPT, *cli_args, "--nul")
        self.assertEqual(res_json.returncode, 0)
        self.assertEqual(res_nul.returncode, 0)
        self.assertEqual(json.loads(res_json.stdout.decode("utf-8")), _parse_nul_argv(res_nul.stdout))


class WebFileBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rgbmocap_wfb_")
        self.tmp = Path(self._tmp.name)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.secret_file = self.outside / "secret.txt"
        self.secret_file.write_bytes(b"TOP-SECRET-DATA")
        self.password = "BridgePass99!"
        self.user = "mocap"
        self.auth = {"Authorization": _basic_auth_header(self.user, self.password)}
        self.addCleanup(self._tmp.cleanup)

    def _start_server(
        self,
        *,
        max_upload_bytes: int = 1024 * 1024,
        cert: Path | None = None,
        key: Path | None = None,
        kiosk_url: str | None = "https://127.0.0.1:6901/",
    ) -> tuple[Any, int]:
        server = wfb.make_server(
            host="127.0.0.1",
            port=0,
            data_root=self.data_root,
            user=self.user,
            password=self.password,
            max_upload_bytes=max_upload_bytes,
            kiosk_url=kiosk_url,
            cert=cert,
            key=key,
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
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _assert_security_headers(self, headers: dict[str, str]) -> None:
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(headers.get("x-frame-options"), "SAMEORIGIN")

    def test_sanitize_filename_and_resolve_scoped_path(self) -> None:
        self.assertEqual(wfb.sanitize_filename("clip.mp4"), "clip.mp4")
        self.assertEqual(wfb.sanitize_filename("/tmp/dir/clip.mp4"), "clip.mp4")
        self.assertEqual(wfb.sanitize_filename(r"C:\Users\bob\video.mov"), "video.mov")
        self.assertEqual(wfb.sanitize_filename(r"a/b\c/d.webm"), "d.webm")

        for bad in (
            "",
            "   ",
            ".",
            "..",
            "/a/b/",
            "bad\x00.mp4",
            "bad\n.mp4",
            "bad\x7f.mp4",
            ".partial.abc",
            ".PARTIAL.xyz",
            "a" * 256,
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                wfb.sanitize_filename(bad)

        scope = self.tmp / "scope"
        scope.mkdir()
        (scope / "sub").mkdir()
        inside_file = scope / "sub" / "ok.txt"
        inside_file.write_text("ok", encoding="utf-8")

        resolved, rel = wfb.resolve_scoped_path(scope, "sub/ok.txt")
        self.assertEqual(resolved, inside_file.resolve())
        self.assertEqual(rel, "sub/ok.txt")

        root_res, root_rel = wfb.resolve_scoped_path(scope, "", allow_empty=True)
        self.assertEqual(root_res, scope.resolve())
        self.assertEqual(root_rel, "")

        esc_link = scope / "escape.txt"
        esc_link.symlink_to(self.secret_file)
        esc_dir_link = scope / "escape_dir"
        esc_dir_link.symlink_to(self.outside)

        for bad_path in (
            "../secret.txt",
            "sub/../../secret.txt",
            "/etc/passwd",
            r"sub\ok.txt",
            "ok\x00.txt",
            "escape.txt",
            "escape_dir/secret.txt",
        ):
            with self.assertRaises(PermissionError, msg=f"Should reject {bad_path!r}"):
                wfb.resolve_scoped_path(scope, bad_path)

    def test_non_loopback_startup_refusal(self) -> None:
        with self.assertRaises(ValueError):
            wfb.make_server(host="0.0.0.0", port=0, data_root=self.data_root)
        with self.assertRaises(ValueError):
            wfb.make_server(
                host="0.0.0.0",
                port=0,
                data_root=self.data_root,
                allow_no_auth=True,
            )
        pw_file = self.tmp / "pw"
        pw_file.write_text("secret\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            wfb.make_server(
                host="127.0.0.1",
                port=0,
                data_root=self.data_root,
                allow_no_auth=True,
                password_file=pw_file,
            )
        cli = _run_py(
            BRIDGE_SCRIPT,
            "--host",
            "0.0.0.0",
            "--port",
            "0",
            "--data-root",
            str(self.data_root),
            "--allow-no-auth",
        )
        self.assertNotEqual(cli.returncode, 0)

    def test_auth_headers_and_listing(self) -> None:
        _, port = self._start_server()

        # Unauthenticated /healthz
        status, headers, body = self._request(port, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})
        self._assert_security_headers(headers)

        # Unauthenticated / and /api/list
        for path in ("/", "/api/list?scope=uploads"):
            status, headers, _ = self._request(port, "GET", path)
            self.assertEqual(status, 401)
            self.assertIn("www-authenticate", headers)
            self.assertTrue(headers["www-authenticate"].startswith("Basic realm="))

        # Wrong password
        bad_auth = {"Authorization": _basic_auth_header(self.user, "wrong")}
        status, headers, _ = self._request(port, "GET", "/api/list?scope=uploads", headers=bad_auth)
        self.assertEqual(status, 401)
        self.assertIn("www-authenticate", headers)

        # Right Basic Auth on /
        status, headers, body = self._request(port, "GET", "/", headers=self.auth)
        self.assertEqual(status, 200)
        self._assert_security_headers(headers)
        self.assertIn("content-security-policy", headers)
        self.assertIn(b"RGB MoCap File Bridge", body)

        # Missing projects/ returns empty list cleanly without creating projects/
        self.assertFalse((self.data_root / "projects").exists())
        status, headers, body = self._request(port, "GET", "/api/list?scope=projects", headers=self.auth)
        self.assertEqual(status, 200)
        self._assert_security_headers(headers)
        payload = json.loads(body)
        self.assertTrue(payload["readonly"])
        self.assertEqual(payload["entries"], [])
        self.assertFalse((self.data_root / "projects").exists())

        # Hide .partial.* files in uploads/
        uploads = self.data_root / "uploads"
        (uploads / ".partial.hidden").write_bytes(b"tmp")
        (uploads / "visible.txt").write_bytes(b"hello")
        status, _, body = self._request(port, "GET", "/api/list?scope=uploads", headers=self.auth)
        self.assertEqual(status, 200)
        names = [entry["name"] for entry in json.loads(body)["entries"]]
        self.assertEqual(names, ["visible.txt"])

        status, _, _ = self._request(port, "GET", "/files/uploads/.partial.hidden", headers=self.auth)
        self.assertEqual(status, 404)

    def test_upload_validation_disambiguation_and_cleanup(self) -> None:
        _, port = self._start_server(max_upload_bytes=64)
        uploads = self.data_root / "uploads"

        # POST upload success
        status, _, body = self._request(
            port,
            "POST",
            "/api/upload?name=clip.mp4",
            body=b"first-bytes",
            headers={**self.auth, "Content-Length": "11"},
        )
        self.assertEqual(status, 201)
        data = json.loads(body)
        self.assertEqual(data["name"], "clip.mp4")
        self.assertEqual((uploads / "clip.mp4").read_bytes(), b"first-bytes")

        # Duplicate filename auto-disambiguation
        status, _, body = self._request(
            port,
            "POST",
            "/api/upload?name=clip.mp4",
            body=b"second",
            headers={**self.auth, "Content-Length": "6"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["name"], "clip (1).mp4")
        self.assertEqual((uploads / "clip.mp4").read_bytes(), b"first-bytes")
        self.assertEqual((uploads / "clip (1).mp4").read_bytes(), b"second")

        # Overwrite=1 replaces existing file
        status, _, body = self._request(
            port,
            "POST",
            "/api/upload?name=clip.mp4&overwrite=1",
            body=b"replaced",
            headers={**self.auth, "Content-Length": "8"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["name"], "clip.mp4")
        self.assertEqual((uploads / "clip.mp4").read_bytes(), b"replaced")

        # PUT /api/upload/<filename>
        status, _, body = self._request(
            port,
            "PUT",
            "/api/upload/my%20take.mp4",
            body=b"put-payload",
            headers={**self.auth, "Content-Length": "11"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["name"], "my take.mp4")
        self.assertEqual((uploads / "my take.mp4").read_bytes(), b"put-payload")

        # Non-uploads scope rejected (POST and PUT)
        for method, path in (
            ("POST", "/api/upload?name=a.bin&scope=exports"),
            ("POST", "/api/upload?name=a.bin&scope=projects"),
            ("PUT", "/api/upload/a.bin?scope=exports"),
            ("PUT", "/api/upload/a.bin?scope=projects"),
        ):
            status, _, _ = self._request(
                port,
                method,
                path,
                body=b"x",
                headers={**self.auth, "Content-Length": "1"},
            )
            self.assertEqual(status, 403, f"Expected 403 for {method} {path}")

        # Oversize upload -> 413
        oversize = b"A" * 65
        status, _, _ = self._request(
            port,
            "POST",
            "/api/upload?name=big.bin",
            body=oversize,
            headers={**self.auth, "Content-Length": str(len(oversize))},
        )
        self.assertEqual(status, 413)
        self.assertFalse((uploads / "big.bin").exists())

        # Missing Content-Length -> 411 (raw socket so http.client cannot inject one)
        raw_missing_cl = (
            f"POST /api/upload?name=nocl.bin HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: {self.auth['Authorization']}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        code, _ = _read_http_status_line(_raw_http_request("127.0.0.1", port, raw_missing_cl))
        self.assertEqual(code, 411)

        # Negative / malformed / conflicting Content-Length -> 400
        for extra_headers in (
            "Content-Length: -5\r\n",
            "Content-Length: abc\r\n",
            "Content-Length: 4\r\nContent-Length: 8\r\n",
        ):
            raw_bad_cl = (
                f"POST /api/upload?name=badcl.bin HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Authorization: {self.auth['Authorization']}\r\n"
                f"{extra_headers}"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            code, _ = _read_http_status_line(_raw_http_request("127.0.0.1", port, raw_bad_cl))
            self.assertEqual(code, 400)

        # Short/aborted upload -> 400 and zero leftover .partial.*
        raw_short = (
            f"POST /api/upload?name=short.bin HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: {self.auth['Authorization']}\r\n"
            f"Content-Length: 40\r\n"
            f"Connection: close\r\n\r\n"
            f"1234567890"
        ).encode("ascii")
        code, _ = _read_http_status_line(_raw_http_request("127.0.0.1", port, raw_short))
        self.assertEqual(code, 400)
        self.assertFalse((uploads / "short.bin").exists())

        # Errored promotion (overwrite existing directory) -> 403 and zero leftover .partial.*
        (uploads / "adir").mkdir()
        status, _, _ = self._request(
            port,
            "POST",
            "/api/upload?name=adir&overwrite=1",
            body=b"nope",
            headers={**self.auth, "Content-Length": "4"},
        )
        self.assertEqual(status, 403)
        time.sleep(0.05)
        partials = [p.name for p in uploads.iterdir() if p.name.startswith(".partial.")]
        self.assertEqual(partials, [])

    def test_download_ranges_disposition_and_traversal_blocking(self) -> None:
        _, port = self._start_server()
        uploads = self.data_root / "uploads"
        sample_bytes = b"abcdefghijklmnopqrstuvwxyz"
        (uploads / "sample.mp4").write_bytes(sample_bytes)
        (uploads / "frame.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (uploads / "vector.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")

        # Symlink escapes
        (uploads / "escape_link").symlink_to(self.secret_file)
        (uploads / "escape_dir").symlink_to(self.outside)

        # GET & HEAD full download
        status, headers, body = self._request(
            port, "GET", "/files/uploads/sample.mp4", headers=self.auth
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, sample_bytes)
        self.assertEqual(headers.get("accept-ranges"), "bytes")
        self.assertTrue(headers.get("content-disposition", "").startswith("attachment;"))
        self._assert_security_headers(headers)

        status, head_headers, head_body = self._request(
            port, "HEAD", "/files/uploads/sample.mp4", headers=self.auth
        )
        self.assertEqual(status, 200)
        self.assertEqual(head_body, b"")
        self.assertEqual(head_headers.get("content-length"), str(len(sample_bytes)))

        # Range requests
        status, headers, body = self._request(
            port,
            "GET",
            "/files/uploads/sample.mp4",
            headers={**self.auth, "Range": "bytes=0-9"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"), "bytes 0-9/26")
        self.assertEqual(body, b"abcdefghij")

        status, headers, body = self._request(
            port,
            "GET",
            "/files/uploads/sample.mp4",
            headers={**self.auth, "Range": "bytes=-5"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"), "bytes 21-25/26")
        self.assertEqual(body, b"vwxyz")

        status, headers, body = self._request(
            port,
            "GET",
            "/files/uploads/sample.mp4",
            headers={**self.auth, "Range": "bytes=20-"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"), "bytes 20-25/26")
        self.assertEqual(body, b"uvwxyz")

        for bad_range in ("bytes=99-100", "bytes=10-5", "bytes=0-1,3-4", "items=0-5"):
            status, headers, _ = self._request(
                port,
                "GET",
                "/files/uploads/sample.mp4",
                headers={**self.auth, "Range": bad_range},
            )
            self.assertEqual(status, 416, f"Expected 416 for {bad_range}")
            self.assertEqual(headers.get("content-range"), "bytes */26")

        # Inline video/image vs attachment SVG
        for inline_name in ("sample.mp4", "frame.png"):
            status, headers, _ = self._request(
                port, "GET", f"/files/uploads/{inline_name}?inline=1", headers=self.auth
            )
            self.assertEqual(status, 200)
            self.assertTrue(headers.get("content-disposition", "").startswith("inline;"))

        status, headers, _ = self._request(
            port, "GET", "/files/uploads/vector.svg?inline=1", headers=self.auth
        )
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("content-disposition", "").startswith("attachment;"))

        # Traversal and symlink escapes strictly 403
        for attack_path in (
            "/files/uploads/../outside/secret.txt",
            "/files/uploads/%2e%2e/outside/secret.txt",
            "/files/uploads/sub%2f..%2fsecret.txt",
            "/files/uploads/sub%5csecret.txt",
            "/files/uploads/a%00b",
            "/files/uploads/escape_link",
            "/files/uploads/escape_dir/secret.txt",
        ):
            status, _, body = self._request(port, "GET", attack_path, headers=self.auth)
            self.assertEqual(status, 403, f"Expected 403 for {attack_path}")
            self.assertNotIn(b"TOP-SECRET-DATA", body)

    def test_delete_endpoint_scoping_and_safety(self) -> None:
        _, port = self._start_server()
        uploads = self.data_root / "uploads"
        exports = self.data_root / "exports"
        projects = self.data_root / "projects"
        projects.mkdir()

        up_file = uploads / "del_me.txt"
        up_file.write_text("bye", encoding="utf-8")
        exp_file = exports / "exp_me.fbx"
        exp_file.write_text("fbx", encoding="utf-8")
        proj_file = projects / "keep.json"
        proj_file.write_text("{}", encoding="utf-8")
        sub_dir = uploads / "folder"
        sub_dir.mkdir()
        esc_link = uploads / "esc_link"
        esc_link.symlink_to(self.secret_file)

        # Delete regular file in uploads and exports
        status, _, body = self._request(
            port, "DELETE", "/api/file?scope=uploads&path=del_me.txt", headers=self.auth
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": "del_me.txt"})
        self.assertFalse(up_file.exists())

        status, _, body = self._request(
            port, "DELETE", "/api/file?scope=exports&path=exp_me.fbx", headers=self.auth
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": "exp_me.fbx"})
        self.assertFalse(exp_file.exists())

        # Reject projects (403)
        status, _, _ = self._request(
            port, "DELETE", "/api/file?scope=projects&path=keep.json", headers=self.auth
        )
        self.assertEqual(status, 403)
        self.assertTrue(proj_file.exists())

        # Reject directory (400 or 403)
        status, _, _ = self._request(
            port, "DELETE", "/api/file?scope=uploads&path=folder", headers=self.auth
        )
        self.assertIn(status, (400, 403))
        self.assertTrue(sub_dir.is_dir())

        # Reject escaping symlink (403)
        status, _, _ = self._request(
            port, "DELETE", "/api/file?scope=uploads&path=esc_link", headers=self.auth
        )
        self.assertEqual(status, 403)
        self.assertTrue(esc_link.is_symlink())
        self.assertTrue(self.secret_file.exists())

    def test_tls_https_roundtrip(self) -> None:
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl not installed")

        cert_path = self.tmp / "cert.pem"
        key_path = self.tmp / "key.pem"
        gen = subprocess.run(
            [
                openssl,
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
            capture_output=True,
            check=False,
        )
        self.assertEqual(gen.returncode, 0, gen.stderr.decode("utf-8", "replace"))

        _, port = self._start_server(cert=cert_path, key=key_path)
        ctx = ssl.create_default_context(cafile=str(cert_path))

        def _https(method: str, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=5.0)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        status, body = _https("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})

        status, _ = _https("GET", "/api/list?scope=uploads")
        self.assertEqual(status, 401)

        payload = b"tls-video-bytes"
        status, _ = _https(
            "POST",
            "/api/upload?name=secure.mp4",
            body=payload,
            headers={**self.auth, "Content-Length": str(len(payload))},
        )
        self.assertEqual(status, 201)

        status, body = _https("GET", "/files/uploads/secure.mp4", headers=self.auth)
        self.assertEqual(status, 200)
        self.assertEqual(body, payload)


class WebLauncherScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rgbmocap_websh_")
        self.tmp = Path(self._tmp.name)
        self.web_dir = self.tmp / "web_dir"
        self.data_dir = self.tmp / "data_dir"
        self.stub_bin = self.tmp / "stub_bin"
        self.stub_bin.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["WEB_DIR"] = str(self.web_dir)
        env["RGB_MOCAP_DATA"] = str(self.data_dir)
        env["PATH"] = f"{self.stub_bin}:{env.get('PATH', '/usr/bin:/bin')}"
        for key in (
            "WEB_PASSWORD",
            "WEB_SINGLE_PORT",
            "WEB_PORTAL_PORT",
            "WEB_SYNC_DRIVE_ROOT",
            "WEB_RCLONE_REMOTE",
            "KASMVNC_VERSION",
            "KASMVNC_XVNC",
            "KASMVNC_PASSWD_BIN",
            "KASMVNC_WWW_DIR",
            "KASMVNC_SKIP_VERSION_CHECK",
            "SELKIES_BIN",
            "SELKIES_GSTREAMER_BIN",
        ):
            env.pop(key, None)
        if extra:
            env.update(extra)
        return env

    def _run_launcher(
        self,
        *args: str,
        env_extra: dict[str, str] | None = None,
        timeout: float = 20.0,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(LAUNCHER_SCRIPT), *args],
            cwd=str(REPO_ROOT),
            env=self._base_env(env_extra),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _kill_leftover_pids(self) -> None:
        if not self.web_dir.is_dir():
            return
        for pid_file in self.web_dir.glob("*.pid"):
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if not _pid_alive(pid):
                    break
                try:
                    os.killpg(pid, sig)
                except OSError:
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        pass
                time.sleep(0.2)

    def test_syntax_help_and_doctor(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(LAUNCHER_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        help_res = self._run_launcher("--help")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("Usage:", help_res.stdout)
        self.assertIn("--backend", help_res.stdout)

        doc_res = self._run_launcher("doctor")
        self.assertEqual(doc_res.returncode, 0, doc_res.stderr)
        self.assertIn("RGB MoCap Web Desktop Doctor", doc_res.stdout)

    def test_dry_run_kasmvnc_selkies_and_auto_fallback(self) -> None:
        # Stub KasmVNC Xvnc
        kasm_xvnc = _write_exec(
            self.stub_bin / "Xvnc",
            '#!/bin/sh\nif [ "$1" = "-version" ]; then\n  echo "Xvnc KasmVNC 1.3.3"\n  exit 0\nfi\nexit 0\n',
        )
        res_kasm = self._run_launcher("--backend", "kasmvnc", "--dry-run", "--no-audio")
        self.assertEqual(res_kasm.returncode, 0, res_kasm.stderr)
        self.assertFalse(self.web_dir.exists(), "--dry-run must not create WEB_DIR")
        self.assertIn("Xvnc", res_kasm.stdout)
        self.assertIn("-AcceptSetDesktopSize=1", res_kasm.stdout)
        self.assertIn("-websocketPort", res_kasm.stdout)
        self.assertIn("web_file_bridge.py", res_kasm.stdout)

        # Stub modern selkies: loopback vs listen-all + --webrtc
        modern_selkies = _write_exec(self.stub_bin / "selkies", "#!/bin/sh\nexit 0\n")
        res_s_local = self._run_launcher(
            "--backend",
            "selkies",
            "--localhost",
            "--dry-run",
            "--no-audio",
            env_extra={"SELKIES_BIN": str(modern_selkies)},
        )
        self.assertEqual(res_s_local.returncode, 0, res_s_local.stderr)
        self.assertFalse(self.web_dir.exists())
        self.assertIn("--addr=127.0.0.1", res_s_local.stdout)
        self.assertNotIn("--public", res_s_local.stdout)
        self.assertIn("--mode=websockets", res_s_local.stdout)

        res_s_pub = self._run_launcher(
            "--backend",
            "selkies",
            "--listen-all",
            "--webrtc",
            "--dry-run",
            "--no-audio",
            env_extra={"SELKIES_BIN": str(modern_selkies)},
        )
        self.assertEqual(res_s_pub.returncode, 0, res_s_pub.stderr)
        self.assertIn("--public", res_s_pub.stdout)
        self.assertNotIn("--addr=", res_s_pub.stdout)
        self.assertIn("--mode=webrtc", res_s_pub.stdout)

        # Legacy selkies-gstreamer: password redacted and not printed on argv
        gst_selkies = _write_exec(self.stub_bin / "selkies-gstreamer", "#!/bin/sh\nexit 0\n")
        secret = "SuperSecretDryRunPass123"
        res_gst = self._run_launcher(
            "--backend",
            "selkies",
            "--dry-run",
            "--no-audio",
            env_extra={
                "SELKIES_BIN": "/nonexistent/selkies",
                "SELKIES_GSTREAMER_BIN": str(gst_selkies),
                "WEB_PASSWORD": secret,
            },
        )
        self.assertEqual(res_gst.returncode, 0, res_gst.stderr)
        self.assertIn("selkies (gstreamer)", res_gst.stdout)
        self.assertIn("BASIC_AUTH_PASSWORD=<redacted>", res_gst.stdout)
        self.assertNotIn(secret, res_gst.stdout)
        self.assertNotIn(secret, res_gst.stderr)

        # --backend auto skips TigerVNC Xvnc and selects selkies
        tiger_xvnc = _write_exec(
            kasm_xvnc,
            '#!/bin/sh\nif [ "$1" = "-version" ]; then\n  echo "Xvnc TigerVNC 1.13.1"\n  exit 0\nfi\nexit 0\n',
        )
        res_auto = self._run_launcher(
            "--backend",
            "auto",
            "--dry-run",
            "--no-audio",
            env_extra={
                "KASMVNC_XVNC": str(tiger_xvnc),
                "SELKIES_BIN": str(modern_selkies),
            },
        )
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
        self.assertIn("Backend        : selkies (modern)", res_auto.stdout)

    def test_mock_kasmvnc_lifecycle_start_status_passwd_stop(self) -> None:
        display = ":97"
        user = "testuser"
        initial_pw = "InitialPass123!"
        updated_pw = "UpdatedPass456!"
        web_port, files_port = _free_tcp_ports(2)
        www_dir = self.tmp / "kasm_www"
        www_dir.mkdir()
        kasm_log = self.tmp / "kasmvncpasswd.log"

        xvnc_stub = _write_exec(
            self.stub_bin / "Xvnc",
            "#!/usr/bin/env python3\n"
            "import signal, sys, time\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '-version':\n"
            "    print('Xvnc KasmVNC 1.3.3')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "time.sleep(120)\n",
        )
        passwd_stub = _write_exec(
            self.stub_bin / "kasmvncpasswd",
            "#!/usr/bin/env python3\n"
            "import hashlib, json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if '-h' in args:\n"
            "    print('Usage: kasmvncpasswd -u user -w file')\n"
            "    sys.exit(0)\n"
            f"log = Path({str(kasm_log)!r})\n"
            "with log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "u = args[args.index('-u') + 1]\n"
            "w = Path(args[args.index('-w') + 1])\n"
            "lines = sys.stdin.read().splitlines()\n"
            "pw = lines[0] if lines else ''\n"
            "w.write_text(f'{u}:{hashlib.sha256(pw.encode()).hexdigest()}\\n', encoding='utf-8')\n",
        )
        _write_exec(
            self.stub_bin / "openbox",
            "#!/usr/bin/env python3\n"
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "time.sleep(120)\n",
        )
        _write_exec(self.stub_bin / "xdpyinfo", "#!/bin/sh\nexit 0\n")
        _write_exec(self.stub_bin / "xsetroot", "#!/bin/sh\nexit 0\n")

        common_env = {
            "KASMVNC_XVNC": str(xvnc_stub),
            "KASMVNC_PASSWD_BIN": str(passwd_stub),
            "KASMVNC_WWW_DIR": str(www_dir),
        }

        def _cleanup_session() -> None:
            try:
                self._run_launcher("stop", "--display", display, env_extra=common_env, timeout=15.0)
            except Exception:
                pass
            self._kill_leftover_pids()

        self.addCleanup(_cleanup_session)

        start_res = self._run_launcher(
            "start",
            "--backend",
            "kasmvnc",
            "--localhost",
            "--http",
            "--no-audio",
            "--no-app",
            "--display",
            display,
            "--port",
            str(web_port),
            "--files-port",
            str(files_port),
            "--user",
            user,
            env_extra={**common_env, "WEB_PASSWORD": initial_pw},
        )
        self.assertEqual(start_res.returncode, 0, start_res.stderr + "\n" + start_res.stdout)

        pw_file = self.web_dir / "password"
        kasm_pw_file = self.web_dir / "kasmpasswd"
        session_env = self.web_dir / "session-97.env"
        self.assertEqual(stat.S_IMODE(pw_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(kasm_pw_file.stat().st_mode), 0o600)
        self.assertEqual(pw_file.read_text(encoding="utf-8").strip(), initial_pw)
        self.assertTrue(session_env.is_file())
        initial_kasm_hash = kasm_pw_file.read_text(encoding="utf-8")
        self.assertIn(hashlib.sha256(initial_pw.encode()).hexdigest(), initial_kasm_hash)

        # Verify kasmvncpasswd called with -u <user> -w <file> and NO -o
        kasm_calls = [json.loads(line) for line in kasm_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(kasm_calls), 1)
        self.assertNotIn("-o", kasm_calls[0])
        self.assertEqual(kasm_calls[0][kasm_calls[0].index("-u") + 1], user)
        self.assertIn("-w", kasm_calls[0])

        # Verify generated Openbox XML files are valid
        _assert_kiosk_app_rules(self, (self.web_dir / "rgbmocap-openbox-rc-97.xml").read_text(encoding="utf-8"))
        ET.fromstring((self.web_dir / "rgbmocap-openbox-menu-97.xml").read_text(encoding="utf-8"))

        # Verify live File Bridge /healthz and authenticated /api/list
        conn = http.client.HTTPConnection("127.0.0.1", files_port, timeout=5.0)
        try:
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read()), {"status": "ok"})
        finally:
            conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", files_port, timeout=5.0)
        try:
            conn.request("GET", "/api/list?scope=uploads")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
        finally:
            conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", files_port, timeout=5.0)
        try:
            conn.request(
                "GET",
                "/api/list?scope=uploads",
                headers={"Authorization": _basic_auth_header(user, initial_pw)},
            )
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(body)["scope"], "uploads")
        finally:
            conn.close()

        # Verify status
        status_res = self._run_launcher("status", "--display", display, env_extra=common_env)
        self.assertEqual(status_res.returncode, 0, status_res.stderr + "\n" + status_res.stdout)
        self.assertIn("Status: RUNNING", status_res.stdout)
        self.assertIn("Display RUNNING", status_res.stdout)
        self.assertIn("Supervisor RUNNING", status_res.stdout)
        self.assertIn("File Bridge RUNNING", status_res.stdout)

        # Verify passwd updates both files cleanly without -o
        passwd_res = self._run_launcher(
            "passwd",
            "--user",
            user,
            env_extra={**common_env, "WEB_PASSWORD": updated_pw},
        )
        self.assertEqual(passwd_res.returncode, 0, passwd_res.stderr + "\n" + passwd_res.stdout)
        self.assertEqual(stat.S_IMODE(pw_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(kasm_pw_file.stat().st_mode), 0o600)
        self.assertEqual(pw_file.read_text(encoding="utf-8").strip(), updated_pw)
        updated_kasm_hash = kasm_pw_file.read_text(encoding="utf-8")
        self.assertNotEqual(updated_kasm_hash, initial_kasm_hash)
        self.assertIn(hashlib.sha256(updated_pw.encode()).hexdigest(), updated_kasm_hash)

        kasm_calls = [json.loads(line) for line in kasm_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(kasm_calls), 2)
        self.assertNotIn("-o", kasm_calls[1])
        self.assertEqual(kasm_calls[1][kasm_calls[1].index("-u") + 1], user)
        self.assertIn("-w", kasm_calls[1])

        # Capture PIDs before stop to confirm zero leaked processes
        recorded_pids: list[int] = []
        for pid_file in self.web_dir.glob("*-97.pid"):
            recorded_pids.append(int(pid_file.read_text(encoding="utf-8").strip()))
        self.assertGreaterEqual(len(recorded_pids), 3)

        # Verify stop cleans up PIDs and session-97.env
        stop_res = self._run_launcher("stop", "--display", display, env_extra=common_env)
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr + "\n" + stop_res.stdout)
        self.assertIn("Stopped web session", stop_res.stdout)
        self.assertFalse(session_env.exists())
        self.assertEqual(list(self.web_dir.glob("*-97.pid")), [])

        deadline = time.monotonic() + 3.0
        for pid in recorded_pids:
            while _pid_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(pid), f"Process {pid} leaked after stop")

        stopped_status = self._run_launcher("status", "--display", display, env_extra=common_env)
        self.assertNotEqual(stopped_status.returncode, 0)
        self.assertIn("Status: STOPPED", stopped_status.stdout)

        with self.assertRaises(OSError):
            with socket.create_connection(("127.0.0.1", files_port), timeout=1.0):
                pass

    def _setup_mock_kasmvnc_stubs(self) -> dict[str, str]:
        www_dir = self.tmp / "kasm_www"
        www_dir.mkdir(exist_ok=True)
        xvnc_stub = _write_exec(
            self.stub_bin / "Xvnc",
            "#!/usr/bin/env python3\n"
            "import signal, sys, time\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '-version':\n"
            "    print('Xvnc KasmVNC 1.3.3')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "time.sleep(120)\n",
        )
        passwd_stub = _write_exec(
            self.stub_bin / "kasmvncpasswd",
            "#!/usr/bin/env python3\n"
            "import hashlib, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if '-h' in args:\n"
            "    print('Usage: kasmvncpasswd -u user -w file')\n"
            "    sys.exit(0)\n"
            "u = args[args.index('-u') + 1]\n"
            "w = Path(args[args.index('-w') + 1])\n"
            "lines = sys.stdin.read().splitlines()\n"
            "pw = lines[0] if lines else ''\n"
            "w.write_text(f'{u}:{hashlib.sha256(pw.encode()).hexdigest()}\\n', encoding='utf-8')\n",
        )
        _write_exec(
            self.stub_bin / "openbox",
            "#!/usr/bin/env python3\n"
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "time.sleep(120)\n",
        )
        _write_exec(self.stub_bin / "xdpyinfo", "#!/bin/sh\nexit 0\n")
        _write_exec(self.stub_bin / "xsetroot", "#!/bin/sh\nexit 0\n")
        return {
            "KASMVNC_XVNC": str(xvnc_stub),
            "KASMVNC_PASSWD_BIN": str(passwd_stub),
            "KASMVNC_WWW_DIR": str(www_dir),
        }

    def test_single_port_dry_run_and_sync_forwarding(self) -> None:
        kasm_xvnc = _write_exec(
            self.stub_bin / "Xvnc",
            '#!/bin/sh\nif [ "$1" = "-version" ]; then\n  echo "Xvnc KasmVNC 1.5.2"\n  exit 0\nfi\nexit 0\n',
        )
        modern_selkies = _write_exec(self.stub_bin / "selkies", "#!/bin/sh\nexit 0\n")

        # KasmVNC single-port loopback with custom portal port and sync flags
        res_kasm = self._run_launcher(
            "--backend",
            "kasmvnc",
            "--single-port",
            "--localhost",
            "--portal-port",
            "6990",
            "--sync-drive-root",
            "/tmp/gdrive_sync",
            "--rclone-remote",
            "gdrive:mocap",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res_kasm.returncode, 0, res_kasm.stderr)
        self.assertFalse(self.web_dir.exists())
        out = res_kasm.stdout
        self.assertIn("Single-Port    : on (127.0.0.1:6990 -> /_portal/, https)", out)
        self.assertIn("-interface 127.0.0.1", out)
        self.assertIn("--host 127.0.0.1", out)
        self.assertIn("--base-path /_files", out)
        self.assertIn("--sync-drive-root /tmp/gdrive_sync", out)
        self.assertIn("--rclone-remote gdrive:mocap", out)
        self.assertIn("web_portal_proxy.py", out)
        self.assertIn("--listen-host 127.0.0.1", out)
        self.assertIn("--listen-port 6990", out)
        self.assertIn("--upstream-stream-url https://127.0.0.1:6901/", out)
        self.assertIn("--upstream-files-url https://127.0.0.1:6902/", out)
        self.assertIn("--ssl-cert", out)
        self.assertIn("--ssl-key", out)
        self.assertIn("https://127.0.0.1:6990/_portal/", out)
        self.assertIn("ssh -L 6990:127.0.0.1:6990", out)

        # KasmVNC single-port --listen-all + --http keeps upstreams strictly on 127.0.0.1
        res_pub = self._run_launcher(
            "--backend",
            "kasmvnc",
            "--single-port",
            "--listen-all",
            "--http",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res_pub.returncode, 0, res_pub.stderr)
        self.assertIn("Single-Port    : on (0.0.0.0:6900 -> /_portal/, http)", res_pub.stdout)
        self.assertIn("-interface 127.0.0.1", res_pub.stdout)
        self.assertIn("--host 127.0.0.1", res_pub.stdout)
        self.assertIn("--base-path /_files", res_pub.stdout)
        self.assertIn("--listen-host 0.0.0.0", res_pub.stdout)
        self.assertIn("--listen-port 6900", res_pub.stdout)
        self.assertIn("--upstream-stream-url http://127.0.0.1:6901/", res_pub.stdout)
        self.assertIn("--upstream-files-url http://127.0.0.1:6902/", res_pub.stdout)
        self.assertNotIn("--ssl-cert", res_pub.stdout)

        # Selkies single-port --listen-all binds portal to 0.0.0.0:8079 and keeps Selkies on 127.0.0.1
        res_sel = self._run_launcher(
            "--backend",
            "selkies",
            "--single-port",
            "--listen-all",
            "--dry-run",
            "--no-audio",
            env_extra={"SELKIES_BIN": str(modern_selkies)},
        )
        self.assertEqual(res_sel.returncode, 0, res_sel.stderr)
        self.assertIn("Single-Port    : on (0.0.0.0:8079 -> /_portal/, https)", res_sel.stdout)
        self.assertIn("--addr=127.0.0.1", res_sel.stdout)
        self.assertNotIn("--public", res_sel.stdout)
        self.assertIn("--host 127.0.0.1", res_sel.stdout)
        self.assertIn("--base-path /_files", res_sel.stdout)
        self.assertIn("--listen-host 0.0.0.0", res_sel.stdout)
        self.assertIn("--listen-port 8079", res_sel.stdout)
        self.assertIn("--backend selkies", res_sel.stdout)

        # Non-single-port still forwards sync flags without --base-path /_files
        res_plain = self._run_launcher(
            "--backend",
            "kasmvnc",
            "--sync-drive-root",
            "/tmp/drv",
            "--rclone-remote",
            "remote:out",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res_plain.returncode, 0, res_plain.stderr)
        self.assertIn("--sync-drive-root /tmp/drv", res_plain.stdout)
        self.assertIn("--rclone-remote remote:out", res_plain.stdout)
        self.assertNotIn("--base-path /_files", res_plain.stdout)
        self.assertNotIn("web_portal_proxy.py", res_plain.stdout)

        # Single-port --no-files omits --upstream-files-url
        res_nofiles = self._run_launcher(
            "--backend",
            "kasmvnc",
            "--single-port",
            "--no-files",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res_nofiles.returncode, 0, res_nofiles.stderr)
        self.assertNotIn("--upstream-files-url", res_nofiles.stdout)

        # Portal port collision rejected
        res_collision = self._run_launcher(
            "--backend",
            "kasmvnc",
            "--single-port",
            "--port",
            "6900",
            "--portal-port",
            "6900",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res_collision.returncode, 2)

    def test_foreground_dry_run(self) -> None:
        kasm_xvnc = _write_exec(
            self.stub_bin / "Xvnc",
            '#!/bin/sh\nif [ "$1" = "-version" ]; then\n  echo "Xvnc KasmVNC 1.5.2"\n  exit 0\nfi\nexit 0\n',
        )
        res = self._run_launcher(
            "start",
            "--backend",
            "kasmvnc",
            "--single-port",
            "--foreground",
            "--dry-run",
            "--no-audio",
            env_extra={"KASMVNC_XVNC": str(kasm_xvnc)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Foreground     : on", res.stdout)
        self.assertFalse(self.web_dir.exists())

    def test_install_deps_dry_run_backends(self) -> None:
        res_kasm = self._run_launcher("install-deps", "--backend", "kasmvnc", "--dry-run")
        self.assertEqual(res_kasm.returncode, 0, res_kasm.stderr)
        self.assertIn("Backend target   : kasmvnc", res_kasm.stdout)
        self.assertIn("DRY RUN", res_kasm.stdout)
        self.assertIn("kasmtech/KasmVNC/releases/tags/v1.5.2", res_kasm.stdout)
        self.assertNotIn("pip install selkies", res_kasm.stdout)

        res_sel = self._run_launcher("install-deps", "--backend", "selkies", "--dry-run")
        self.assertEqual(res_sel.returncode, 0, res_sel.stderr)
        self.assertIn("Backend target   : selkies", res_sel.stdout)
        self.assertIn("pip install selkies", res_sel.stdout)
        self.assertNotIn("kasmtech/KasmVNC/releases", res_sel.stdout)

        res_both = self._run_launcher(
            "install-deps",
            "--backend",
            "both",
            "--kasmvnc-version",
            "v1.6.0",
            "--dry-run",
        )
        self.assertEqual(res_both.returncode, 0, res_both.stderr)
        self.assertIn("Backend target   : both", res_both.stdout)
        self.assertIn("KasmVNC version  : 1.6.0", res_both.stdout)
        self.assertIn("kasmtech/KasmVNC/releases/tags/v1.6.0", res_both.stdout)
        self.assertIn("pip install selkies", res_both.stdout)

        res_bad = self._run_launcher("install-deps", "--backend", "invalid", "--dry-run")
        self.assertEqual(res_bad.returncode, 2)

    def test_doctor_gpu_recommendation_and_disk_headroom(self) -> None:
        doc_res = self._run_launcher("doctor")
        self.assertEqual(doc_res.returncode, 0, doc_res.stderr)
        self.assertIn("GPU Rendering Recommendation:", doc_res.stdout)
        self.assertIn("GPU Profile", doc_res.stdout)
        self.assertIn("Recommended GL Driver", doc_res.stdout)
        self.assertIn("Recommend --hw3d", doc_res.stdout)
        self.assertIn("Disk headroom:", doc_res.stdout)
        self.assertIn("Repo root:", doc_res.stdout)
        self.assertIn("Data root:", doc_res.stdout)
        self.assertIn("tools/web_portal_proxy.py", doc_res.stdout)

    def test_mock_single_port_lifecycle_and_foreground_signals(self) -> None:
        common_env = self._setup_mock_kasmvnc_stubs()
        pw = "PortalTestPass99!"

        def _cleanup_all() -> None:
            for disp in (":96", ":95", ":94"):
                try:
                    self._run_launcher("stop", "--display", disp, env_extra=common_env, timeout=10.0)
                except Exception:
                    pass
            self._kill_leftover_pids()

        self.addCleanup(_cleanup_all)

        # 1) Single-port detached start -> healthz -> status -> stop
        web_port, files_port, portal_port = _free_tcp_ports(3)
        start_res = self._run_launcher(
            "start",
            "--backend",
            "kasmvnc",
            "--single-port",
            "--localhost",
            "--http",
            "--no-audio",
            "--no-app",
            "--display",
            ":96",
            "--port",
            str(web_port),
            "--files-port",
            str(files_port),
            "--portal-port",
            str(portal_port),
            env_extra={**common_env, "WEB_PASSWORD": pw},
        )
        self.assertEqual(start_res.returncode, 0, start_res.stderr + "\n" + start_res.stdout)

        env_text = (self.web_dir / "session-96.env").read_text(encoding="utf-8")
        self.assertIn("SINGLE_PORT=1", env_text)
        self.assertIn(f"PORTAL_PORT={portal_port}", env_text)
        self.assertIn(f"PORTAL_URL=http://127.0.0.1:{portal_port}/_portal/", env_text)

        conn = http.client.HTTPConnection("127.0.0.1", portal_port, timeout=5.0)
        try:
            conn.request("GET", "/_portal/healthz")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "backend": "kasmvnc"})
        finally:
            conn.close()

        status_res = self._run_launcher("status", "--display", ":96", env_extra=common_env)
        self.assertEqual(status_res.returncode, 0, status_res.stderr + "\n" + status_res.stdout)
        self.assertIn("Portal Proxy RUNNING", status_res.stdout)
        self.assertIn(f"http://127.0.0.1:{portal_port}/_portal/", status_res.stdout)

        portal_pid = int((self.web_dir / "rgbmocap-web-portal-96.pid").read_text(encoding="utf-8").strip())
        stop_res = self._run_launcher("stop", "--display", ":96", env_extra=common_env)
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr + "\n" + stop_res.stdout)
        self.assertIn(f"portal :{portal_port}", stop_res.stdout)
        self.assertFalse(_pid_alive(portal_pid))
        self.assertFalse((self.web_dir / "session-96.env").exists())

        # 2) Foreground mode SIGTERM cleanly stops session and exits 0
        fg_web, fg_files, fg_portal = _free_tcp_ports(3)
        proc = subprocess.Popen(
            [
                str(LAUNCHER_SCRIPT),
                "start",
                "--backend",
                "kasmvnc",
                "--single-port",
                "--localhost",
                "--http",
                "--no-audio",
                "--no-app",
                "--foreground",
                "--display",
                ":95",
                "--port",
                str(fg_web),
                "--files-port",
                str(fg_files),
                "--portal-port",
                str(fg_portal),
            ],
            cwd=str(REPO_ROOT),
            env=self._base_env({**common_env, "WEB_PASSWORD": pw}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        fg_session = self.web_dir / "session-95.env"
        deadline = time.monotonic() + 10.0
        while not fg_session.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2.0)
                self.fail(f"Foreground launcher exited early ({proc.returncode}): {out}\n{err}")
            time.sleep(0.1)
        self.assertTrue(fg_session.exists(), "Foreground session did not initialize in time")
        fg_portal_pid = int((self.web_dir / "rgbmocap-web-portal-95.pid").read_text(encoding="utf-8").strip())
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)
        self.assertEqual(proc.returncode, 0, f"{out}\n{err}")
        self.assertFalse(fg_session.exists())
        self.assertFalse(_pid_alive(fg_portal_pid))

        # 3) Foreground mode detects unexpected portal crash and exits non-zero
        c_web, c_files, c_portal = _free_tcp_ports(3)
        crash_proc = subprocess.Popen(
            [
                str(LAUNCHER_SCRIPT),
                "start",
                "--backend",
                "kasmvnc",
                "--single-port",
                "--localhost",
                "--http",
                "--no-audio",
                "--no-app",
                "--foreground",
                "--display",
                ":94",
                "--port",
                str(c_web),
                "--files-port",
                str(c_files),
                "--portal-port",
                str(c_portal),
            ],
            cwd=str(REPO_ROOT),
            env=self._base_env({**common_env, "WEB_PASSWORD": pw}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        c_session = self.web_dir / "session-94.env"
        deadline = time.monotonic() + 10.0
        while not c_session.exists() and time.monotonic() < deadline:
            if crash_proc.poll() is not None:
                out, err = crash_proc.communicate(timeout=2.0)
                self.fail(f"Foreground launcher exited early ({crash_proc.returncode}): {out}\n{err}")
            time.sleep(0.1)
        self.assertTrue(c_session.exists(), "Foreground session :94 did not initialize in time")
        c_portal_pid = int((self.web_dir / "rgbmocap-web-portal-94.pid").read_text(encoding="utf-8").strip())
        os.kill(c_portal_pid, signal.SIGKILL)
        out, err = crash_proc.communicate(timeout=10.0)
        self.assertNotEqual(crash_proc.returncode, 0, f"Expected non-zero exit after portal crash: {out}\n{err}")
        self.assertFalse(c_session.exists())


if __name__ == "__main__":
    unittest.main()
