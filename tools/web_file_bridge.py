#!/usr/bin/env python3
"""Hardened multi-threaded HTTP/HTTPS file transfer bridge for RGB MoCap.

Provides a sandboxed web UI and REST API over three directories under
``--data-root``:
  - ``uploads``  (auto-created; list, upload, download, delete)
  - ``exports``  (auto-created; list, download, delete)
  - ``projects`` (read-only; list and download only)

Uses only the Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import email.utils
import hmac
import html
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6902
DEFAULT_USER = "rgbmocap"
DEFAULT_MAX_UPLOAD_MB = 10240
UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB
ARCHIVE_MAX_FILES = 10000
ARCHIVE_SPOOL_MEMORY_BYTES = 16 * 1024 * 1024  # 16 MiB
SYNC_MAX_REQUEST_BYTES = 64 * 1024
SYNC_JOB_OUTPUT_TAIL = 4096
SYNC_MAX_JOBS = 200
QUEUE_MAX_FILE_BYTES = 4 * 1024 * 1024
AUTH_REALM = "RGB MoCap Files"
SCOPES = ("uploads", "exports", "projects")
MUTABLE_SCOPES = frozenset({"uploads", "exports"})
SYNC_SCOPES = frozenset({"exports", "projects"})
SYNC_TARGETS = ("drive", "rclone")
ARCHIVE_FORMATS = ("zip", "tar")
SAFE_BASE_PATH_RE = re.compile(r"^/[A-Za-z0-9/_-]+$")
INLINE_MEDIA_TYPES = frozenset(
    {
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "video/ogg",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
    }
)
HTML_CSP = (
    "default-src 'self'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data:; "
    "media-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

# Register common media/3D extensions missing on minimal Linux images.
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("model/gltf-binary", ".glb")
mimetypes.add_type("application/x-tar", ".tar")
mimetypes.add_type("application/zip", ".zip")


def default_data_root() -> Path:
    """Return ``$RGB_MOCAP_DATA`` if set and non-empty, else repository root."""
    env_root = os.environ.get("RGB_MOCAP_DATA", "").strip()
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parents[1]


def is_loopback_host(host: str) -> bool:
    """Return True if ``host`` refers solely to a loopback address."""
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def read_password_file(path: str | os.PathLike[str]) -> str:
    """Read the first non-empty stripped line from a UTF-8 password file."""
    pw_path = Path(path)
    if not pw_path.is_file():
        raise ValueError(f"Password file does not exist or is not a file: {pw_path}")
    try:
        content = pw_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Password file is not valid UTF-8: {pw_path}") from exc
    for line in content.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    raise ValueError(f"Password file is empty: {pw_path}")


def validate_kiosk_url(url: str | None) -> str | None:
    """Allow only ``http://`` or ``https://`` URLs with a non-empty host."""
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Invalid --kiosk-url: contains control characters.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "Invalid --kiosk-url: only http:// and https:// URLs with a host are allowed."
        )
    return cleaned


def normalize_base_path(raw: str | None) -> str:
    """Validate and normalize a URL base path prefix (e.g. ``/_files``).

    Returns ``""`` for empty/root prefixes, strips trailing slashes, and raises
    ``ValueError`` on unsafe characters, ``..``, or ``//``.
    """
    if raw is None:
        return ""
    cleaned = raw.strip()
    if not cleaned or cleaned == "/":
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Invalid base path: contains control characters.")
    if not cleaned.startswith("/"):
        raise ValueError("Invalid base path: must start with '/'.")
    if ".." in cleaned or "//" in cleaned:
        raise ValueError("Invalid base path: must not contain '..' or '//'.")
    if not SAFE_BASE_PATH_RE.fullmatch(cleaned):
        raise ValueError(
            "Invalid base path: only ASCII letters, digits, '/', '_', and '-' are allowed."
        )
    return cleaned.rstrip("/")


def resolve_forwarded_base_path(header_value: str | None, fallback: str = "") -> str:
    """Return validated ``X-Forwarded-Prefix`` or ``fallback`` when absent/invalid."""
    if not header_value:
        return fallback
    first = header_value.split(",", 1)[0].strip()
    if not first:
        return fallback
    try:
        return normalize_base_path(first)
    except ValueError:
        return fallback


def _validate_rclone_remote(remote: str | None) -> str | None:
    if remote is None:
        return None
    cleaned = remote.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Invalid --rclone-remote: contains control characters.")
    if cleaned.startswith("-"):
        raise ValueError("Invalid --rclone-remote: must not start with '-'.")
    return cleaned


