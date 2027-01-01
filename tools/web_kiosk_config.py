#!/usr/bin/env python3
"""Config and command-line builders for the RGB MoCap Linux Web Kiosk stack.

Pure Python 3.10+ standard library helper providing reusable functions and a CLI
for generating Openbox kiosk configs/menus and validated KasmVNC/Selkies argv
arrays.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Sequence
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

OPENBOX_RC_NS = "http://openbox.org/3.4/rc"
OPENBOX_MENU_NS = "http://openbox.org/"
DEFAULT_OPENBOX_RC_BASE = "/etc/xdg/openbox/rc.xml"
DEFAULT_APP_TITLE = "RGB MoCap*"

_DISPLAY_RE = re.compile(r":\d+(?:\.\d+)?")
_GEOMETRY_RE = re.compile(r"[1-9]\d*x[1-9]\d*")
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_MINIMAL_OPENBOX_RC = """<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc">
  <resistance>
    <strength>10</strength>
    <screen_edge_strength>20</screen_edge_strength>
  </resistance>
  <focus>
    <focusNew>yes</focusNew>
    <followMouse>no</followMouse>
    <focusLast>yes</focusLast>
    <underMouse>no</underMouse>
    <focusDelay>200</focusDelay>
    <raiseOnFocus>no</raiseOnFocus>
  </focus>
  <placement>
    <policy>Smart</policy>
    <center>yes</center>
    <monitor>Primary</monitor>
    <primaryMonitor>1</primaryMonitor>
  </placement>
  <theme>
    <name>Clearlooks</name>
    <titleLayout>NLIMC</titleLayout>
    <keepBorder>yes</keepBorder>
    <animateIconify>yes</animateIconify>
  </theme>
  <desktops>
    <number>1</number>
    <firstdesk>1</firstdesk>
    <popupTime>875</popupTime>
  </desktops>
  <resize>
    <drawContents>yes</drawContents>
    <popupShow>Nonpixel</popupShow>
    <popupPosition>Center</popupPosition>
  </resize>
  <keyboard>
    <keybind key="A-Tab">
      <action name="NextWindow"/>
    </keybind>
    <keybind key="A-S-Tab">
      <action name="PreviousWindow"/>
    </keybind>
    <keybind key="A-F4">
      <action name="Close"/>
    </keybind>
    <keybind key="A-F10">
      <action name="ToggleMaximize"/>
    </keybind>
    <keybind key="C-A-t">
      <action name="Execute">
        <command>xterm</command>
      </action>
    </keybind>
  </keyboard>
  <mouse>
    <dragThreshold>1</dragThreshold>
    <doubleClickTime>500</doubleClickTime>
    <context name="Frame">
      <mousebind button="A-Left" action="Drag">
        <action name="Move"/>
      </mousebind>
      <mousebind button="A-Right" action="Drag">
        <action name="Resize"/>
      </mousebind>
    </context>
    <context name="Root">
      <mousebind button="Right" action="Press">
        <action name="ShowMenu">
          <menu>root-menu</menu>
        </action>
      </mousebind>
    </context>
  </mouse>
  <menu>
    <file>menu.xml</file>
  </menu>
  <applications>
  </applications>
</openbox_config>
"""


def _local_name(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _rc_tag(name: str) -> str:
    return f"{{{OPENBOX_RC_NS}}}{name}"


def _ensure_rc_namespace(root: ET.Element) -> None:
    """Attach the Openbox 3.4 RC namespace to un-namespaced elements."""
    for elem in root.iter():
        if isinstance(elem.tag, str) and not elem.tag.startswith("{"):
            elem.tag = _rc_tag(elem.tag)


def _reject_illegal_xml_chars(value: str, field_name: str) -> str:
    if _ILLEGAL_XML_CTRL_RE.search(value):
        raise ValueError(f"{field_name} contains illegal XML control characters")
    return value


def _validate_port(port: int, field_name: str = "port") -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"{field_name} must be an integer between 1 and 65535, got {port!r}")
    return port


def _validate_fps(fps: int) -> int:
    if isinstance(fps, bool) or not isinstance(fps, int) or not (1 <= fps <= 240):
        raise ValueError(f"fps must be an integer between 1 and 240, got {fps!r}")
    return fps


def _normalize_flag(value: int | bool, field_name: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ValueError(f"{field_name} must be 0 or 1, got {value!r}")


def _atomic_write_text(out_path: str | Path, content: str) -> Path:
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    data = normalized.encode("utf-8")
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = -1
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _is_kiosk_dialog_rule(elem: ET.Element) -> bool:
    if dict(elem.attrib) != {"type": "dialog"}:
        return False
    children = list(elem)
    if [_local_name(child.tag) for child in children] != ["decor", "position", "focus"]:
        return False
    decor, position, focus = children
    if (decor.text or "").strip() != "yes" or (focus.text or "").strip() != "yes":
        return False
    if dict(position.attrib) != {"force": "no"}:
        return False
    pos_children = {_local_name(c.tag): (c.text or "").strip() for c in position}
    return len(position) == 2 and pos_children == {"x": "center", "y": "center"}


def build_openbox_rc_xml(
    menu_path: str | Path,
    base_path: str | Path | None = DEFAULT_OPENBOX_RC_BASE,
    app_title: str = DEFAULT_APP_TITLE,
) -> str:
    """Build a valid Openbox 3.6 rc.xml configured for the RGB MoCap kiosk."""
    menu_str = _reject_illegal_xml_chars(str(menu_path), "menu_path")
    title_str = _reject_illegal_xml_chars(str(app_title), "app_title")
    if not menu_str:
        raise ValueError("menu_path must be non-empty")
    if not title_str:
        raise ValueError("app_title must be non-empty")

    root: ET.Element | None = None
    if base_path:
        candidate = Path(base_path)
        if candidate.is_file():
            try:
                parsed = ET.parse(candidate).getroot()
                if _local_name(parsed.tag) == "openbox_config":
                    root = parsed
            except (OSError, ET.ParseError, UnicodeError, ValueError):
                root = None

    if root is None:
        root = ET.fromstring(_MINIMAL_OPENBOX_RC)

    _ensure_rc_namespace(root)

    menu_elems = [child for child in list(root) if _local_name(child.tag) == "menu"]
    if not menu_elems:
        menu_elem = ET.SubElement(root, _rc_tag("menu"))
        menu_elems = [menu_elem]

    for elem in menu_elems:
        for child in list(elem):
            if _local_name(child.tag) == "file":
                elem.remove(child)

    file_elem = ET.Element(_rc_tag("file"))
    file_elem.text = menu_str
    menu_elems[0].insert(0, file_elem)

    apps_elem = next(
        (child for child in list(root) if _local_name(child.tag) == "applications"),
        None,
    )
    if apps_elem is None:
        apps_elem = ET.SubElement(root, _rc_tag("applications"))

    for child in list(apps_elem):
        if _local_name(child.tag) != "application":
            continue
        c_title = child.get("title")
        c_type = child.get("type")
        if (c_title == title_str and c_type in (None, "normal")) or _is_kiosk_dialog_rule(child):
            apps_elem.remove(child)

    normal_rule = ET.SubElement(
        apps_elem,
        _rc_tag("application"),
        {"title": title_str, "type": "normal"},
    )
    ET.SubElement(normal_rule, _rc_tag("decor")).text = "no"
    ET.SubElement(normal_rule, _rc_tag("maximized")).text = "yes"
    ET.SubElement(normal_rule, _rc_tag("focus")).text = "yes"

    dialog_rule = ET.SubElement(apps_elem, _rc_tag("application"), {"type": "dialog"})
    ET.SubElement(dialog_rule, _rc_tag("decor")).text = "yes"
    position = ET.SubElement(dialog_rule, _rc_tag("position"), {"force": "no"})
    ET.SubElement(position, _rc_tag("x")).text = "center"
    ET.SubElement(position, _rc_tag("y")).text = "center"
    ET.SubElement(dialog_rule, _rc_tag("focus")).text = "yes"

    ET.register_namespace("", OPENBOX_RC_NS)
    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") + "\n"


def write_openbox_rc(
    menu_path: str | Path,
    out_path: str | Path,
    base_path: str | Path | None = DEFAULT_OPENBOX_RC_BASE,
    app_title: str = DEFAULT_APP_TITLE,
) -> Path:
    """Generate and atomically write an Openbox rc.xml file."""
    return _atomic_write_text(out_path, build_openbox_rc_xml(menu_path, base_path, app_title))


def _bash_lc(script: str) -> str:
    return f"/bin/bash -lc {shlex.quote(script)}"


def build_openbox_menu_xml(
    repo_root: str | Path,
    app_log: str | Path,
    files_url: str = "",
) -> str:
    """Build a valid, XML- and shell-safe Openbox root-menu XML document."""
    root_str = _reject_illegal_xml_chars(str(repo_root), "repo_root")
    log_str = _reject_illegal_xml_chars(str(app_log), "app_log")
    url_str = _reject_illegal_xml_chars(files_url.strip(), "files_url") if files_url else ""
    if not root_str:
        raise ValueError("repo_root must be non-empty")
    if not log_str:
        raise ValueError("app_log must be non-empty")

    q_root = shlex.quote(root_str)
    q_log = shlex.quote(log_str)

    launch_cmd = _bash_lc(f"cd {q_root} && exec ./rgbmocap.sh >>{q_log} 2>&1")
    shell_cmd = (
        'xterm -fa "Noto Sans Mono CJK SC" -fs 11 -bg "#181a1f" -fg "#e6e6e6" '
        '-title "RGBMocap4linux Shell" -e '
        + _bash_lc(f"cd {q_root} && exec /bin/bash")
    )
    doctor_cmd = (
        'xterm -fa "Noto Sans Mono CJK SC" -fs 11 -bg "#181a1f" -fg "#e6e6e6" '
        '-title "RGB MoCap Doctor" -e '
        + _bash_lc(
            f'cd {q_root} && ./rgbmocap-cli.sh doctor; echo; read -rp "Press Enter to close..."'
        )
    )

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<openbox_menu xmlns="{OPENBOX_MENU_NS}"',
        '        xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
        f'        xsi:schemaLocation="{OPENBOX_MENU_NS} file:///usr/share/openbox/menu.xsd">',
        '<menu id="root-menu" label="RGB MoCap">',
        '  <item label="Launch RGB MoCap">',
        '    <action name="Execute">',
        f"      <command>{xml_escape(launch_cmd)}</command>",
        "    </action>",
        "  </item>",
        '  <item label="Terminal (RGBMocap4linux)">',
        '    <action name="Execute">',
        f"      <command>{xml_escape(shell_cmd)}</command>",
        "    </action>",
        "  </item>",
        '  <item label="Run System Doctor">',
        '    <action name="Execute">',
        f"      <command>{xml_escape(doctor_cmd)}</command>",
        "    </action>",
        "  </item>",
    ]

    if url_str:
        notify_script = (
            'printf "%s\\n" "$1"; '
            'command -v notify-send >/dev/null 2>&1 '
            '&& notify-send "RGB MoCap File Bridge" "$1" || true'
        )
        files_cmd = f"sh -c {shlex.quote(notify_script)} _ {shlex.quote(url_str)}"
        lines.extend(
            [
                f"  <item label={xml_quoteattr(f'File Bridge: {url_str}')}>",
                '    <action name="Execute">',
                f"      <command>{xml_escape(files_cmd)}</command>",
                "    </action>",
                "  </item>",
            ]
        )

    lines.extend(
        [
            "  <separator />",
            '  <item label="Reconfigure Openbox">',
            '    <action name="Reconfigure" />',
            "  </item>",
            '  <item label="Restart Openbox">',
            '    <action name="Restart" />',
            "  </item>",
            "</menu>",
            "</openbox_menu>",
        ]
    )

    xml_text = "\n".join(lines) + "\n"
    ET.fromstring(xml_text)
    return xml_text


def write_openbox_menu(
    repo_root: str | Path,
    app_log: str | Path,
    out_path: str | Path,
    files_url: str = "",
) -> Path:
    """Generate and atomically write an Openbox menu.xml file."""
    return _atomic_write_text(out_path, build_openbox_menu_xml(repo_root, app_log, files_url))


def build_kasmvnc_cmd(
    *,
    xvnc: str,
    display: str,
    geometry: str,
    bind: str,
    port: int,
    www: str,
    passwd_file: str,
    fps: int,
    ssl: int | bool = 1,
    cert: str = "",
    key: str = "",
    hw3d: int | bool = 0,
    dri_node: str = "",
    public_ip: str = "127.0.0.1",
    desktop: str = "RGB MoCap Web",
) -> list[str]:
    """Build and validate the argv list for KasmVNC (Xvnc)."""
    if not xvnc:
        raise ValueError("xvnc must be non-empty")
    if not _DISPLAY_RE.fullmatch(display):
        raise ValueError(f"display must start with ':' followed by digits, got {display!r}")
    if not _GEOMETRY_RE.fullmatch(geometry):
        raise ValueError(f"geometry must match WxH with positive integers, got {geometry!r}")
    if not bind:
        raise ValueError("bind must be non-empty")
    if not www:
        raise ValueError("www must be non-empty")
    if not passwd_file:
        raise ValueError("passwd_file must be non-empty")

    port_num = _validate_port(port)
    fps_num = _validate_fps(fps)
    ssl_flag = _normalize_flag(ssl, "ssl")
    hw3d_flag = _normalize_flag(hw3d, "hw3d")

    if ssl_flag == 1 and (not cert or not key):
        raise ValueError("ssl=1 requires non-empty --cert and --key")
    if hw3d_flag == 1 and not dri_node:
        raise ValueError("hw3d=1 requires non-empty --dri-node")

    argv = [
        xvnc,
        display,
        "-depth",
        "24",
        "-geometry",
        geometry,
        "-AcceptSetDesktopSize=1",
        "-interface",
        bind,
        "-websocketPort",
        str(port_num),
        "-httpd",
        www,
        "-KasmPasswordFile",
        passwd_file,
        "-SecurityTypes",
        "None",
        f"-FrameRate={fps_num}",
        "-DynamicQualityMin=7",
        "-DynamicQualityMax=9",
        "-RectThreads=0",
        "-ImprovedHextile=1",
        "-BlacklistThreshold=5",
        "-AlwaysShared",
        "-DisconnectClients=0",
        "-PublicIP",
        public_ip,
        "-desktop",
        desktop,
    ]
    if ssl_flag == 1:
        argv.extend(["-sslOnly", "1", "-cert", cert, "-key", key])
    else:
        argv.extend(["-sslOnly", "0"])
    if hw3d_flag == 1:
        argv.extend(["-hw3d", "-drinode", dri_node])
    return argv


def build_selkies_cmd(
    *,
    variant: str,
    bin_path: str,
    bind: str,
    port: int,
    user: str,
    passwd_file: str,
    fps: int,
    mode: str,
    encoder: str,
    ssl: int | bool = 1,
    cert: str = "",
    key: str = "",
    audio: int | bool = 1,
    audio_device: str = "output.monitor",
    web_root: str = "",
) -> list[str]:
    """Build and validate the argv list for Selkies (modern or gstreamer)."""
    if variant not in ("modern", "gstreamer"):
        raise ValueError(f"variant must be 'modern' or 'gstreamer', got {variant!r}")
    if mode not in ("websockets", "webrtc"):
        raise ValueError(f"mode must be 'websockets' or 'webrtc', got {mode!r}")
    if not bin_path:
        raise ValueError("bin_path must be non-empty")
    if not bind:
        raise ValueError("bind must be non-empty")
    if not encoder:
        raise ValueError("encoder must be non-empty")

    port_num = _validate_port(port)
    fps_num = _validate_fps(fps)
    ssl_flag = _normalize_flag(ssl, "ssl")
    audio_flag = _normalize_flag(audio, "audio")

    if variant == "modern":
        if not user:
            raise ValueError("user must be non-empty for modern variant")
        if not passwd_file:
            raise ValueError("passwd_file must be non-empty for modern variant")
        argv = [bin_path]
        if bind in ("0.0.0.0", "::", "*"):
            argv.append("--public")
        else:
            argv.append(f"--addr={bind}")
        argv.extend(
            [
                f"--port={port_num}",
                f"--mode={mode}",
                f"--basic-auth-user={user}",
                f"--basic-auth-password-file={passwd_file}",
                f"--encoder={encoder}",
                f"--framerate={fps_num}",
                "--enable-resize=true",
                f"--audio-enabled={'true' if audio_flag else 'false'}",
            ]
        )
        if audio_flag and audio_device:
            argv.append(f"--audio-device-name={audio_device}")
        if ssl_flag == 1:
            argv.append("--enable-https=true")
            if cert:
                argv.append(f"--https-cert={cert}")
            if key:
                argv.append(f"--https-key={key}")
        else:
            argv.append("--enable-https=false")
        return argv

    # Never pass BASIC_AUTH_PASSWORD on CLI argv for gstreamer; launcher supplies it via env.
    argv = [
        bin_path,
        f"--addr={bind}",
        f"--port={port_num}",
        "--enable_basic_auth=true",
        f"--encoder={encoder}",
        f"--framerate={fps_num}",
        "--enable_resize=true",
    ]
    if audio_flag:
        argv.append("--audio_channels=2")
    else:
        argv.append("--enable_audio=false")
    if web_root:
        argv.append(f"--web_root={web_root}")
    return argv


def _emit_argv(argv: Sequence[str], use_nul: bool) -> None:
    if use_nul:
        payload = ("\0".join(argv) + "\0").encode("utf-8") if argv else b""
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(json.dumps(list(argv)) + "\n")
        sys.stdout.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="web_kiosk_config.py",
        description="Generate Openbox kiosk configs and validated KasmVNC/Selkies command arrays.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_rc = sub.add_parser("openbox-rc", help="Generate an Openbox 3.6 rc.xml for kiosk mode.")
    p_rc.add_argument("--menu", required=True, help="Path to generated menu.xml.")
    p_rc.add_argument("--out", required=True, help="Destination path for rc.xml.")
    p_rc.add_argument(
        "--base",
        default=DEFAULT_OPENBOX_RC_BASE,
        help=f"Base Openbox rc.xml path (default: {DEFAULT_OPENBOX_RC_BASE}).",
    )
    p_rc.add_argument(
        "--app-title",
        default=DEFAULT_APP_TITLE,
        help=f"Application window title pattern (default: {DEFAULT_APP_TITLE!r}).",
    )

    p_menu = sub.add_parser("openbox-menu", help="Generate an Openbox root-menu XML file.")
    p_menu.add_argument("--root", required=True, help="Path to RGBMocap4linux repository root.")
    p_menu.add_argument("--app-log", required=True, help="Path to RGB MoCap application log file.")
    p_menu.add_argument("--out", required=True, help="Destination path for menu.xml.")
    p_menu.add_argument("--files-url", default="", help="Optional File Bridge URL to show in menu.")

    p_kasm = sub.add_parser("kasmvnc-cmd", help="Emit validated KasmVNC argv.")
    p_kasm.add_argument("--xvnc", required=True)
    p_kasm.add_argument("--display", required=True)
    p_kasm.add_argument("--geometry", required=True)
    p_kasm.add_argument("--bind", required=True)
    p_kasm.add_argument("--port", required=True, type=int)
    p_kasm.add_argument("--www", required=True)
    p_kasm.add_argument("--passwd-file", required=True)
    p_kasm.add_argument("--fps", required=True, type=int)
    p_kasm.add_argument("--ssl", type=int, choices=(0, 1), default=1)
    p_kasm.add_argument("--cert", default="")
    p_kasm.add_argument("--key", default="")
    p_kasm.add_argument("--hw3d", type=int, choices=(0, 1), default=0)
    p_kasm.add_argument("--dri-node", default="")
    p_kasm.add_argument("--public-ip", default="127.0.0.1")
    p_kasm.add_argument("--desktop", default="RGB MoCap Web")
    p_kasm.add_argument("--nul", action="store_true", help="Emit NUL-delimited argv.")

    p_selkies = sub.add_parser("selkies-cmd", help="Emit validated Selkies argv.")
    p_selkies.add_argument("--variant", required=True, choices=("modern", "gstreamer"))
    p_selkies.add_argument("--bin", required=True, dest="bin_path")
    p_selkies.add_argument("--bind", required=True)
    p_selkies.add_argument("--port", required=True, type=int)
    p_selkies.add_argument("--user", required=True)
    p_selkies.add_argument("--passwd-file", required=True)
    p_selkies.add_argument("--fps", required=True, type=int)
    p_selkies.add_argument("--mode", required=True, choices=("websockets", "webrtc"))
    p_selkies.add_argument("--encoder", required=True)
    p_selkies.add_argument("--ssl", type=int, choices=(0, 1), default=1)
    p_selkies.add_argument("--cert", default="")
    p_selkies.add_argument("--key", default="")
    p_selkies.add_argument("--audio", type=int, choices=(0, 1), default=1)
    p_selkies.add_argument("--audio-device", default="output.monitor")
    p_selkies.add_argument("--web-root", default="")
    p_selkies.add_argument("--nul", action="store_true", help="Emit NUL-delimited argv.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "openbox-rc":
            write_openbox_rc(
                menu_path=args.menu,
                out_path=args.out,
                base_path=args.base,
                app_title=args.app_title,
            )
            return 0
        if args.command == "openbox-menu":
            write_openbox_menu(
                repo_root=args.root,
                app_log=args.app_log,
                out_path=args.out,
                files_url=args.files_url,
            )
            return 0
        if args.command == "kasmvnc-cmd":
            cmd = build_kasmvnc_cmd(
                xvnc=args.xvnc,
                display=args.display,
                geometry=args.geometry,
                bind=args.bind,
                port=args.port,
                www=args.www,
                passwd_file=args.passwd_file,
                fps=args.fps,
                ssl=args.ssl,
                cert=args.cert,
                key=args.key,
                hw3d=args.hw3d,
                dri_node=args.dri_node,
                public_ip=args.public_ip,
                desktop=args.desktop,
            )
            _emit_argv(cmd, args.nul)
            return 0
        if args.command == "selkies-cmd":
            cmd = build_selkies_cmd(
                variant=args.variant,
                bin_path=args.bin_path,
                bind=args.bind,
                port=args.port,
                user=args.user,
                passwd_file=args.passwd_file,
                fps=args.fps,
                mode=args.mode,
                encoder=args.encoder,
                ssl=args.ssl,
                cert=args.cert,
                key=args.key,
                audio=args.audio,
                audio_device=args.audio_device,
                web_root=args.web_root,
            )
            _emit_argv(cmd, args.nul)
            return 0
        parser.error(f"Unknown command: {args.command}")
    except ValueError as exc:
        print(f"web_kiosk_config: error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"web_kiosk_config: I/O error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