def _open_regular_nofollow(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise PermissionError("Archive member is not a regular file.")
    return fd


def _collect_archive_entries(
    target_dir: Path,
    root_resolved: Path,
    scope: str,
    *,
    max_files: int = ARCHIVE_MAX_FILES,
) -> tuple[list[tuple[Path, str, os.stat_result]], list[str]]:
    """Safely walk ``target_dir`` without following symlinks.

    Returns ``(files, empty_dirs)`` where ``files`` contains
    ``(resolved_file_path, arcname, lstat_result)`` and ``empty_dirs`` lists
    archive-relative POSIX paths for empty non-symlink directories.
    Raises ``OverflowError`` if more than ``max_files`` regular files exist.
    """
    target_resolved = target_dir.resolve(strict=True)
    top_name = target_resolved.name
    files: list[tuple[Path, str, os.stat_result]] = []
    empty_dirs: list[str] = []

    for dirpath, dirnames, filenames in os.walk(target_resolved, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(target_resolved)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if scope == "uploads" and dname.lower().startswith(".partial."):
                continue
            dpath = dp / dname
            try:
                dst = os.lstat(dpath)
            except OSError:
                continue
            if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                continue
            try:
                d_resolved = dpath.resolve(strict=True)
            except OSError:
                continue
            if not d_resolved.is_relative_to(root_resolved) or not d_resolved.is_relative_to(
                target_resolved
            ):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        dir_file_count = 0
        for fname in sorted(filenames):
            if scope == "uploads" and fname.lower().startswith(".partial."):
                continue
            fpath = dp / fname
            try:
                fst = os.lstat(fpath)
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                continue
            try:
                f_resolved = fpath.resolve(strict=True)
            except OSError:
                continue
            if not f_resolved.is_relative_to(root_resolved) or not f_resolved.is_relative_to(
                target_resolved
            ):
                continue
            rel_file = fpath.relative_to(target_resolved).as_posix()
            arcname = f"{top_name}/{rel_file}"
            files.append((f_resolved, arcname, fst))
            dir_file_count += 1
            if len(files) > max_files:
                raise OverflowError(f"Directory exceeds archive file limit ({max_files} files).")

        if dir_file_count == 0 and not kept_dirs:
            arc_dir = top_name if rel_dir.parts == () else f"{top_name}/{rel_dir.as_posix()}"
            empty_dirs.append(arc_dir)

    return files, empty_dirs


def sanitize_filename(raw_name: str) -> str:
    """Sanitize a single upload filename or raise ``ValueError``.

    Strips POSIX/Windows path components, rejects control characters, NUL,
    empty names, ``.``, ``..``, reserved ``.partial.*`` names, and names over
    255 UTF-8 bytes.
    """
    if not isinstance(raw_name, str):
        raise ValueError("Filename must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ValueError("Filename contains invalid control characters.")
    name = raw_name.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", ".."):
        raise ValueError("Filename is empty or invalid.")
    if name.lower().startswith(".partial."):
        raise ValueError("Filename prefix '.partial.' is reserved.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("Filename exceeds maximum length (255 UTF-8 bytes).")
    return name


def _check_raw_rel_path(raw_rel: str, *, reject_encoded_sep: bool = False) -> None:
    if "\x00" in raw_rel or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_rel):
        raise PermissionError("Path contains forbidden control characters.")
    if "\\" in raw_rel:
        raise PermissionError("Backslashes are not allowed in paths.")
    if reject_encoded_sep:
        lowered = raw_rel.lower()
        if "%2f" in lowered or "%5c" in lowered or "%00" in lowered:
            raise PermissionError("Encoded path separators or NUL bytes are forbidden.")
    if raw_rel.startswith("/"):
        raise PermissionError("Absolute paths are not allowed.")


def resolve_scoped_path(
    scope_root: str | os.PathLike[str],
    rel_path: str,
    *,
    allow_empty: bool = False,
) -> tuple[Path, str]:
    """Resolve ``rel_path`` strictly inside ``scope_root``.

    Returns ``(resolved_path, normalized_posix_rel)``. Raises
    ``PermissionError`` on traversal, absolute paths, backslashes, NUL bytes,
    control characters, or symlinks escaping ``scope_root``.
    """
    if not isinstance(rel_path, str):
        raise ValueError("Path must be a string.")
    _check_raw_rel_path(rel_path, reject_encoded_sep=False)
    root_resolved = Path(scope_root).resolve(strict=False)

    if rel_path in ("", "."):
        if allow_empty:
            return root_resolved, ""
        raise ValueError("Path must not be empty.")

    clean_parts: list[str] = []
    for part in rel_path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PermissionError("Path traversal ('..') is forbidden.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise PermissionError("Path contains invalid control characters.")
        clean_parts.append(part)

    if not clean_parts:
        if allow_empty:
            return root_resolved, ""
        raise ValueError("Path must not be empty.")

    candidate = root_resolved.joinpath(*clean_parts)
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        raise PermissionError("Resolved path escapes the allowed scope.")
    if not allow_empty and resolved == root_resolved:
        raise PermissionError("Path must refer to an item inside the scope.")
    return resolved, "/".join(clean_parts)


def _resolve_raw_file_url_path(scope_root: Path, raw_rel: str) -> tuple[Path, str]:
    """Validate a raw URL path suffix before unquoting and resolve inside scope."""
    _check_raw_rel_path(raw_rel, reject_encoded_sep=True)
    if not raw_rel:
        raise ValueError("File path must not be empty.")
    if raw_rel.endswith("/"):
        raise PermissionError("Directories cannot be downloaded.")

    unquoted_parts: list[str] = []
    for raw_seg in raw_rel.split("/"):
        if raw_seg in ("", "."):
            continue
        if raw_seg == "..":
            raise PermissionError("Path traversal ('..') is forbidden.")
        try:
            decoded_seg = unquote(raw_seg, errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid UTF-8 percent-encoding in path.") from exc
        if (
            decoded_seg == ".."
            or "/" in decoded_seg
            or "\\" in decoded_seg
            or "\x00" in decoded_seg
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_seg)
        ):
            raise PermissionError("Decoded path segment is forbidden.")
        if decoded_seg == ".":
            continue
        unquoted_parts.append(decoded_seg)

    if not unquoted_parts:
        raise ValueError("File path must not be empty.")
    return resolve_scoped_path(scope_root, "/".join(unquoted_parts), allow_empty=False)


def _resolve_delete_target(scope_root: Path, rel_path: str) -> tuple[Path, str]:
    """Resolve a regular file target for deletion without following symlinks."""
    _check_raw_rel_path(rel_path, reject_encoded_sep=False)
    if rel_path in ("", "."):
        raise ValueError("Path must not be empty.")
    if rel_path.endswith("/"):
        raise PermissionError("Cannot delete a directory.")

    clean_parts: list[str] = []
    for part in rel_path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PermissionError("Path traversal ('..') is forbidden.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise PermissionError("Path contains invalid control characters.")
        clean_parts.append(part)

    if not clean_parts:
        raise ValueError("Path must not be empty.")

    root_resolved = scope_root.resolve(strict=False)
    current = root_resolved
    # Verify every intermediate parent stays inside scope_root before lstat.
    for part in clean_parts[:-1]:
        current = current / part
        if current.is_symlink():
            if not current.resolve(strict=False).is_relative_to(root_resolved):
                raise PermissionError("Symlink escapes the allowed scope.")
        elif not current.resolve(strict=False).is_relative_to(root_resolved):
            raise PermissionError("Path escapes the allowed scope.")

    target = current / clean_parts[-1]
    st = os.lstat(target)  # raises FileNotFoundError if missing
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError("Refusing to delete symbolic link.")
    if stat.S_ISDIR(st.st_mode):
        raise PermissionError("Cannot delete a directory.")
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError("Target is not a regular file.")
    if not target.resolve(strict=True).is_relative_to(root_resolved):
        raise PermissionError("Resolved path escapes the allowed scope.")
    return target, "/".join(clean_parts)


def _disambiguate_path(directory: Path, filename: str) -> Path:
    """Return ``filename`` or ``stem (N).ext`` so existing paths are not clobbered."""
    candidate = directory / filename
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    path_obj = Path(filename)
    stem = path_obj.stem
    suffix = path_obj.suffix
    suffix_bytes = len(suffix.encode("utf-8"))
    index = 1
    while True:
        tag = f" ({index})"
        max_stem_bytes = 255 - len(tag.encode("utf-8")) - suffix_bytes
        trimmed_stem = stem
        while len(trimmed_stem.encode("utf-8")) > max(0, max_stem_bytes):
            trimmed_stem = trimmed_stem[:-1]
        new_name = f"{trimmed_stem}{tag}{suffix}"
        candidate = directory / new_name
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        index += 1


def parse_range_header(header_value: str, total_size: int) -> tuple[int, int]:
    """Parse a single HTTP byte Range header against ``total_size``.

    Returns inclusive ``(start, end)``. Raises ``ValueError`` if malformed or
    unsatisfiable (caller should answer ``416 Range Not Satisfiable``).
    """
    raw = header_value.strip()
    if not raw.lower().startswith("bytes="):
        raise ValueError("Unsupported range unit.")
    spec = raw[6:].strip()
    if not spec or "," in spec:
        raise ValueError("Unsupported or multi-part byte range.")
    if total_size <= 0:
        raise ValueError("Empty file cannot satisfy byte range.")
    start_str, sep, end_str = spec.partition("-")
    if not sep:
        raise ValueError("Missing range separator.")
    start_str = start_str.strip()
    end_str = end_str.strip()
    if not start_str and not end_str:
        raise ValueError("Empty byte range.")

    if not start_str:
        if not (end_str.isascii() and end_str.isdigit()):
            raise ValueError("Invalid suffix length.")
        suffix = int(end_str)
        if suffix <= 0:
            raise ValueError("Suffix length must be positive.")
        start = max(total_size - suffix, 0)
        end = total_size - 1
    elif not end_str:
        if not (start_str.isascii() and start_str.isdigit()):
            raise ValueError("Invalid range start.")
        start = int(start_str)
        if start >= total_size:
            raise ValueError("Range start past end of file.")
        end = total_size - 1
    else:
        if not (start_str.isascii() and start_str.isdigit()):
            raise ValueError("Invalid range start.")
        if not (end_str.isascii() and end_str.isdigit()):
            raise ValueError("Invalid range end.")
        start = int(start_str)
        end = int(end_str)
        if start > end or start >= total_size:
            raise ValueError("Range is unsatisfiable.")
        end = min(end, total_size - 1)
    return start, end


def _build_content_disposition(filename: str, *, inline: bool) -> str:
    disposition = "inline" if inline else "attachment"
    ascii_chars: list[str] = []
    for ch in filename:
        code = ord(ch)
        if 32 <= code <= 126 and ch not in ('"', "\\", ";"):
            ascii_chars.append(ch)
        else:
            ascii_chars.append("_")
    ascii_fallback = "".join(ascii_chars) or "download"
    utf8_encoded = quote(filename, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_encoded}"


def _render_ui_html(kiosk_url: str | None, base_path: str = "") -> bytes:
    """Render the self-contained dark-mode HTML/CSS/JS File Bridge UI."""
    base_path_json = json.dumps(base_path)
    back_button = ""
    if kiosk_url:
        escaped_url = html.escape(kiosk_url, quote=True)
        back_button = (
            f'<a class="btn btn-secondary" href="{escaped_url}" rel="noopener noreferrer">'
            "&#8592; Back to RGB MoCap</a>"
        )
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RGB MoCap File Bridge</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #14171c;
    --surface: #1b1e23;
    --surface-2: #22262e;
    --surface-hover: #292f3a;
    --border: #2e3440;
    --text: #e6ebf2;
    --muted: #96a0b0;
    --accent: #4f8cff;
    --accent-hover: #669cff;
    --success: #3fb950;
    --danger: #f85149;
    --danger-bg: rgba(248, 81, 73, 0.14);
    --warn: #d29922;
    --radius: 10px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
    min-height: 100vh;
  }}
  .container {{
    max-width: 1120px;
    margin: 0 auto;
    padding: 20px 24px 48px;
  }}
  header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding-bottom: 18px;
    border-bottom: 1px solid var(--border);
    flex-wrap: wrap;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 12px;
  }}
  .brand-badge {{
    width: 34px;
    height: 34px;
    border-radius: 8px;
    background: linear-gradient(135deg, #4f8cff, #7b61ff);
    display: grid;
    place-items: center;
    font-weight: 700;
    font-size: 13px;
    color: #fff;
    letter-spacing: 0.5px;
    flex-shrink: 0;
  }}
  h1 {{
    margin: 0;
    font-size: 19px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }}
  .subtitle {{
    font-size: 12px;
    color: var(--muted);
  }}
  .tabs {{
    display: flex;
    gap: 8px;
    margin: 18px 0 14px;
    flex-wrap: wrap;
  }}
  .tab {{
    background: var(--surface);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 15px;
    cursor: pointer;
    font-size: 13px;
    font-weight: 500;
    transition: background 0.15s, color 0.15s, border-color 0.15s;
  }}
  .tab:hover {{
    color: var(--text);
    background: var(--surface-2);
  }}
  .tab.active {{
    color: #fff;
    background: rgba(79, 140, 255, 0.18);
    border-color: var(--accent);
  }}
  .toolbar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 10px 14px;
    margin-bottom: 14px;
    flex-wrap: wrap;
  }}
  .breadcrumbs {{
    display: flex;
    align-items: center;
    gap: 4px;
    flex-wrap: wrap;
    font-family: var(--mono);
    font-size: 12.5px;
  }}
  .crumb {{
    background: none;
    border: none;
    color: var(--accent);
    padding: 2px 5px;
    border-radius: 4px;
    cursor: pointer;
    font-family: inherit;
    font-size: inherit;
  }}
  .crumb:hover {{ background: var(--surface-hover); }}
  .crumb-current {{
    color: var(--text);
    padding: 2px 5px;
    font-weight: 600;
  }}
  .crumb-sep {{ color: var(--muted); }}
  .toolbar-right {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .root-pill {{
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 4px 8px;
    max-width: 360px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .readonly-badge {{
    font-size: 11px;
    font-weight: 600;
    color: var(--warn);
    background: rgba(210, 153, 34, 0.14);
    border: 1px solid rgba(210, 153, 34, 0.35);
    border-radius: 999px;
    padding: 2px 9px;
  }}
  .btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 6px 12px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    font-size: 12.5px;
    font-weight: 500;
    text-decoration: none;
    cursor: pointer;
    transition: background 0.15s, border-color 0.15s;
    white-space: nowrap;
  }}
  .btn:hover {{ background: var(--surface-hover); border-color: #3f4756; }}
  .btn-primary {{
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }}
  .btn-primary:hover {{ background: var(--accent-hover); border-color: var(--accent-hover); }}
  .btn-secondary {{
    background: var(--surface);
    color: var(--text);
  }}
  .btn-danger {{
    color: var(--danger);
    border-color: rgba(248, 81, 73, 0.35);
    background: transparent;
  }}
  .btn-danger:hover {{ background: var(--danger-bg); border-color: var(--danger); }}
  .btn-sm {{ padding: 4px 9px; font-size: 12px; }}
  .upload-card {{
    background: var(--surface);
    border: 2px dashed var(--border);
    border-radius: var(--radius);
    padding: 22px;
    text-align: center;
    margin-bottom: 16px;
    transition: border-color 0.15s, background 0.15s;
  }}
  .upload-card.dragover {{
    border-color: var(--accent);
    background: rgba(79, 140, 255, 0.08);
  }}
  .upload-title {{
    font-weight: 600;
    margin-bottom: 4px;
  }}
  .upload-hint {{
    color: var(--muted);
    font-size: 12.5px;
    margin-bottom: 12px;
  }}
  .upload-controls {{
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 14px;
    flex-wrap: wrap;
  }}
  .checkbox-label {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 12.5px;
    color: var(--muted);
    cursor: pointer;
    user-select: none;
  }}
  .progress-box {{
    margin-top: 14px;
    text-align: left;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
  }}
  .progress-header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
    font-size: 12.5px;
  }}
  .progress-name {{
    font-family: var(--mono);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .progress-track {{
    width: 100%;
    height: 8px;
    background: var(--surface-2);
    border-radius: 999px;
    overflow: hidden;
  }}
  .progress-bar {{
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, #4f8cff, #3fb950);
    transition: width 0.1s linear;
  }}
  .progress-meta {{
    display: flex;
    justify-content: space-between;
    margin-top: 6px;
    color: var(--muted);
    font-size: 12px;
    font-family: var(--mono);
  }}
  .notice {{
    display: none;
    padding: 10px 14px;
    border-radius: 8px;
    margin-bottom: 14px;
    font-size: 13px;
    border: 1px solid var(--border);
    background: var(--surface-2);
  }}
  .notice.show {{ display: block; }}
  .notice.error {{
    border-color: rgba(248, 81, 73, 0.45);
    background: var(--danger-bg);
    color: #ffb4ae;
  }}
  .notice.ok {{
    border-color: rgba(63, 185, 80, 0.4);
    background: rgba(63, 185, 80, 0.12);
    color: #9be9a8;
  }}
  .table-wrap {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow-x: auto;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    min-width: 640px;
  }}
  th, td {{
    padding: 10px 14px;
    text-align: left;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
  }}
  th {{
    font-size: 11.5px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    background: var(--surface-2);
    font-weight: 600;
  }}
  tbody tr:last-child td {{ border-bottom: none; }}
  tbody tr:hover {{ background: rgba(255, 255, 255, 0.025); }}
  .name-cell {{
    display: flex;
    align-items: center;
    gap: 8px;
    max-width: 420px;
  }}
  .name-link {{
    background: none;
    border: none;
    color: var(--text);
    padding: 0;
    cursor: pointer;
    font: inherit;
    text-align: left;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .name-link.is-dir {{ color: var(--accent); font-weight: 500; }}
  .name-link:hover {{ text-decoration: underline; }}
  .mono {{ font-family: var(--mono); font-size: 12.5px; color: var(--muted); }}
  .actions {{
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .empty {{
    text-align: center;
    color: var(--muted);
    padding: 36px 16px;
  }}
  .hidden {{ display: none !important; }}
  .modal-backdrop {{
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.78);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    z-index: 1000;
  }}
  .modal {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    max-width: 92vw;
    max-height: 90vh;
    width: 860px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }}
  .modal-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
    gap: 12px;
  }}
  .modal-title {{
    font-family: var(--mono);
    font-size: 13px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .modal-body {{
    padding: 16px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: #0d0f13;
    overflow: auto;
  }}
  .modal-body video, .modal-body img {{
    max-width: 100%;
    max-height: 74vh;
    border-radius: 6px;
  }}
  .status-panels {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    gap: 14px;
    margin-top: 16px;
  }}
  .panel {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 14px;
  }}
  .panel-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 8px;
  }}
  .panel-title {{
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    font-weight: 600;
  }}
  .panel-list {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 220px;
    overflow-y: auto;
  }}
  .panel-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 8px;
    border-radius: 6px;
    background: var(--bg);
    border: 1px solid var(--border);
    font-size: 12px;
  }}
  .panel-row-name {{
    font-family: var(--mono);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .pill {{
    font-size: 11px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    border: 1px solid var(--border);
    color: var(--muted);
    white-space: nowrap;
  }}
  .pill-ok {{
    color: #9be9a8;
    border-color: rgba(63, 185, 80, 0.4);
    background: rgba(63, 185, 80, 0.12);
  }}
  .pill-run {{
    color: #9ec5ff;
    border-color: rgba(79, 140, 255, 0.45);
    background: rgba(79, 140, 255, 0.14);
  }}
  .pill-err {{
    color: #ffb4ae;
    border-color: rgba(248, 81, 73, 0.45);
    background: var(--danger-bg);
  }}
  .target-select {{
    background: var(--surface-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="brand">
      <div class="brand-badge">RM</div>
      <div>
        <h1>RGB MoCap File Bridge</h1>
        <div class="subtitle">Transfer videos, inspect exports, and copy server paths</div>
      </div>
    </div>
    <div>{back_button}</div>
  </header>

  <nav class="tabs" role="tablist">
    <button class="tab active" data-scope="uploads" role="tab">Uploads</button>
    <button class="tab" data-scope="exports" role="tab">Exports</button>
    <button class="tab" data-scope="projects" role="tab">Projects (Read-only)</button>
  </nav>

  <div id="notice" class="notice" role="status" aria-live="polite"></div>

  <div class="toolbar">
    <div id="breadcrumbs" class="breadcrumbs"></div>
    <div class="toolbar-right">
      <span id="readonlyBadge" class="readonly-badge hidden">Read-only</span>
      <select id="syncTargetSelect" class="target-select hidden" aria-label="Cloud sync target"></select>
      <span id="rootPath" class="root-pill" title=""></span>
      <button id="refreshBtn" class="btn btn-sm" type="button">Refresh</button>
    </div>
  </div>

  <section id="uploadZone" class="upload-card">
    <div class="upload-title">Upload files to <span class="mono">uploads/</span></div>
    <div class="upload-hint">Drag and drop files here, or pick files from your computer</div>
    <div class="upload-controls">
      <input id="fileInput" type="file" multiple class="hidden">
      <button id="pickBtn" class="btn btn-primary" type="button">Choose Files</button>
      <label class="checkbox-label">
        <input id="overwriteChk" type="checkbox">
        Overwrite existing files
      </label>
    </div>
    <div id="progressBox" class="progress-box hidden">
      <div class="progress-header">
        <span id="progressName" class="progress-name"></span>
        <button id="cancelUploadBtn" class="btn btn-danger btn-sm" type="button">Cancel</button>
      </div>
      <div class="progress-track"><div id="progressBar" class="progress-bar"></div></div>
      <div class="progress-meta">
        <span id="progressBytes">0 B / 0 B</span>
        <span id="progressSpeed">0%</span>
      </div>
    </div>
  </section>

  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Name</th>
          <th>Size</th>
          <th>Modified</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody id="fileRows">
        <tr><td colspan="4" class="empty">Loading...</td></tr>
      </tbody>
    </table>
  </div>

  <div class="status-panels">
    <section id="queuePanel" class="panel">
      <div class="panel-head">
        <span class="panel-title">Watch Queue</span>
        <span id="queueSummary" class="pill">unavailable</span>
      </div>
      <div id="queueList" class="panel-list">
        <div class="subtitle">No queue state found.</div>
      </div>
    </section>

    <section id="jobsPanel" class="panel hidden">
      <div class="panel-head">
        <span class="panel-title">Cloud Sync Jobs</span>
        <span id="jobsSummary" class="pill">0 jobs</span>
      </div>
      <div id="jobsList" class="panel-list">
        <div class="subtitle">No sync jobs yet.</div>
      </div>
    </section>
  </div>
</div>

<div id="previewModal" class="modal-backdrop hidden" role="dialog" aria-modal="true">
  <div class="modal">
    <div class="modal-head">
      <div id="previewTitle" class="modal-title"></div>
      <button id="closePreviewBtn" class="btn btn-sm" type="button">Close</button>
    </div>
    <div id="previewBody" class="modal-body"></div>
  </div>
</div>

<script>
(() => {{
  "use strict";
  const BASE_PATH = {base_path_json};
  const VIDEO_EXTS = new Set([".mp4", ".webm", ".mov"]);
  const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp"]);

  const state = {{
    scope: "uploads",
    path: "",
    root: "",
    readonly: false,
    syncTargets: [],
    xhr: null,
    queue: [],
    uploading: false,
    noticeTimer: null,
    jobsTimer: null,
  }};

  const el = (id) => document.getElementById(id);
  const noticeEl = el("notice");
  const breadcrumbsEl = el("breadcrumbs");
  const rootPathEl = el("rootPath");
  const readonlyBadgeEl = el("readonlyBadge");
  const syncTargetSelectEl = el("syncTargetSelect");
  const uploadZoneEl = el("uploadZone");
  const fileInputEl = el("fileInput");
  const overwriteEl = el("overwriteChk");
  const progressBoxEl = el("progressBox");
  const progressNameEl = el("progressName");
  const progressBarEl = el("progressBar");
  const progressBytesEl = el("progressBytes");
  const progressSpeedEl = el("progressSpeed");
  const fileRowsEl = el("fileRows");
  const queueSummaryEl = el("queueSummary");
  const queueListEl = el("queueList");
  const jobsPanelEl = el("jobsPanel");
  const jobsSummaryEl = el("jobsSummary");
  const jobsListEl = el("jobsList");
  const previewModalEl = el("previewModal");
  const previewTitleEl = el("previewTitle");
  const previewBodyEl = el("previewBody");

  function showNotice(msg, kind = "ok") {{
    if (state.noticeTimer) clearTimeout(state.noticeTimer);
    noticeEl.textContent = msg;
    noticeEl.className = "notice show " + kind;
    state.noticeTimer = setTimeout(() => {{
      noticeEl.className = "notice";
    }}, kind === "error" ? 7000 : 3500);
  }}

  function formatBytes(bytes) {{
    if (!Number.isFinite(bytes) || bytes < 0) return "-";
    if (bytes < 1024) return bytes + " B";
    const units = ["KB", "MB", "GB", "TB"];
    let val = bytes / 1024;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {{
      val /= 1024;
      idx++;
    }}
    return val.toFixed(val >= 100 ? 0 : val >= 10 ? 1 : 2) + " " + units[idx];
  }}

  function formatTime(epochSec) {{
    if (!Number.isFinite(epochSec)) return "-";
    return new Date(epochSec * 1000).toLocaleString();
  }}

  function getExt(name) {{
    const idx = name.lastIndexOf(".");
    return idx >= 0 ? name.slice(idx).toLowerCase() : "";
  }}

  function buildFileUrl(scope, rel, inline) {{
    const encoded = rel.split("/").map((seg) => encodeURIComponent(seg)).join("/");
    return BASE_PATH + "/files/" + encodeURIComponent(scope) + "/" + encoded + (inline ? "?inline=1" : "");
  }}

  function buildArchiveUrl(scope, rel, fmt) {{
    const qs = new URLSearchParams({{ scope, path: rel, format: fmt }});
    return BASE_PATH + "/api/archive?" + qs.toString();
  }}

  function joinServerPath(root, rel) {{
    if (!root) return rel;
    const base = root.endsWith("/") ? root.slice(0, -1) : root;
    return rel ? base + "/" + rel : base;
  }}

  async function copyText(text) {{
    if (navigator.clipboard && window.isSecureContext) {{
      try {{
        await navigator.clipboard.writeText(text);
        showNotice("Copied path: " + text, "ok");
        return;
      }} catch (_) {{}}
    }}
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {{
      ok = document.execCommand("copy");
    }} finally {{
      document.body.removeChild(ta);
    }}
    if (ok) {{
      showNotice("Copied path: " + text, "ok");
    }} else {{
      showNotice("Copy failed. Server path: " + text, "error");
    }}
  }}

  function statusPillClass(status) {{
    if (status === "done" || status === "completed" || status === "idle") return "pill pill-ok";
    if (status === "running" || status === "queued" || status === "pending") return "pill pill-run";
    if (status === "failed") return "pill pill-err";
    return "pill";
  }}

  function renderQueue(data) {{
    queueListEl.textContent = "";
    if (!data || !data.available) {{
      queueSummaryEl.className = "pill";
      queueSummaryEl.textContent = "unavailable";
      const empty = document.createElement("div");
      empty.className = "subtitle";
      empty.textContent = "Watch queue state file not found.";
      queueListEl.appendChild(empty);
      return;
    }}
    const summary = data.summary || {{}};
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    const text = "run " + (summary.running || 0) +
      " \u00B7 pend " + (summary.pending || 0) +
      " \u00B7 done " + (summary.completed || 0) +
      " \u00B7 fail " + (summary.failed || 0);
    queueSummaryEl.className = (summary.failed || 0) > 0 ? "pill pill-err"
      : (summary.running || 0) > 0 ? "pill pill-run" : "pill pill-ok";
    queueSummaryEl.textContent = text;
    if (!jobs.length) {{
      const empty = document.createElement("div");
      empty.className = "subtitle";
      empty.textContent = "Queue is idle (" + (data.status || "empty") + ").";
      queueListEl.appendChild(empty);
      return;
    }}
    jobs.slice(-8).reverse().forEach((job) => {{
      const row = document.createElement("div");
      row.className = "panel-row";
      const name = document.createElement("span");
      name.className = "panel-row-name";
      name.textContent = job.rel_path || job.id || "?";
      name.title = job.error || job.video || "";
      const pill = document.createElement("span");
      pill.className = statusPillClass(job.status);
      pill.textContent = job.retried_low_vram ? (job.status + " (low_vram)") : (job.status || "unknown");
      row.appendChild(name);
      row.appendChild(pill);
      queueListEl.appendChild(row);
    }});
  }}

  async function loadQueue() {{
    try {{
      const resp = await fetch(BASE_PATH + "/api/queue", {{ cache: "no-store" }});
      const data = await resp.json().catch(() => ({{ available: false, jobs: [] }}));
      renderQueue(data);
    }} catch (_) {{
      renderQueue({{ available: false, jobs: [] }});
    }}
  }}

  function renderJobs(data) {{
    const targets = Array.isArray(data.targets) ? data.targets : [];
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    const prevTargets = state.syncTargets.join(",");
    state.syncTargets = targets;

    syncTargetSelectEl.textContent = "";
    targets.forEach((t) => {{
      const opt = document.createElement("option");
      opt.value = t;
      opt.textContent = "Sync: " + t;
      syncTargetSelectEl.appendChild(opt);
    }});
    syncTargetSelectEl.classList.toggle("hidden", targets.length < 2);

    const showPanel = targets.length > 0 || jobs.length > 0;
    jobsPanelEl.classList.toggle("hidden", !showPanel);
    jobsSummaryEl.textContent = jobs.length + (jobs.length === 1 ? " job" : " jobs");
    jobsListEl.textContent = "";
    if (!jobs.length) {{
      const empty = document.createElement("div");
      empty.className = "subtitle";
      empty.textContent = targets.length > 0
        ? "No sync jobs yet. Targets: " + targets.join(", ")
        : "Cloud sync not configured.";
      jobsListEl.appendChild(empty);
    }} else {{
      jobs.slice(0, 10).forEach((job) => {{
        const row = document.createElement("div");
        row.className = "panel-row";
        const name = document.createElement("span");
        name.className = "panel-row-name";
        name.textContent = "[" + (job.target || "?") + "] " + (job.scope || "") + "/" + (job.path || "");
        name.title = job.error || job.stderr_tail || job.stdout_tail || "";
        const pill = document.createElement("span");
        pill.className = statusPillClass(job.status);
        pill.textContent = job.status || "unknown";
        row.appendChild(name);
        row.appendChild(pill);
        jobsListEl.appendChild(row);
      }});
    }}

    if (prevTargets !== targets.join(",")) {{
      loadDir(state.scope, state.path, true);
    }}
    const hasActive = jobs.some((j) => j.status === "queued" || j.status === "running");
    if (state.jobsTimer) {{
      clearTimeout(state.jobsTimer);
      state.jobsTimer = null;
    }}
    if (hasActive) {{
      state.jobsTimer = setTimeout(loadJobs, 2000);
    }}
  }}

  async function loadJobs() {{
    try {{
      const resp = await fetch(BASE_PATH + "/api/jobs", {{ cache: "no-store" }});
      if (!resp.ok) return;
      const data = await resp.json().catch(() => ({{ targets: [], jobs: [] }}));
      renderJobs(data);
    }} catch (_) {{}}
  }}

  async function syncToCloud(entry) {{
    if (!state.syncTargets.length) {{
      showNotice("No cloud sync targets configured.", "error");
      return;
    }}
    const target = state.syncTargets.length > 1
      ? (syncTargetSelectEl.value || state.syncTargets[0])
      : state.syncTargets[0];
    try {{
      const resp = await fetch(BASE_PATH + "/api/archive-sync", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ scope: state.scope, path: entry.rel, target }}),
      }});
      const data = await resp.json().catch(() => ({{}}));
      if (!resp.ok) {{
        showNotice(data.error || ("Sync failed (HTTP " + resp.status + ")"), "error");
        return;
      }}
      showNotice("Queued cloud sync (" + target + ") for " + entry.name, "ok");
      loadJobs();
    }} catch (err) {{
      showNotice("Network error while starting sync: " + err.message, "error");
    }}
  }}

  function renderBreadcrumbs() {{
    breadcrumbsEl.textContent = "";
    const parts = state.path ? state.path.split("/") : [];
    const rootBtn = document.createElement("button");
    rootBtn.type = "button";
    rootBtn.className = parts.length === 0 ? "crumb-current" : "crumb";
    rootBtn.textContent = state.scope;
    rootBtn.addEventListener("click", () => loadDir(state.scope, ""));
    breadcrumbsEl.appendChild(rootBtn);

    let acc = "";
    parts.forEach((part, idx) => {{
      const sep = document.createElement("span");
      sep.className = "crumb-sep";
      sep.textContent = "/";
      breadcrumbsEl.appendChild(sep);
      acc = acc ? acc + "/" + part : part;
      const target = acc;
      if (idx === parts.length - 1) {{
        const span = document.createElement("span");
        span.className = "crumb-current";
        span.textContent = part;
        breadcrumbsEl.appendChild(span);
      }} else {{
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "crumb";
        btn.textContent = part;
        btn.addEventListener("click", () => loadDir(state.scope, target));
        breadcrumbsEl.appendChild(btn);
      }}
    }});
  }}

  function closePreview() {{
    previewModalEl.classList.add("hidden");
    const media = previewBodyEl.querySelector("video");
    if (media) {{
      media.pause();
      media.removeAttribute("src");
      media.load();
    }}
    previewBodyEl.textContent = "";
  }}

  function openPreview(entry) {{
    const ext = getExt(entry.name);
    const url = buildFileUrl(state.scope, entry.rel, true);
    previewTitleEl.textContent = entry.name;
    previewBodyEl.textContent = "";
    if (VIDEO_EXTS.has(ext)) {{
      const video = document.createElement("video");
      video.controls = true;
      video.autoplay = false;
      video.preload = "metadata";
      video.src = url;
      previewBodyEl.appendChild(video);
    }} else if (IMAGE_EXTS.has(ext)) {{
      const img = document.createElement("img");
      img.alt = entry.name;
      img.src = url;
      previewBodyEl.appendChild(img);
    }} else {{
      return;
    }}
    previewModalEl.classList.remove("hidden");
  }}

  function renderEntries(entries) {{
    fileRowsEl.textContent = "";
    if (!entries.length) {{
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "empty";
      td.textContent = state.scope === "uploads"
        ? "No files yet. Drop a video above to upload."
        : "This folder is empty.";
      tr.appendChild(td);
      fileRowsEl.appendChild(tr);
      return;
    }}

    for (const entry of entries) {{
      const tr = document.createElement("tr");
      const nameTd = document.createElement("td");
      const nameWrap = document.createElement("div");
      nameWrap.className = "name-cell";

      const icon = document.createElement("span");
      icon.textContent = entry.is_dir ? "\\uD83D\\uDCC1" : "\\uD83D\\uDCC4";
      icon.setAttribute("aria-hidden", "true");
      nameWrap.appendChild(icon);

      const fullPath = entry.abs_path || joinServerPath(state.root, entry.rel);

      if (entry.is_dir) {{
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "name-link is-dir";
        btn.textContent = entry.name;
        btn.title = entry.name;
        btn.addEventListener("click", () => loadDir(state.scope, entry.rel));
        nameWrap.appendChild(btn);
      }} else {{
        const ext = getExt(entry.name);
        const link = document.createElement("a");
        link.className = "name-link";
        link.textContent = entry.name;
        link.title = entry.name;
        link.href = buildFileUrl(state.scope, entry.rel, false);
        if (VIDEO_EXTS.has(ext) || IMAGE_EXTS.has(ext)) {{
          link.addEventListener("click", (ev) => {{
            ev.preventDefault();
            openPreview(entry);
          }});
        }}
        nameWrap.appendChild(link);
      }}
      nameTd.appendChild(nameWrap);
      tr.appendChild(nameTd);

      const sizeTd = document.createElement("td");
      sizeTd.className = "mono";
      sizeTd.textContent = entry.is_dir ? "-" : formatBytes(entry.size);
      tr.appendChild(sizeTd);

      const modTd = document.createElement("td");
      modTd.className = "mono";
      modTd.textContent = formatTime(entry.mtime);
      tr.appendChild(modTd);

      const actTd = document.createElement("td");
      const actions = document.createElement("div");
      actions.className = "actions";

      if (entry.is_dir) {{
        const zipDl = document.createElement("a");
        zipDl.className = "btn btn-sm";
        zipDl.textContent = ".zip";
        zipDl.href = buildArchiveUrl(state.scope, entry.rel, "zip");
        zipDl.setAttribute("download", entry.name + ".zip");
        actions.appendChild(zipDl);

        const tarDl = document.createElement("a");
        tarDl.className = "btn btn-sm";
        tarDl.textContent = ".tar";
        tarDl.href = buildArchiveUrl(state.scope, entry.rel, "tar");
        tarDl.setAttribute("download", entry.name + ".tar");
        actions.appendChild(tarDl);
      }} else {{
        const ext = getExt(entry.name);
        if (VIDEO_EXTS.has(ext) || IMAGE_EXTS.has(ext)) {{
          const prevBtn = document.createElement("button");
          prevBtn.type = "button";
          prevBtn.className = "btn btn-sm";
          prevBtn.textContent = "Preview";
          prevBtn.addEventListener("click", () => openPreview(entry));
          actions.appendChild(prevBtn);
        }}
        const dl = document.createElement("a");
        dl.className = "btn btn-sm";
        dl.textContent = "Download";
        dl.href = buildFileUrl(state.scope, entry.rel, false);
        dl.setAttribute("download", entry.name);
        actions.appendChild(dl);
      }}

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-sm";
      copyBtn.textContent = "Copy Path";
      copyBtn.addEventListener("click", () => copyText(fullPath));
      actions.appendChild(copyBtn);

      if ((state.scope === "exports" || state.scope === "projects") && state.syncTargets.length > 0) {{
        const syncBtn = document.createElement("button");
        syncBtn.type = "button";
        syncBtn.className = "btn btn-sm";
        syncBtn.textContent = "Sync to Cloud";
        syncBtn.addEventListener("click", () => syncToCloud(entry));
        actions.appendChild(syncBtn);
      }}

      if (!entry.is_dir && !state.readonly) {{
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger btn-sm";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", () => deleteFile(entry));
        actions.appendChild(delBtn);
      }}

      actTd.appendChild(actions);
      tr.appendChild(actTd);
      fileRowsEl.appendChild(tr);
    }}
  }}

  async function loadDir(scope, relPath, skipExtras = false) {{
    state.scope = scope;
    state.path = relPath || "";
    document.querySelectorAll(".tab").forEach((btn) => {{
      btn.classList.toggle("active", btn.dataset.scope === scope);
    }});
    uploadZoneEl.classList.toggle("hidden", scope !== "uploads");
    renderBreadcrumbs();
    const qs = new URLSearchParams({{ scope, path: state.path }});
    try {{
      const resp = await fetch(BASE_PATH + "/api/list?" + qs.toString(), {{ cache: "no-store" }});
      const data = await resp.json().catch(() => ({{}}));
      if (!resp.ok) {{
        showNotice(data.error || ("Failed to list files (HTTP " + resp.status + ")"), "error");
        renderEntries([]);
        return;
      }}
      state.root = data.root || "";
      state.readonly = Boolean(data.readonly);
      rootPathEl.textContent = state.root;
      rootPathEl.title = state.root;
      readonlyBadgeEl.classList.toggle("hidden", !state.readonly);
      renderEntries(Array.isArray(data.entries) ? data.entries : []);
    }} catch (err) {{
      showNotice("Network error while listing files: " + err.message, "error");
    }}
    if (!skipExtras) {{
      loadQueue();
      loadJobs();
    }}
  }}

  async function deleteFile(entry) {{
    if (!window.confirm("Delete \\"" + entry.name + "\\" from " + state.scope + "?")) {{
      return;
    }}
    const qs = new URLSearchParams({{ scope: state.scope, path: entry.rel }});
    try {{
      const resp = await fetch(BASE_PATH + "/api/file?" + qs.toString(), {{ method: "DELETE" }});
      const data = await resp.json().catch(() => ({{}}));
      if (!resp.ok) {{
        showNotice(data.error || ("Delete failed (HTTP " + resp.status + ")"), "error");
        return;
      }}
      showNotice("Deleted " + (data.deleted || entry.rel), "ok");
      loadDir(state.scope, state.path);
    }} catch (err) {{
      showNotice("Network error while deleting: " + err.message, "error");
    }}
  }}

  function enqueueUploads(fileList) {{
    for (const file of fileList) {{
      state.queue.push(file);
    }}
    if (!state.uploading) {{
      processQueue();
    }}
  }}

  function processQueue() {{
    if (!state.queue.length) {{
      state.uploading = false;
      state.xhr = null;
      progressBoxEl.classList.add("hidden");
      return;
    }}
    state.uploading = true;
    const file = state.queue.shift();
    const qs = new URLSearchParams({{
      name: file.name,
      overwrite: overwriteEl.checked ? "1" : "0",
    }});
    const started = performance.now();
    progressBoxEl.classList.remove("hidden");
    progressNameEl.textContent = "Uploading: " + file.name +
      (state.queue.length ? " (+" + state.queue.length + " queued)" : "");
    progressBarEl.style.width = "0%";
    progressBytesEl.textContent = "0 B / " + formatBytes(file.size);
    progressSpeedEl.textContent = "0%";

    const xhr = new XMLHttpRequest();
    state.xhr = xhr;
    xhr.open("POST", BASE_PATH + "/api/upload?" + qs.toString(), true);
    xhr.upload.addEventListener("progress", (ev) => {{
      const total = ev.lengthComputable ? ev.total : file.size;
      const pct = total > 0 ? Math.min(100, (ev.loaded / total) * 100) : 0;
      const elapsedSec = Math.max(0.05, (performance.now() - started) / 1000);
      const speed = ev.loaded / elapsedSec;
      progressBarEl.style.width = pct.toFixed(1) + "%";
      progressBytesEl.textContent = formatBytes(ev.loaded) + " / " + formatBytes(total);
      progressSpeedEl.textContent = pct.toFixed(0) + "% \\u00B7 " + formatBytes(speed) + "/s";
    }});
    xhr.addEventListener("load", () => {{
      let data = {{}};
      try {{ data = JSON.parse(xhr.responseText || "{{}}"); }} catch (_) {{}}
      if (xhr.status >= 200 && xhr.status < 300) {{
        showNotice("Uploaded " + (data.name || file.name), "ok");
        if (state.scope === "uploads" && state.path === "") {{
          loadDir("uploads", "");
        }}
      }} else {{
        showNotice(data.error || ("Upload failed (HTTP " + xhr.status + ")"), "error");
      }}
      processQueue();
    }});
    xhr.addEventListener("error", () => {{
      showNotice("Upload failed due to a network error: " + file.name, "error");
      processQueue();
    }});
    xhr.addEventListener("abort", () => {{
      showNotice("Upload canceled: " + file.name, "error");
      processQueue();
    }});
    xhr.send(file);
  }}

  document.querySelectorAll(".tab").forEach((btn) => {{
    btn.addEventListener("click", () => loadDir(btn.dataset.scope, ""));
  }});
  el("refreshBtn").addEventListener("click", () => loadDir(state.scope, state.path));
  el("pickBtn").addEventListener("click", () => fileInputEl.click());
  fileInputEl.addEventListener("change", () => {{
    if (fileInputEl.files && fileInputEl.files.length) {{
      enqueueUploads(Array.from(fileInputEl.files));
      fileInputEl.value = "";
    }}
  }});
  el("cancelUploadBtn").addEventListener("click", () => {{
    if (state.xhr) state.xhr.abort();
  }});

  ["dragenter", "dragover"].forEach((evt) => {{
    uploadZoneEl.addEventListener(evt, (ev) => {{
      ev.preventDefault();
      ev.stopPropagation();
      uploadZoneEl.classList.add("dragover");
    }});
  }});
  ["dragleave", "drop"].forEach((evt) => {{
    uploadZoneEl.addEventListener(evt, (ev) => {{
      ev.preventDefault();
      ev.stopPropagation();
      uploadZoneEl.classList.remove("dragover");
    }});
  }});
  uploadZoneEl.addEventListener("drop", (ev) => {{
    if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length) {{
      enqueueUploads(Array.from(ev.dataTransfer.files));
    }}
  }});

  el("closePreviewBtn").addEventListener("click", closePreview);
  previewModalEl.addEventListener("click", (ev) => {{
    if (ev.target === previewModalEl) closePreview();
  }});
  document.addEventListener("keydown", (ev) => {{
    if (ev.key === "Escape" && !previewModalEl.classList.contains("hidden")) {{
      closePreview();
    }}
  }});

  loadDir("uploads", "");
}})();
</script>
</body>
</html>
"""
    return page.encode("utf-8")


class FileBridgeServer(ThreadingHTTPServer):
    """Multi-threaded HTTP/HTTPS server storing file bridge configuration."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(
        self,
        bind_host: str,
        port: int,
        data_root: Path,
        *,
        auth_enabled: bool,
        auth_user: str,
        auth_password: str,
        max_upload_bytes: int,
        kiosk_url: str | None,
        ssl_context: ssl.SSLContext | None = None,
        base_path: str = "",
        sync_drive_root: str | None = None,
        rclone_remote: str | None = None,
        queue_state_file: Path | None = None,
    ) -> None:
        self.address_family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
        self.bind_host = bind_host
        self.data_root = data_root.resolve(strict=False)
        self.scopes: dict[str, Path] = {
            "uploads": self.data_root / "uploads",
            "exports": self.data_root / "exports",
            "projects": self.data_root / "projects",
        }
        # Auto-create mutable scopes; leave projects untouched if absent.
        self.scopes["uploads"].mkdir(parents=True, exist_ok=True)
        self.scopes["exports"].mkdir(parents=True, exist_ok=True)

        self.auth_enabled = auth_enabled
        self.auth_user_bytes = auth_user.encode("utf-8")
        self.auth_pass_bytes = auth_password.encode("utf-8")
        self.max_upload_bytes = max_upload_bytes
        self.kiosk_url = kiosk_url
        self.base_path = base_path
        self.sync_drive_root = sync_drive_root
        self.rclone_remote = rclone_remote
        self.queue_state_file = (
            queue_state_file.resolve(strict=False)
            if queue_state_file is not None
            else self.data_root / "cache" / "watch_queue_state.json"
        )
        self.ui_html_bytes = _render_ui_html(kiosk_url, base_path=base_path)
        self.upload_lock = threading.Lock()
        self.jobs_lock = threading.Lock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.jobs_seq = 0
        self.tls_enabled = ssl_context is not None

        super().__init__((bind_host, port), FileBridgeHandler)
        if ssl_context is not None:
            try:
                self.socket = ssl_context.wrap_socket(self.socket, server_side=True)
            except Exception:
                self.server_close()
                raise

    def configured_targets(self) -> list[str]:
        targets: list[str] = []
        if self.sync_drive_root:
            targets.append("drive")
        if self.rclone_remote:
            targets.append("rclone")
        return targets

    def start_sync_job(
        self,
        *,
        scope: str,
        rel_path: str,
        abs_path: Path,
        target: str,
    ) -> dict[str, Any]:
        if target == "drive":
            assert self.sync_drive_root is not None
            cmd = [
                sys.executable,
                str(ROOT / "tools" / "colab_sync.py"),
                "sync-output",
                str(abs_path),
                "--drive-root",
                self.sync_drive_root,
            ]
        elif target == "rclone":
            assert self.rclone_remote is not None
            cmd = ["rclone", "copy", str(abs_path), self.rclone_remote]
        else:
            raise ValueError(f"Unsupported sync target: {target!r}")

        job_id = secrets.token_hex(8)
        now = time.time()
        with self.jobs_lock:
            self.jobs_seq += 1
            job = {
                "job_id": job_id,
                "seq": self.jobs_seq,
                "status": "queued",
                "target": target,
                "scope": scope,
                "path": rel_path,
                "abs_path": str(abs_path),
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "returncode": None,
                "stdout_tail": "",
                "stderr_tail": "",
                "error": None,
            }
            self.jobs[job_id] = job
            self._prune_jobs_locked()
            snapshot = {
                "job_id": job["job_id"],
                "status": job["status"],
                "target": job["target"],
                "scope": job["scope"],
                "path": job["path"],
            }

        thread = threading.Thread(
            target=self._run_sync_job,
            args=(job_id, cmd),
            daemon=True,
        )
        thread.start()
        return snapshot

    def _prune_jobs_locked(self) -> None:
        if len(self.jobs) <= SYNC_MAX_JOBS:
            return
        finished = sorted(
            (
                j
                for j in self.jobs.values()
                if j["status"] not in ("queued", "running")
            ),
            key=lambda j: (j["created_at"], j["seq"]),
        )
        excess = len(self.jobs) - SYNC_MAX_JOBS
        for job in finished[:excess]:
            self.jobs.pop(job["job_id"], None)

    def _run_sync_job(self, job_id: str, cmd: list[str]) -> None:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job["status"] = "running"
            job["started_at"] = time.time()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
                errors="replace",
            )
            stdout_tail = (proc.stdout or "")[-SYNC_JOB_OUTPUT_TAIL:]
            stderr_tail = (proc.stderr or "")[-SYNC_JOB_OUTPUT_TAIL:]
            rc = int(proc.returncode)
            status = "done" if rc == 0 else "failed"
            err = None if rc == 0 else f"Command exited with status {rc}"
        except OSError as exc:
            stdout_tail = ""
            stderr_tail = str(exc)[-SYNC_JOB_OUTPUT_TAIL:]
            rc = None
            status = "failed"
            err = f"Failed to run sync command: {exc}"
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is not None:
                job["status"] = status
                job["returncode"] = rc
                job["stdout_tail"] = stdout_tail
                job["stderr_tail"] = stderr_tail
                job["error"] = err
                job["finished_at"] = time.time()

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.jobs_lock:
            ordered = sorted(
                self.jobs.values(),
                key=lambda j: (j["created_at"], j["seq"]),
                reverse=True,
            )
            return [
                {k: v for k, v in job.items() if k != "seq"}
                for job in ordered
            ]

    def server_bind(self) -> None:
        # Skip reverse DNS lookup (socket.getfqdn) that HTTPServer normally runs.
        socketserver.TCPServer.server_bind(self)
        self.server_name = self.bind_host
        self.server_port = self.socket.getsockname()[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(
            exc,
            (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                ssl.SSLError,
            ),
        ):
            return
        super().handle_error(request, client_address)


class FileBridgeHandler(BaseHTTPRequestHandler):
    """HTTP request handler implementing Contract B endpoints."""

    server: FileBridgeServer
    timeout = 120
    sys_version = ""
    server_version = "RGBMoCapFileBridge/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Emit concise method/path/status only; avoid leaking headers or secrets.
        return

    def _log_request(self, status: int, path: str) -> None:
        client = self.client_address[0] if self.client_address else "-"
        sys.stderr.write(f"[file-bridge] {client} {self.command} {path} -> {status}\n")
        sys.stderr.flush()

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if is_html:
            self.send_header("Content-Security-Policy", HTML_CSP)

    def _send_json(
        self,
        status: int | HTTPStatus,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
        log_path: str | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status_code = int(status)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        if log_path is not None:
            self._log_request(status_code, log_path)

    def _send_error_json(
        self,
        status: int | HTTPStatus,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
        log_path: str | None = None,
    ) -> None:
        self._send_json(
            status,
            {"error": message},
            extra_headers=extra_headers,
            head_only=head_only,
            log_path=log_path,
        )

    def _check_auth(self, log_path: str, *, head_only: bool = False) -> bool:
        if not self.server.auth_enabled:
            return True
        header = self.headers.get("Authorization", "")
        if not header:
            self._send_unauthorized(log_path, head_only=head_only)
            return False
        parts = header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            self._send_unauthorized(log_path, head_only=head_only)
            return False
        try:
            decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            self._send_unauthorized(log_path, head_only=head_only)
            return False
        username, sep, password = decoded.partition(":")
        if not sep:
            self._send_unauthorized(log_path, head_only=head_only)
            return False
        user_ok = hmac.compare_digest(username.encode("utf-8"), self.server.auth_user_bytes)
        pass_ok = hmac.compare_digest(password.encode("utf-8"), self.server.auth_pass_bytes)
        if not (user_ok and pass_ok):
            self._send_unauthorized(log_path, head_only=head_only)
            return False
        return True

    def _send_unauthorized(self, log_path: str, *, head_only: bool = False) -> None:
        self._send_error_json(
            HTTPStatus.UNAUTHORIZED,
            "Unauthorized",
            extra_headers={"WWW-Authenticate": f'Basic realm="{AUTH_REALM}"'},
            head_only=head_only,
            log_path=log_path,
        )

    def _dispatch(self, fn: Any) -> None:
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except ssl.SSLError:
            return

    def do_GET(self) -> None:
        self._dispatch(lambda: self._handle_get_or_head(head_only=False))

    def do_HEAD(self) -> None:
        self._dispatch(lambda: self._handle_get_or_head(head_only=True))

    def do_POST(self) -> None:
        self._dispatch(self._handle_post)

    def do_PUT(self) -> None:
        self._dispatch(self._handle_put)

    def do_DELETE(self) -> None:
        self._dispatch(self._handle_delete)

    def _handle_get_or_head(self, *, head_only: bool) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path

        # Health endpoint never requires authentication or leaks paths/secrets.
        if raw_path == "/healthz":
            self._send_json(HTTPStatus.OK, {"status": "ok"}, head_only=head_only)
            return

        if not self._check_auth(raw_path, head_only=head_only):
            return

        if raw_path == "/":
            effective_base = resolve_forwarded_base_path(
                self.headers.get("X-Forwarded-Prefix"),
                fallback=self.server.base_path,
            )
            body = (
                self.server.ui_html_bytes
                if effective_base == self.server.base_path
                else _render_ui_html(self.server.kiosk_url, base_path=effective_base)
            )
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers(is_html=True)
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return

        if raw_path == "/api/list":
            self._handle_list(parsed.query, head_only=head_only)
            return

        if raw_path == "/api/archive":
            self._handle_archive(parsed.query, head_only=head_only)
            return

        if raw_path == "/api/jobs":
            self._handle_jobs(head_only=head_only)
            return

        if raw_path == "/api/queue":
            self._handle_queue(head_only=head_only)
            return

        if raw_path.startswith("/files/"):
            self._handle_download(raw_path, parsed.query, head_only=head_only)
            return

        self._send_error_json(
            HTTPStatus.NOT_FOUND,
            "Not found.",
            head_only=head_only,
            log_path=raw_path,
        )

    def _handle_list(self, query: str, *, head_only: bool) -> None:
        qs = parse_qs(query, keep_blank_values=True)
        scopes = qs.get("scope", [])
        if len(scopes) != 1 or scopes[0] not in SCOPES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid or missing scope; expected uploads, exports, or projects.",
                head_only=head_only,
                log_path="/api/list",
            )
            return
        scope = scopes[0]
        rel = qs.get("path", [""])[0]
        scope_root = self.server.scopes[scope]
        root_resolved = scope_root.resolve(strict=False)

        try:
            target, norm_rel = resolve_scoped_path(root_resolved, rel, allow_empty=True)
        except PermissionError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                str(exc),
                head_only=head_only,
                log_path="/api/list",
            )
            return
        except ValueError as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                head_only=head_only,
                log_path="/api/list",
            )
            return

        # Missing projects/ directory yields an empty read-only listing cleanly.
        if scope == "projects" and not root_resolved.exists() and norm_rel == "":
            self._send_json(
                HTTPStatus.OK,
                {
                    "scope": scope,
                    "path": "",
                    "root": str(root_resolved),
                    "readonly": True,
                    "entries": [],
                },
                head_only=head_only,
            )
            return

        if not target.exists():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "Directory not found.",
                head_only=head_only,
                log_path="/api/list",
            )
            return
        if not target.is_dir():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Requested path is not a directory.",
                head_only=head_only,
                log_path="/api/list",
            )
            return

        entries: list[dict[str, Any]] = []
        try:
            with os.scandir(target) as it:
                for dir_entry in it:
                    name = dir_entry.name
                    if scope == "uploads" and name.lower().startswith(".partial."):
                        continue
                    entry_path = Path(dir_entry.path)
                    try:
                        resolved_entry = entry_path.resolve(strict=True)
                        if not resolved_entry.is_relative_to(root_resolved):
                            continue
                        st = resolved_entry.stat()
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(st.st_mode)
                    if not is_dir and not stat.S_ISREG(st.st_mode):
                        continue
                    entry_rel = f"{norm_rel}/{name}" if norm_rel else name
                    entries.append(
                        {
                            "name": name,
                            "rel": entry_rel,
                            "abs_path": str(resolved_entry),
                            "is_dir": is_dir,
                            "size": 0 if is_dir else int(st.st_size),
                            "mtime": float(st.st_mtime),
                        }
                    )
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Failed to read directory: {exc.strerror or exc}",
                head_only=head_only,
                log_path="/api/list",
            )
            return

        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower(), e["name"]))
        self._send_json(
            HTTPStatus.OK,
            {
                "scope": scope,
                "path": norm_rel,
                "root": str(root_resolved),
                "readonly": scope == "projects",
                "entries": entries,
            },
            head_only=head_only,
        )

    def _handle_archive(self, query: str, *, head_only: bool) -> None:
        qs = parse_qs(query, keep_blank_values=True)
        scopes = qs.get("scope", [])
        if len(scopes) != 1 or scopes[0] not in SCOPES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid or missing scope; expected uploads, exports, or projects.",
                head_only=head_only,
                log_path="/api/archive",
            )
            return
        scope = scopes[0]

        paths = qs.get("path", [])
        if len(paths) != 1:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing or ambiguous 'path' query parameter.",
                head_only=head_only,
                log_path="/api/archive",
            )
            return

        fmt = qs.get("format", ["zip"])[0].strip().lower()
        if fmt not in ARCHIVE_FORMATS:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid archive format; expected 'zip' or 'tar'.",
                head_only=head_only,
                log_path="/api/archive",
            )
            return

        scope_root = self.server.scopes[scope]
        root_resolved = scope_root.resolve(strict=False)
        try:
            target, norm_rel = resolve_scoped_path(root_resolved, paths[0], allow_empty=False)
        except PermissionError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                str(exc),
                head_only=head_only,
                log_path="/api/archive",
            )
            return
        except ValueError as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                head_only=head_only,
                log_path="/api/archive",
            )
            return

        if not target.exists():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "Directory not found.",
                head_only=head_only,
                log_path="/api/archive",
            )
            return
        if not target.is_dir():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Requested path is not a directory.",
                head_only=head_only,
                log_path="/api/archive",
            )
            return

        try:
            files, empty_dirs = _collect_archive_entries(target, root_resolved, scope)
        except OverflowError as exc:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                str(exc),
                head_only=head_only,
                log_path="/api/archive",
            )
            return
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Failed to scan directory: {exc.strerror or exc}",
                head_only=head_only,
                log_path="/api/archive",
            )
            return

        archive_name = f"{Path(norm_rel).name}.{fmt}"
        content_type = "application/zip" if fmt == "zip" else "application/x-tar"
        disposition = _build_content_disposition(archive_name, inline=False)

        if fmt == "tar":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.close_connection = True
            if head_only:
                return
            with tarfile.open(fileobj=self.wfile, mode="w|", format=tarfile.PAX_FORMAT) as tf:
                for arc_dir in empty_dirs:
                    tinfo = tarfile.TarInfo(name=arc_dir)
                    tinfo.type = tarfile.DIRTYPE
                    tinfo.mode = 0o755
                    tf.addfile(tinfo)
                for file_path, arcname, st in files:
                    try:
                        fd = _open_regular_nofollow(file_path)
                    except (OSError, PermissionError):
                        continue
                    with os.fdopen(fd, "rb") as fh:
                        fst = os.fstat(fh.fileno())
                        tinfo = tarfile.TarInfo(name=arcname)
                        tinfo.size = int(fst.st_size)
                        tinfo.mtime = int(fst.st_mtime)
                        tinfo.mode = stat.S_IMODE(fst.st_mode) or 0o644
                        tf.addfile(tinfo, fileobj=fh)
            return

        if head_only:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.close_connection = True
            return

        with tempfile.SpooledTemporaryFile(max_size=ARCHIVE_SPOOL_MEMORY_BYTES) as spool:
            with zipfile.ZipFile(
                spool,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                allowZip64=True,
            ) as zf:
                for arc_dir in empty_dirs:
                    zinfo = zipfile.ZipInfo(arc_dir.rstrip("/") + "/")
                    zf.writestr(zinfo, b"")
                for file_path, arcname, _st in files:
                    try:
                        fd = _open_regular_nofollow(file_path)
                    except (OSError, PermissionError):
                        continue
                    with os.fdopen(fd, "rb") as fh:
                        fst = os.fstat(fh.fileno())
                        dt = time.localtime(fst.st_mtime)
                        date_time = (
                            max(1980, dt.tm_year),
                            dt.tm_mon,
                            dt.tm_mday,
                            dt.tm_hour,
                            dt.tm_min,
                            dt.tm_sec,
                        )
                        zinfo = zipfile.ZipInfo(filename=arcname, date_time=date_time)
                        zinfo.compress_type = zipfile.ZIP_DEFLATED
                        with zf.open(zinfo, "w") as dest:
                            while True:
                                chunk = fh.read(DOWNLOAD_CHUNK_SIZE)
                                if not chunk:
                                    break
                                dest.write(chunk)
            spool.seek(0, os.SEEK_END)
            total_size = spool.tell()
            spool.seek(0)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(total_size))
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            while True:
                chunk = spool.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _handle_jobs(self, *, head_only: bool) -> None:
        self._send_json(
            HTTPStatus.OK,
            {
                "targets": self.server.configured_targets(),
                "jobs": self.server.list_jobs(),
            },
            head_only=head_only,
        )

    def _handle_queue(self, *, head_only: bool) -> None:
        qpath = self.server.queue_state_file
        try:
            st = qpath.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > QUEUE_MAX_FILE_BYTES:
                self._send_json(
                    HTTPStatus.OK,
                    {"available": False, "jobs": []},
                    head_only=head_only,
                )
                return
            data = json.loads(qpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(
                HTTPStatus.OK,
                {"available": False, "jobs": []},
                head_only=head_only,
            )
            return

        if not isinstance(data, dict):
            self._send_json(
                HTTPStatus.OK,
                {"available": False, "jobs": []},
                head_only=head_only,
            )
            return

        raw_jobs = data.get("jobs", [])
        if isinstance(raw_jobs, list):
            jobs = [j for j in raw_jobs if isinstance(j, dict)]
        elif isinstance(raw_jobs, dict):
            jobs = [v for v in raw_jobs.values() if isinstance(v, dict)]
        else:
            jobs = []

        summary = data.get("summary")
        if not isinstance(summary, dict):
            counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
            for job in jobs:
                status = str(job.get("status", ""))
                if status in counts:
                    counts[status] += 1
            summary = counts

        payload: dict[str, Any] = {
            "available": True,
            "status": data.get("status", "unknown"),
            "updated_at": data.get("updated_at"),
            "model": data.get("model"),
            "resource_mode": data.get("resource_mode"),
            "summary": summary,
            "jobs": jobs,
        }
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _handle_post(self) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        if not self._check_auth(raw_path):
            return
        if raw_path == "/api/archive-sync":
            self._handle_archive_sync()
            return
        if raw_path != "/api/upload":
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found.", log_path=raw_path)
            return
        qs = parse_qs(parsed.query, keep_blank_values=True)
        scopes = qs.get("scope")
        if scopes and any(s != "uploads" for s in scopes):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Uploads are only permitted in the 'uploads' scope.",
                log_path=raw_path,
            )
            return
        names = qs.get("name", [])
        if len(names) != 1:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing or ambiguous 'name' query parameter.",
                log_path=raw_path,
            )
            return
        self._handle_upload(names[0], qs)

    def _handle_archive_sync(self) -> None:
        cl_values = self.headers.get_all("Content-Length")
        if not cl_values:
            self._send_error_json(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required.",
                log_path="/api/archive-sync",
            )
            return
        cleaned_cls = [v.strip() for v in cl_values]
        if len(set(cleaned_cls)) != 1 or not (
            cleaned_cls[0].isascii() and cleaned_cls[0].isdigit()
        ):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid Content-Length header.",
                log_path="/api/archive-sync",
            )
            return
        content_length = int(cleaned_cls[0])
        if content_length > SYNC_MAX_REQUEST_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "Request body exceeds maximum allowed size.",
                log_path="/api/archive-sync",
            )
            return
        raw_body = self.rfile.read(content_length) if content_length > 0 else b""
        if len(raw_body) != content_length:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Incomplete request body.",
                log_path="/api/archive-sync",
            )
            return
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Request body must be valid JSON.",
                log_path="/api/archive-sync",
            )
            return
        if not isinstance(payload, dict):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "JSON body must be an object.",
                log_path="/api/archive-sync",
            )
            return

        configured = self.server.configured_targets()
        target = payload.get("target")
        if target is not None:
            if not isinstance(target, str) or target not in SYNC_TARGETS:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "Invalid 'target'; expected 'drive' or 'rclone'.",
                    log_path="/api/archive-sync",
                )
                return
            if target not in configured:
                self._send_error_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    f"Cloud sync target '{target}' is not configured.",
                    log_path="/api/archive-sync",
                )
                return
        else:
            if not configured:
                self._send_error_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    "No cloud sync targets are configured.",
                    log_path="/api/archive-sync",
                )
                return
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing 'target'; expected 'drive' or 'rclone'.",
                log_path="/api/archive-sync",
            )
            return

        scope = payload.get("scope")
        if scope == "uploads":
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Cloud sync is only permitted for 'exports' and 'projects' scopes.",
                log_path="/api/archive-sync",
            )
            return
        if not isinstance(scope, str) or scope not in SYNC_SCOPES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid or missing 'scope'; expected 'exports' or 'projects'.",
                log_path="/api/archive-sync",
            )
            return

        rel_path = payload.get("path")
        scope_root = self.server.scopes[scope]
        root_resolved = scope_root.resolve(strict=False)
        try:
            abs_path, norm_rel = resolve_scoped_path(root_resolved, rel_path, allow_empty=False)
        except PermissionError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                str(exc),
                log_path="/api/archive-sync",
            )
            return
        except ValueError as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                log_path="/api/archive-sync",
            )
            return

        if not abs_path.exists():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "Target path not found.",
                log_path="/api/archive-sync",
            )
            return

        snapshot = self.server.start_sync_job(
            scope=scope,
            rel_path=norm_rel,
            abs_path=abs_path,
            target=target,
        )
        self._send_json(HTTPStatus.ACCEPTED, snapshot, log_path="/api/archive-sync")

    def _handle_put(self) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        if not self._check_auth(raw_path):
            return
        prefix = "/api/upload/"
        if not raw_path.startswith(prefix):
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found.", log_path=raw_path)
            return
        qs = parse_qs(parsed.query, keep_blank_values=True)
        scopes = qs.get("scope")
        if scopes and any(s != "uploads" for s in scopes):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Uploads are only permitted in the 'uploads' scope.",
                log_path=raw_path,
            )
            return
        raw_suffix = raw_path[len(prefix):]
        if not raw_suffix:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing upload filename.",
                log_path=raw_path,
            )
            return
        try:
            raw_name = unquote(raw_suffix, errors="strict")
        except UnicodeDecodeError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid UTF-8 encoding in upload filename.",
                log_path=raw_path,
            )
            return
        self._handle_upload(raw_name, qs)

    def _handle_upload(self, raw_name: str, qs: dict[str, list[str]]) -> None:
        try:
            filename = sanitize_filename(raw_name)
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), log_path="/api/upload")
            return

        cl_values = self.headers.get_all("Content-Length")
        if not cl_values:
            self._send_error_json(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required.",
                log_path="/api/upload",
            )
            return
        cleaned_cls = [v.strip() for v in cl_values]
        if len(set(cleaned_cls)) != 1:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Conflicting Content-Length headers.",
                log_path="/api/upload",
            )
            return
        cl_raw = cleaned_cls[0]
        if not cl_raw or not (cl_raw.isascii() and cl_raw.isdigit()):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid Content-Length header; must be a non-negative integer.",
                log_path="/api/upload",
            )
            return
        content_length = int(cl_raw)
        if content_length > self.server.max_upload_bytes:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Upload exceeds maximum allowed size ({self.server.max_upload_bytes} bytes).",
                log_path="/api/upload",
            )
            return

        uploads_dir = self.server.scopes["uploads"]
        uploads_dir.mkdir(parents=True, exist_ok=True)
        uploads_resolved = uploads_dir.resolve(strict=True)

        # Honor Expect: 100-continue only after validation succeeds.
        if (
            self.request_version == "HTTP/1.1"
            and self.headers.get("Expect", "").strip().lower() == "100-continue"
        ):
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            self.wfile.flush()

        tmp_path = uploads_resolved / f".partial.{secrets.token_hex(12)}"
        promoted = False
        bytes_written = 0
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "wb") as fh:
                remaining = content_length
                while remaining > 0:
                    chunk = self.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                    if not chunk:
                        raise ConnectionAbortedError(
                            f"Short read: expected {content_length} bytes, got {bytes_written}."
                        )
                    fh.write(chunk)
                    bytes_written += len(chunk)
                    remaining -= len(chunk)
                fh.flush()
                os.fsync(fh.fileno())

            overwrite = qs.get("overwrite", ["0"])[0] == "1"
            with self.server.upload_lock:
                dest_path = uploads_resolved / filename
                if not overwrite:
                    dest_path = _disambiguate_path(uploads_resolved, filename)
                if dest_path.parent.resolve(strict=True) != uploads_resolved:
                    raise PermissionError("Upload destination escapes uploads directory.")
                if dest_path.is_symlink():
                    raise PermissionError("Refusing to overwrite symbolic link.")
                if dest_path.is_dir():
                    raise PermissionError("Destination path is a directory.")
                os.replace(tmp_path, dest_path)
                promoted = True
        except ConnectionAbortedError as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                log_path="/api/upload",
            )
            return
        except PermissionError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                str(exc),
                log_path="/api/upload",
            )
            return
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Failed to store upload: {exc.strerror or exc}",
                log_path="/api/upload",
            )
            return
        finally:
            if not promoted:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        self._send_json(
            HTTPStatus.CREATED,
            {
                "name": dest_path.name,
                "rel": dest_path.name,
                "size": bytes_written,
                "path": str(dest_path),
            },
            log_path="/api/upload",
        )

    def _handle_download(self, raw_path: str, query: str, *, head_only: bool) -> None:
        rest = raw_path[len("/files/"):]
        scope, sep, raw_rel = rest.partition("/")
        lower_scope = scope.lower()
        if "%2f" in lower_scope or "%5c" in lower_scope or "%00" in lower_scope or "\\" in scope:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Forbidden path.",
                head_only=head_only,
                log_path="/files/*",
            )
            return
        if scope not in SCOPES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid scope; expected uploads, exports, or projects.",
                head_only=head_only,
                log_path="/files/*",
            )
            return
        if not sep or not raw_rel:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing file path.",
                head_only=head_only,
                log_path=f"/files/{scope}",
            )
            return

        scope_root = self.server.scopes[scope]
        root_resolved = scope_root.resolve(strict=False)
        try:
            target, norm_rel = _resolve_raw_file_url_path(root_resolved, raw_rel)
        except PermissionError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                str(exc),
                head_only=head_only,
                log_path=f"/files/{scope}",
            )
            return
        except ValueError as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                head_only=head_only,
                log_path=f"/files/{scope}",
            )
            return

        if (
            scope == "uploads"
            and target.parent == root_resolved
            and target.name.lower().startswith(".partial.")
        ):
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "File not found.",
                head_only=head_only,
                log_path=f"/files/{scope}/{norm_rel}",
            )
            return

        if not target.exists():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "File not found.",
                head_only=head_only,
                log_path=f"/files/{scope}/{norm_rel}",
            )
            return
        if target.is_dir():
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Directories cannot be downloaded.",
                head_only=head_only,
                log_path=f"/files/{scope}/{norm_rel}",
            )
            return

        try:
            fh = open(target, "rb")
        except FileNotFoundError:
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "File not found.",
                head_only=head_only,
                log_path=f"/files/{scope}/{norm_rel}",
            )
            return
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                f"Cannot open file: {exc.strerror or exc}",
                head_only=head_only,
                log_path=f"/files/{scope}/{norm_rel}",
            )
            return

        with fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                self._send_error_json(
                    HTTPStatus.FORBIDDEN,
                    "Target is not a regular file.",
                    head_only=head_only,
                    log_path=f"/files/{scope}/{norm_rel}",
                )
                return

            total_size = int(st.st_size)
            range_header = self.headers.get("Range")
            if range_header is not None:
                try:
                    start, end = parse_range_header(range_header, total_size)
                except ValueError:
                    self._send_error_json(
                        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                        "Requested range not satisfiable.",
                        extra_headers={
                            "Content-Range": f"bytes */{total_size}",
                            "Accept-Ranges": "bytes",
                        },
                        head_only=head_only,
                        log_path=f"/files/{scope}/{norm_rel}",
                    )
                    return
                status = HTTPStatus.PARTIAL_CONTENT
                length = end - start + 1
            else:
                start = 0
                end = total_size - 1
                status = HTTPStatus.OK
                length = total_size

            guessed_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            qs = parse_qs(query, keep_blank_values=True)
            want_inline = qs.get("inline", ["0"])[0] == "1" and guessed_type in INLINE_MEDIA_TYPES
            disposition = _build_content_disposition(target.name, inline=want_inline)

            self.send_response(int(status))
            self.send_header("Content-Type", guessed_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", disposition)
            self.send_header("Last-Modified", email.utils.formatdate(st.st_mtime, usegmt=True))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
            self._send_security_headers()
            self.end_headers()

            if not head_only and length > 0:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(DOWNLOAD_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def _handle_delete(self) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        if not self._check_auth(raw_path):
            return
        if raw_path != "/api/file":
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found.", log_path=raw_path)
            return
        qs = parse_qs(parsed.query, keep_blank_values=True)
        scopes = qs.get("scope", [])
        if "projects" in scopes:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Scope 'projects' is read-only.",
                log_path=raw_path,
            )
            return
        if len(scopes) != 1 or scopes[0] not in MUTABLE_SCOPES:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Invalid or missing scope; expected uploads or exports.",
                log_path=raw_path,
            )
            return
        paths = qs.get("path", [])
        if len(paths) != 1:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Missing or ambiguous 'path' query parameter.",
                log_path=raw_path,
            )
            return

        scope = scopes[0]
        scope_root = self.server.scopes[scope]
        try:
            target, norm_rel = _resolve_delete_target(scope_root, paths[0])
        except FileNotFoundError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "File not found.", log_path=raw_path)
            return
        except PermissionError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, str(exc), log_path=raw_path)
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), log_path=raw_path)
            return

        try:
            target.unlink()
        except FileNotFoundError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "File not found.", log_path=raw_path)
            return
        except OSError as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Failed to delete file: {exc.strerror or exc}",
                log_path=raw_path,
            )
            return

        self._send_json(HTTPStatus.OK, {"deleted": norm_rel}, log_path=raw_path)


def make_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_root: str | os.PathLike[str] | None = None,
    *,
    user: str = DEFAULT_USER,
    password: str | None = None,
    password_file: str | os.PathLike[str] | None = None,
    allow_no_auth: bool = False,
    cert: str | os.PathLike[str] | None = None,
    key: str | os.PathLike[str] | None = None,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_MB * 1024 * 1024,
    kiosk_url: str | None = None,
    base_path: str = "",
    sync_drive_root: str | os.PathLike[str] | None = None,
    rclone_remote: str | None = None,
    queue_state_file: str | os.PathLike[str] | None = None,
) -> FileBridgeServer:
    """Validate configuration and construct a ``FileBridgeServer`` instance."""
    bind_host = host.strip().strip("[]")
    if not bind_host:
        raise ValueError("Host must not be empty.")
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"Port must be an integer between 0 and 65535, got {port!r}.")
    if (
        isinstance(max_upload_bytes, bool)
        or not isinstance(max_upload_bytes, int)
        or max_upload_bytes < 1
    ):
        raise ValueError("max_upload_bytes must be a positive integer.")

    loopback = is_loopback_host(bind_host)
    if allow_no_auth and not loopback:
        raise ValueError(
            f"Refusing to run with --allow-no-auth on non-loopback host {bind_host!r}. "
            "Bind to 127.0.0.1/::1/localhost or provide --password-file."
        )
    if allow_no_auth and (password is not None or password_file is not None):
        raise ValueError("Cannot combine --allow-no-auth with --password-file or password.")

    if password is not None and password_file is not None:
        raise ValueError("Specify either password or password_file, not both.")

    if allow_no_auth:
        auth_enabled = False
        auth_user = ""
        auth_password = ""
    else:
        if password_file is not None:
            resolved_password = read_password_file(password_file)
        elif password is not None:
            resolved_password = password.strip()
        else:
            if not loopback:
                raise ValueError(
                    f"Refusing to bind to non-loopback host {bind_host!r} without --password-file."
                )
            raise ValueError(
                "Authentication requires --password-file (or --allow-no-auth on loopback hosts)."
            )
        if not resolved_password:
            raise ValueError("Password must not be empty.")
        auth_user = user
        if not auth_user:
            raise ValueError("--user must not be empty when authentication is enabled.")
        auth_enabled = True
        auth_password = resolved_password

    if bool(cert) != bool(key):
        raise ValueError("Both --cert and --key must be provided together.")
    ssl_context: ssl.SSLContext | None = None
    if cert and key:
        cert_path = Path(cert)
        key_path = Path(key)
        if not cert_path.is_file():
            raise ValueError(f"TLS certificate file not found: {cert_path}")
        if not key_path.is_file():
            raise ValueError(f"TLS private key file not found: {key_path}")
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    validated_kiosk_url = validate_kiosk_url(kiosk_url)
    validated_base_path = normalize_base_path(base_path)
    validated_rclone_remote = _validate_rclone_remote(rclone_remote)
    resolved_drive_root: str | None = None
    if sync_drive_root is not None:
        raw_drive = str(sync_drive_root).strip()
        if raw_drive:
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_drive):
                raise ValueError("Invalid --sync-drive-root: contains control characters.")
            resolved_drive_root = str(Path(raw_drive).expanduser().resolve(strict=False))
    resolved_queue_file = (
        Path(queue_state_file).expanduser()
        if queue_state_file is not None and str(queue_state_file).strip()
        else None
    )
    root_path = Path(data_root) if data_root is not None else default_data_root()

    return FileBridgeServer(
        bind_host,
        port,
        root_path,
        auth_enabled=auth_enabled,
        auth_user=auth_user,
        auth_password=auth_password,
        max_upload_bytes=max_upload_bytes,
        kiosk_url=validated_kiosk_url,
        ssl_context=ssl_context,
        base_path=validated_base_path,
        sync_drive_root=resolved_drive_root,
        rclone_remote=validated_rclone_remote,
        queue_state_file=resolved_queue_file,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="HTTP/HTTPS File Transfer Bridge for RGB MoCap web kiosk sessions."
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind address (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"TCP port (default: {DEFAULT_PORT}; 0 chooses an ephemeral port).",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="Root directory containing uploads/, exports/, and projects/ "
        "(default: $RGB_MOCAP_DATA or repository root).",
    )
    parser.add_argument(
        "--user",
        default=DEFAULT_USER,
        help=f"HTTP Basic Auth username (default: {DEFAULT_USER}).",
    )
    parser.add_argument(
        "--password-file",
        default=None,
        help="Path to file whose first non-empty stripped line is the Basic Auth password.",
    )
    parser.add_argument(
        "--allow-no-auth",
        action="store_true",
        help="Disable HTTP Basic Auth (ONLY allowed when --host is loopback).",
    )
    parser.add_argument(
        "--cert",
        default=None,
        help="Optional TLS certificate PEM path (requires --key).",
    )
    parser.add_argument(
        "--key",
        default=None,
        help="Optional TLS private key PEM path (requires --cert).",
    )
    parser.add_argument(
        "--max-upload-mb",
        type=int,
        default=DEFAULT_MAX_UPLOAD_MB,
        help=f"Maximum upload size in MiB (default: {DEFAULT_MAX_UPLOAD_MB}, must be >= 1).",
    )
    parser.add_argument(
        "--kiosk-url",
        default=None,
        help="Optional http:// or https:// URL for the 'Back to RGB MoCap' button.",
    )
    parser.add_argument(
        "--base-path",
        default="",
        help="Optional reverse-proxy URL base path prefix (e.g. '/_files').",
    )
    parser.add_argument(
        "--sync-drive-root",
        default=os.environ.get("WEB_SYNC_DRIVE_ROOT") or None,
        help="Optional Google Drive root path for POST /api/archive-sync target='drive' "
        "(default: $WEB_SYNC_DRIVE_ROOT).",
    )
    parser.add_argument(
        "--rclone-remote",
        default=os.environ.get("WEB_RCLONE_REMOTE") or None,
        help="Optional rclone remote destination for POST /api/archive-sync target='rclone' "
        "(default: $WEB_RCLONE_REMOTE).",
    )
    parser.add_argument(
        "--queue-state-file",
        default=None,
        help="Path to watch queue state JSON file "
        "(default: <data-root>/cache/watch_queue_state.json).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.max_upload_mb < 1:
        parser.error("--max-upload-mb must be >= 1.")

    try:
        server = make_server(
            host=args.host,
            port=args.port,
            data_root=args.data_root,
            user=args.user,
            password_file=args.password_file,
            allow_no_auth=args.allow_no_auth,
            cert=args.cert,
            key=args.key,
            max_upload_bytes=args.max_upload_mb * 1024 * 1024,
            kiosk_url=args.kiosk_url,
            base_path=args.base_path,
            sync_drive_root=args.sync_drive_root,
            rclone_remote=args.rclone_remote,
            queue_state_file=args.queue_state_file,
        )
    except (ValueError, OSError, ssl.SSLError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    scheme = "https" if server.tls_enabled else "http"
    display_host = f"[{server.bind_host}]" if ":" in server.bind_host else server.bind_host
    auth_note = "enabled" if server.auth_enabled else "DISABLED (loopback only)"
    sys.stderr.write(
        f"[file-bridge] Listening on {scheme}://{display_host}:{server.server_port} "
        f"(data_root={server.data_root}, auth={auth_note})\n"
    )
    sys.stderr.flush()

    stop_event = threading.Event()

    def _request_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        daemon=True,
    )
    thread.start()
    try:
        while thread.is_alive() and not stop_event.wait(0.25):
            pass
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
