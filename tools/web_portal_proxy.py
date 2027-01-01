#!/usr/bin/env python3
"""Single-port authenticated reverse proxy and Web Studio portal for RGB MoCap.

Pure Python 3.10+ standard library HTTP/1.1 + RFC 6455 WebSocket reverse proxy
unifying the KasmVNC/Selkies stream endpoint and the optional File Bridge behind
a single listening port with HMAC-signed HttpOnly session cookies and Basic Auth.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import select
import signal
import socket
import ssl
import stat
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import parse_qs, quote, urlsplit

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 6900
DEFAULT_USER = "rgbmocap"
DEFAULT_BACKEND = "kasmvnc"
DEFAULT_TITLE = "RGB MoCap Web Studio"
DEFAULT_SESSION_TTL = 86400
AUTH_REALM = "RGB MoCap"
SESSION_COOKIE_NAME = "rgbmocap_portal_session"
FILES_PREFIX = "/_files"
STREAM_CHUNK_SIZE = 65536
MAX_HEADER_BYTES = 65536
MAX_LOGIN_BODY_BYTES = 65536
MAX_ACTIVE_SESSIONS = 1024
UPSTREAM_TIMEOUT_SEC = 15.0

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

PORTAL_CSP = (
    "default-src 'self'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

LOGIN_CSP = (
    "default-src 'self'; "
    "script-src 'none'; "
    "style-src 'unsafe-inline'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


@dataclass(frozen=True)
class UpstreamTarget:
    scheme: str
    hostname: str
    port: int
    netloc: str
    base_path: str
    is_loopback: bool


@dataclass(frozen=True)
class PortalConfig:
    listen_host: str
    listen_port: int
    upstream_stream: UpstreamTarget
    upstream_files: UpstreamTarget | None
    user: str
    password: str
    ssl_cert: str
    ssl_key: str
    backend: str
    title: str
    session_ttl: int = DEFAULT_SESSION_TTL

    @property
    def tls_enabled(self) -> bool:
        return bool(self.ssl_cert and self.ssl_key)

    @property
    def basic_auth_header(self) -> str:
        raw = f"{self.user}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` resolves syntactically to loopback."""
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def parse_upstream_url(raw_url: str, label: str = "upstream URL") -> UpstreamTarget:
    """Validate and normalize an HTTP/HTTPS upstream base URL."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError(f"{label} must be non-empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{label} contains invalid control characters")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{label} must use http:// or https://, got {raw_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not include query or fragment components")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"{label} is missing a hostname: {raw_url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} has an invalid port: {raw_url!r}") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (1 <= port <= 65535):
        raise ValueError(f"{label} port must be between 1 and 65535, got {port}")

    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 443 if scheme == "https" else 80
    netloc = host_fmt if port == default_port else f"{host_fmt}:{port}"
    base_path = parsed.path.rstrip("/")
    return UpstreamTarget(
        scheme=scheme,
        hostname=hostname,
        port=port,
        netloc=netloc,
        base_path=base_path,
        is_loopback=is_loopback_host(hostname),
    )


def read_password_file(path: str | os.PathLike[str]) -> str:
    """Read the first non-empty stripped line from a UTF-8 password file."""
    pw_path = Path(path)
    if not pw_path.is_file():
        raise ValueError(f"Password file does not exist or is not a file: {pw_path}")
    try:
        st = pw_path.stat()
        if stat.S_IMODE(st.st_mode) & 0o077:
            print(
                f"web_portal_proxy: warning: password file {pw_path} is accessible "
                "by group or others (recommended mode: 0600)",
                file=sys.stderr,
            )
    except OSError:
        pass
    try:
        text = pw_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Password file is not valid UTF-8: {pw_path}") from exc
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    raise ValueError(f"Password file is empty: {pw_path}")


def make_upstream_ssl_context(target: UpstreamTarget) -> ssl.SSLContext | None:
    """Create a TLS context; allow self-signed certs ONLY for loopback upstreams."""
    if target.scheme != "https":
        return None
    ctx = ssl.create_default_context()
    if target.is_loopback:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _sanitize_next_path(raw_next: str | None, fallback: str = "/_portal/") -> str:
    if not raw_next:
        return fallback
    candidate = raw_next.strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    if "\\" in candidate or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return fallback
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        return fallback
    if parts.path in ("/_portal/login", "/_portal/logout"):
        return fallback
    return candidate


def _parse_cookie_value(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == name:
            return v.strip()
    return None


def _strip_portal_cookie(cookie_header: str) -> str:
    kept: list[str] = []
    for part in cookie_header.split(";"):
        segment = part.strip()
        if not segment:
            continue
        if "=" in segment:
            k, _ = segment.split("=", 1)
            if k.strip() == SESSION_COOKIE_NAME:
                continue
        kept.append(segment)
    return "; ".join(kept)


def _connection_header_tokens(headers: Mapping[str, str] | Sequence[tuple[str, str]]) -> set[str]:
    tokens: set[str] = set()
    items = headers.items() if isinstance(headers, Mapping) else headers
    for k, v in items:
        if k.lower() == "connection":
            for tok in v.split(","):
                cleaned = tok.strip().lower()
                if cleaned:
                    tokens.add(cleaned)
    return tokens


def _rewrite_files_location(location: str, upstream: UpstreamTarget) -> str:
    """Rewrite root-relative or self-origin Location headers under ``/_files``."""
    loc = location.strip()
    if not loc:
        return location
    if loc.startswith("/") and not loc.startswith("//"):
        if loc == FILES_PREFIX or loc.startswith(f"{FILES_PREFIX}/"):
            return loc
        return f"{FILES_PREFIX}{loc}"
    parsed = urlsplit(loc)
    if parsed.scheme.lower() == upstream.scheme and parsed.netloc.lower() == upstream.netloc.lower():
        path = parsed.path or "/"
        if not path.startswith(f"{FILES_PREFIX}/") and path != FILES_PREFIX:
            path = f"{FILES_PREFIX}{path}" if path.startswith("/") else f"{FILES_PREFIX}/{path}"
        rebuilt = path
        if parsed.query:
            rebuilt += f"?{parsed.query}"
        if parsed.fragment:
            rebuilt += f"#{parsed.fragment}"
        return rebuilt
    return location


def _strip_files_prefix(raw_path: str) -> str:
    if raw_path == FILES_PREFIX or raw_path == f"{FILES_PREFIX}/":
        return "/"
    if raw_path.startswith(f"{FILES_PREFIX}/"):
        return raw_path[len(FILES_PREFIX) :]
    return raw_path


def _join_upstream_target(upstream: UpstreamTarget, path: str, query: str) -> str:
    clean_path = path if path.startswith("/") else f"/{path}"
    full_path = f"{upstream.base_path}{clean_path}" if upstream.base_path else clean_path
    if query:
        return f"{full_path}?{query}"
    return full_path


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class SessionStore:
    """HMAC-SHA256 signed session tokens with server-side revocation support."""

    def __init__(self, user: str, ttl: int = DEFAULT_SESSION_TTL, secret_key: bytes | None = None) -> None:
        self._user = user
        self._ttl = max(60, int(ttl))
        self._key = secret_key if secret_key is not None else secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._active: dict[str, tuple[str, int]] = {}

    def _sign(self, user: str, issued_at: int, nonce: str) -> str:
        payload = f"{user}:{issued_at}:{nonce}".encode("utf-8")
        digest = hmac.new(self._key, payload, hashlib.sha256).digest()
        return _b64url_encode(digest)

    def _prune_locked(self, now: int) -> None:
        expired = [n for n, (_, exp) in self._active.items() if exp <= now]
        for n in expired:
            self._active.pop(n, None)
        while len(self._active) >= MAX_ACTIVE_SESSIONS:
            oldest_key = next(iter(self._active))
            self._active.pop(oldest_key, None)

    def issue(self) -> str:
        now = int(time.time())
        expires_at = now + self._ttl
        nonce = secrets.token_hex(16)
        sig = self._sign(self._user, now, nonce)
        with self._lock:
            self._prune_locked(now)
            self._active[nonce] = (self._user, expires_at)
        return f"{now}.{nonce}.{sig}"

    def _parse_and_check_sig(self, token: str | None) -> tuple[int, str] | None:
        if not token or len(token) > 512:
            return None
        parts = token.split(".")
        if len(parts) != 3:
            return None
        issued_raw, nonce, sig = parts
        if not issued_raw.isdigit() or not nonce or len(nonce) > 64:
            return None
        issued_at = int(issued_raw)
        expected = self._sign(self._user, issued_at, nonce)
        if not hmac.compare_digest(sig.encode("ascii", "ignore"), expected.encode("ascii")):
            return None
        return issued_at, nonce

    def verify(self, token: str | None) -> bool:
        parsed = self._parse_and_check_sig(token)
        if parsed is None:
            return False
        issued_at, nonce = parsed
        now = int(time.time())
        if issued_at > now + 5:
            return False
        with self._lock:
            entry = self._active.get(nonce)
            if entry is None:
                return False
            user, exp = entry
            if exp <= now:
                self._active.pop(nonce, None)
                return False
            return hmac.compare_digest(user.encode("utf-8"), self._user.encode("utf-8"))

    def revoke(self, token: str | None) -> None:
        parsed = self._parse_and_check_sig(token)
        if parsed is None:
            return
        _, nonce = parsed
        with self._lock:
            self._active.pop(nonce, None)


def render_login_html(
    title: str,
    *,
    error_message: str = "",
    next_url: str = "/_portal/",
    username: str = DEFAULT_USER,
) -> bytes:
    """Render the zero-dependency dark login page."""
    esc_title = html.escape(title, quote=True)
    esc_next = html.escape(_sanitize_next_path(next_url), quote=True)
    esc_user = html.escape(username, quote=True)
    error_block = ""
    if error_message:
        error_block = (
            f'<div class="error" role="alert">{html.escape(error_message, quote=True)}</div>'
        )
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in &middot; {esc_title}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0b0e14;
    --surface: #131822;
    --border: #252d3d;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --danger-bg: rgba(248, 81, 73, 0.14);
    --danger-border: rgba(248, 81, 73, 0.45);
    --danger-text: #ff9b96;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    height: 100%;
    background: radial-gradient(circle at 20% 20%, #152036 0%, var(--bg) 55%);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans CJK SC", sans-serif;
  }}
  .wrap {{
    min-height: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }}
  .card {{
    width: 100%;
    max-width: 390px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 28px 26px 24px;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.5);
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 6px;
  }}
  .dot {{
    width: 11px;
    height: 11px;
    border-radius: 50%;
    background: linear-gradient(135deg, #38bdf8, #3b82f6);
    box-shadow: 0 0 12px rgba(56, 189, 248, 0.65);
    flex-shrink: 0;
  }}
  h1 {{
    margin: 0;
    font-size: 19px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }}
  p.sub {{
    margin: 0 0 20px;
    color: var(--muted);
    font-size: 13px;
  }}
  .error {{
    margin-bottom: 16px;
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--danger-bg);
    border: 1px solid var(--danger-border);
    color: var(--danger-text);
    font-size: 13px;
  }}
  label {{
    display: block;
    font-size: 12px;
    font-weight: 500;
    color: var(--muted);
    margin-bottom: 6px;
  }}
  input[type="text"], input[type="password"] {{
    width: 100%;
    padding: 10px 12px;
    margin-bottom: 14px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: #0d1117;
    color: var(--text);
    font-size: 14px;
    outline: none;
    transition: border-color 0.15s ease;
  }}
  input:focus {{
    border-color: var(--accent);
  }}
  button {{
    width: 100%;
    padding: 11px 14px;
    margin-top: 4px;
    border: 0;
    border-radius: 8px;
    background: var(--accent);
    color: #fff;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease;
  }}
  button:hover {{
    background: var(--accent-hover);
  }}
</style>
</head>
<body>
  <main class="wrap">
    <form class="card" method="post" action="/_portal/login">
      <div class="brand">
        <span class="dot" aria-hidden="true"></span>
        <h1>{esc_title}</h1>
      </div>
      <p class="sub">Sign in to access the desktop stream and file bridge.</p>
      {error_block}
      <input type="hidden" name="next" value="{esc_next}">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" value="{esc_user}" autocomplete="username" required>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
      <button type="submit">Sign in</button>
    </form>
  </main>
</body>
</html>
"""
    return doc.encode("utf-8")


def render_portal_shell_html(title: str, backend: str, *, has_files: bool) -> bytes:
    """Render the zero-external-CDN unified single-port Web Studio shell."""
    esc_title = html.escape(title, quote=True)
    esc_backend = html.escape("Selkies" if backend == "selkies" else "KasmVNC", quote=True)
    files_badge = "" if has_files else ' <span class="badge-muted">off</span>'
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0b0e14;
    --bar: #111620;
    --drawer: #131822;
    --border: #252d3d;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #3b82f6;
    --btn-bg: #1c2433;
    --btn-hover: #263146;
    --danger-hover: #7f1d1d;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans CJK SC", sans-serif;
  }}
  .studio {{
    display: flex;
    flex-direction: column;
    width: 100vw;
    height: 100vh;
  }}
  .topbar {{
    height: 40px;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 12px;
    background: var(--bar);
    border-bottom: 1px solid var(--border);
    gap: 12px;
    z-index: 20;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }}
  .dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #22c55e;
    box-shadow: 0 0 8px rgba(34, 197, 94, 0.7);
    flex-shrink: 0;
  }}
  .title {{
    font-size: 13px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .badge {{
    font-size: 11px;
    color: #93c5fd;
    background: rgba(59, 130, 246, 0.16);
    border: 1px solid rgba(59, 130, 246, 0.35);
    border-radius: 999px;
    padding: 1px 8px;
    flex-shrink: 0;
  }}
  .badge-muted {{
    font-size: 10px;
    color: var(--muted);
    margin-left: 4px;
  }}
  .actions {{
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }}
  .actions form {{
    margin: 0;
    display: inline-flex;
  }}
  button.btn {{
    appearance: none;
    height: 28px;
    padding: 0 11px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--btn-bg);
    color: var(--text);
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    transition: background 0.12s ease, border-color 0.12s ease;
  }}
  button.btn:hover {{
    background: var(--btn-hover);
    border-color: #364156;
  }}
  button.btn.active {{
    background: rgba(59, 130, 246, 0.22);
    border-color: var(--accent);
    color: #dbeafe;
  }}
  button.btn.logout:hover {{
    background: var(--danger-hover);
    border-color: #b91c1c;
  }}
  .viewport {{
    position: relative;
    flex: 1 1 auto;
    min-height: 0;
    width: 100%;
    overflow: hidden;
  }}
  #stream-frame {{
    width: 100%;
    height: 100%;
    border: 0;
    display: block;
    background: #000;
  }}
  .drawer {{
    position: absolute;
    top: 0;
    right: 0;
    bottom: 0;
    width: min(560px, 92vw);
    background: var(--drawer);
    border-left: 1px solid var(--border);
    box-shadow: -18px 0 42px rgba(0, 0, 0, 0.52);
    transform: translateX(100%);
    transition: transform 0.22s ease;
    display: flex;
    flex-direction: column;
    z-index: 15;
  }}
  .drawer.open {{
    transform: translateX(0);
  }}
  .drawer-head {{
    height: 36px;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 12px;
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    font-weight: 600;
    color: var(--text);
  }}
  #files-frame {{
    flex: 1 1 auto;
    width: 100%;
    border: 0;
    display: block;
    background: var(--bg);
  }}
</style>
</head>
<body>
  <div class="studio">
    <header class="topbar">
      <div class="brand">
        <span class="dot" aria-hidden="true"></span>
        <span class="title">{esc_title}</span>
        <span class="badge">{esc_backend}</span>
      </div>
      <div class="actions">
        <button id="toggle-files" class="btn" type="button" aria-expanded="false" aria-controls="files-drawer">Files{files_badge}</button>
        <button id="toggle-fullscreen" class="btn" type="button">Fullscreen</button>
        <form method="post" action="/_portal/logout">
          <button class="btn logout" type="submit">Logout</button>
        </form>
      </div>
    </header>
    <main class="viewport">
      <iframe id="stream-frame" src="/" title="RGB MoCap Desktop Stream" allow="clipboard-read; clipboard-write; fullscreen; autoplay" allowfullscreen></iframe>
      <aside id="files-drawer" class="drawer" aria-label="File Bridge Drawer" aria-hidden="true">
        <div class="drawer-head">
          <span>File Bridge</span>
          <button id="close-files" class="btn" type="button" aria-label="Close File Bridge">Close</button>
        </div>
        <iframe id="files-frame" src="/_files/" title="RGB MoCap File Bridge"></iframe>
      </aside>
    </main>
  </div>
<script>
(function() {{
  var drawer = document.getElementById("files-drawer");
  var toggleFiles = document.getElementById("toggle-files");
  var closeFiles = document.getElementById("close-files");
  var toggleFs = document.getElementById("toggle-fullscreen");

  function setDrawerOpen(open) {{
    drawer.classList.toggle("open", open);
    drawer.setAttribute("aria-hidden", open ? "false" : "true");
    toggleFiles.setAttribute("aria-expanded", open ? "true" : "false");
    toggleFiles.classList.toggle("active", open);
  }}

  toggleFiles.addEventListener("click", function() {{
    setDrawerOpen(!drawer.classList.contains("open"));
  }});
  closeFiles.addEventListener("click", function() {{
    setDrawerOpen(false);
  }});
  document.addEventListener("keydown", function(ev) {{
    if (ev.key === "Escape" && drawer.classList.contains("open")) {{
      setDrawerOpen(false);
    }}
  }});
  toggleFs.addEventListener("click", function() {{
    if (!document.fullscreenElement) {{
      document.documentElement.requestFullscreen().catch(function() {{}});
    }} else {{
      document.exitFullscreen().catch(function() {{}});
    }}
  }});
  document.addEventListener("fullscreenchange", function() {{
    toggleFs.textContent = document.fullscreenElement ? "Exit Fullscreen" : "Fullscreen";
  }});
}})();
</script>
</body>
</html>
"""
    return doc.encode("utf-8")


def _build_forwarded_headers(
    handler: BaseHTTPRequestHandler,
    upstream: UpstreamTarget,
    config: PortalConfig,
    *,
    is_websocket: bool = False,
    forwarded_prefix: str | None = None,
) -> list[tuple[str, str]]:
    """Build sanitized headers to forward to an upstream server."""
    extra_hop = _connection_header_tokens(handler.headers.items())
    out: list[tuple[str, str]] = [("Host", upstream.netloc)]

    client_host = handler.headers.get("Host", "")
    if client_host:
        out.append(("X-Forwarded-Host", client_host))
    out.append(("X-Forwarded-Proto", "https" if config.tls_enabled else "http"))
    client_ip = handler.client_address[0] if handler.client_address else ""
    existing_xff = handler.headers.get("X-Forwarded-For", "").strip()
    if client_ip:
        xff = f"{existing_xff}, {client_ip}" if existing_xff else client_ip
        out.append(("X-Forwarded-For", xff))
    if forwarded_prefix is not None:
        out.append(("X-Forwarded-Prefix", forwarded_prefix))

    for key, value in handler.headers.items():
        lk = key.lower()
        if lk in (
            "host",
            "expect",
            "content-length",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-forwarded-for",
            "x-forwarded-prefix",
        ):
            continue
        if lk == "authorization":
            if upstream.is_loopback:
                continue
            out.append((key, value))
            continue
        if lk == "cookie":
            cleaned = _strip_portal_cookie(value)
            if cleaned:
                out.append(("Cookie", cleaned))
            continue
        if is_websocket:
            if lk in ("proxy-authenticate", "proxy-authorization", "te", "trailer", "keep-alive"):
                continue
            if lk in ("connection", "upgrade"):
                continue
            out.append((key, value))
        else:
            if lk in HOP_BY_HOP_HEADERS or lk in extra_hop:
                continue
            out.append((key, value))

    if upstream.is_loopback:
        out.append(("Authorization", config.basic_auth_header))

    if is_websocket:
        out.append(("Connection", "Upgrade"))
        out.append(("Upgrade", "websocket"))

    return out


class PortalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: PortalConfig,
    ) -> None:
        self.config = config
        self.sessions = SessionStore(config.user, ttl=config.session_ttl)
        self.shutdown_event = threading.Event()
        self.stream_ssl_ctx = make_upstream_ssl_context(config.upstream_stream)
        self.files_ssl_ctx = (
            make_upstream_ssl_context(config.upstream_files)
            if config.upstream_files is not None
            else None
        )
        host = server_address[0].strip().strip("[]")
        try:
            if isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address):
                self.address_family = socket.AF_INET6
        except ValueError:
            pass
        super().__init__(server_address, PortalRequestHandler)

    def handle_error(self, request: object, client_address: object) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError)):
            return
        sys.stderr.write(f"web_portal_proxy: connection error from {client_address}\n")


class PortalRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Unbuffered rfile prevents read-ahead bytes from being lost on WebSocket upgrade
    # while keeping large read(STREAM_CHUNK_SIZE) calls efficient for streaming uploads.
    rbufsize = 0

    def log_message(self, format: str, *args: object) -> None:
        return

    @property
    def portal(self) -> PortalHTTPServer:
        return self.server  # type: ignore[return-value]

    @property
    def config(self) -> PortalConfig:
        return self.portal.config

    def _is_websocket_upgrade(self) -> bool:
        upgrade = self.headers.get("Upgrade", "").lower()
        conn_tokens = _connection_header_tokens(self.headers.items())
        return "websocket" in upgrade and "upgrade" in conn_tokens

    def _accepts_html(self) -> bool:
        accept = self.headers.get("Accept", "").lower()
        return "text/html" in accept

    def _prefers_json(self) -> bool:
        accept = self.headers.get("Accept", "").lower()
        ctype = self.headers.get("Content-Type", "").lower()
        if "application/json" in ctype:
            return True
        return "application/json" in accept and "text/html" not in accept

    def _cookie_header(self, value: str, *, max_age: int) -> str:
        attrs = [
            f"{SESSION_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if max_age == 0:
            attrs.append("Expires=Thu, 01 Jan 1970 00:00:00 GMT")
        if self.config.tls_enabled:
            attrs.append("Secure")
        return "; ".join(attrs)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: Sequence[tuple[str, str]] = (),
        send_body: bool = True,
    ) -> None:
        reason = HTTPStatus(status).phrase
        self.send_response_only(status, reason)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for key, val in extra_headers:
            self.send_header(key, val)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if send_body and body:
            self.wfile.write(body)
            self.wfile.flush()

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, object],
        *,
        extra_headers: Sequence[tuple[str, str]] = (),
        send_body: bool = True,
    ) -> None:
        data = (json.dumps(payload) + "\n").encode("utf-8")
        self._send_bytes(
            status,
            data,
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
            send_body=send_body,
        )

    def _send_redirect(
        self,
        location: str,
        *,
        status: int = 302,
        extra_headers: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.send_response_only(status, HTTPStatus(status).phrase)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, val in extra_headers:
            self.send_header(key, val)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _verify_credentials(self, user: str, password: str) -> bool:
        user_ok = hmac.compare_digest(user.encode("utf-8"), self.config.user.encode("utf-8"))
        pass_ok = hmac.compare_digest(password.encode("utf-8"), self.config.password.encode("utf-8"))
        return bool(user_ok & pass_ok)

    def _is_authenticated(self) -> tuple[bool, str | None]:
        auth_header = self.headers.get("Authorization")
        if auth_header:
            parts = auth_header.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "basic":
                try:
                    decoded = base64.b64decode(parts[1].strip().encode("ascii"), validate=True).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    decoded = ""
                if ":" in decoded:
                    cand_user, cand_pass = decoded.split(":", 1)
                    if self._verify_credentials(cand_user, cand_pass):
                        return True, _parse_cookie_value(self.headers.get("Cookie"), SESSION_COOKIE_NAME)

        token = _parse_cookie_value(self.headers.get("Cookie"), SESSION_COOKIE_NAME)
        if token and self.portal.sessions.verify(token):
            return True, token
        return False, token

    def _reject_unauthenticated(self, raw_path: str) -> None:
        is_html_nav = (
            self.command in ("GET", "HEAD")
            and not self._is_websocket_upgrade()
            and self._accepts_html()
            and raw_path in ("/_portal", "/_portal/", "/", FILES_PREFIX, f"{FILES_PREFIX}/")
        )
        if is_html_nav:
            target = "/_portal/login"
            if raw_path not in ("/_portal", "/_portal/", "/"):
                target = f"/_portal/login?next={quote(raw_path, safe='/')}"
            self._send_redirect(target, status=302)
            return

        self._send_json(
            401,
            {"ok": False, "error": "Authentication required"},
            extra_headers=[("WWW-Authenticate", f'Basic realm="{AUTH_REALM}"')],
            send_body=self.command != "HEAD",
        )

    def _read_bounded_body(self, limit: int) -> bytes | None:
        cl_values = self.headers.get_all("Content-Length") or []
        te_header = self.headers.get("Transfer-Encoding", "")
        if len(cl_values) > 1 or (cl_values and te_header):
            return None
        if cl_values:
            raw_cl = cl_values[0].strip()
            if not raw_cl.isdigit():
                return None
            length = int(raw_cl)
            if length > limit:
                return None
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                piece = self.rfile.read(min(remaining, STREAM_CHUNK_SIZE))
                if not piece:
                    return None
                chunks.append(piece)
                remaining -= len(piece)
            return b"".join(chunks)
        if "chunked" in te_header.lower():
            return self._read_chunked_bounded(limit)
        return b""

    def _read_chunked_bounded(self, limit: int) -> bytes | None:
        total = 0
        out: list[bytes] = []
        while True:
            line = self.rfile.readline(MAX_HEADER_BYTES)
            if not line or not line.endswith(b"\n"):
                return None
            size_part = line.split(b";", 1)[0].strip()
            try:
                size = int(size_part, 16)
            except ValueError:
                return None
            if size < 0 or total + size > limit:
                return None
            if size == 0:
                while True:
                    trailer = self.rfile.readline(MAX_HEADER_BYTES)
                    if not trailer:
                        return None
                    if trailer in (b"\r\n", b"\n"):
                        return b"".join(out)
            remaining = size
            while remaining > 0:
                piece = self.rfile.read(min(remaining, STREAM_CHUNK_SIZE))
                if not piece:
                    return None
                out.append(piece)
                remaining -= len(piece)
            total += size
            crlf = self.rfile.readline(16)
            if crlf not in (b"\r\n", b"\n"):
                return None

    def _handle_healthz(self) -> None:
        if self.command not in ("GET", "HEAD"):
            self._send_json(405, {"ok": False, "error": "Method not allowed"}, extra_headers=[("Allow", "GET, HEAD")])
            return
        self._send_json(
            200,
            {"ok": True, "backend": self.config.backend},
            send_body=self.command != "HEAD",
        )

    def _handle_login(self, query: str) -> None:
        qs = parse_qs(query, keep_blank_values=False)
        next_param = _sanitize_next_path(qs.get("next", [None])[0])

        if self.command in ("GET", "HEAD"):
            body = render_login_html(
                self.config.title,
                next_url=next_param,
                username=self.config.user,
            )
            self._send_bytes(
                200,
                body,
                "text/html; charset=utf-8",
                extra_headers=[("Content-Security-Policy", LOGIN_CSP)],
                send_body=self.command != "HEAD",
            )
            return

        if self.command != "POST":
            self._send_json(
                405,
                {"ok": False, "error": "Method not allowed"},
                extra_headers=[("Allow", "GET, HEAD, POST")],
            )
            return

        raw_body = self._read_bounded_body(MAX_LOGIN_BODY_BYTES)
        if raw_body is None:
            self._send_json(400, {"ok": False, "error": "Invalid login request body"})
            return

        ctype = self.headers.get("Content-Type", "").lower()
        cand_user = ""
        cand_pass = ""
        posted_next: str | None = None
        if "application/json" in ctype:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON body must be an object")
                cand_user = str(parsed.get("username") if "username" in parsed else parsed.get("user", ""))
                cand_pass = str(parsed.get("password", ""))
                if "next" in parsed and parsed["next"] is not None:
                    posted_next = str(parsed["next"])
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid JSON login payload"})
                return
        else:
            try:
                form = parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
            except UnicodeDecodeError:
                self._send_json(400, {"ok": False, "error": "Invalid form encoding"})
                return
            cand_user = (form.get("username") or form.get("user") or [""])[0]
            cand_pass = (form.get("password") or [""])[0]
            posted_next = (form.get("next") or [None])[0]

        redirect_target = _sanitize_next_path(posted_next or next_param)
        if not self._verify_credentials(cand_user, cand_pass):
            if self._prefers_json():
                self._send_json(401, {"ok": False, "error": "Invalid username or password"})
            else:
                body = render_login_html(
                    self.config.title,
                    error_message="Invalid username or password.",
                    next_url=redirect_target,
                    username=cand_user or self.config.user,
                )
                self._send_bytes(
                    401,
                    body,
                    "text/html; charset=utf-8",
                    extra_headers=[("Content-Security-Policy", LOGIN_CSP)],
                )
            return

        token = self.portal.sessions.issue()
        set_cookie = self._cookie_header(token, max_age=self.config.session_ttl)
        if self._prefers_json():
            self._send_json(
                200,
                {"ok": True, "redirect": redirect_target},
                extra_headers=[("Set-Cookie", set_cookie)],
            )
        else:
            self._send_redirect(
                redirect_target,
                status=302,
                extra_headers=[("Set-Cookie", set_cookie)],
            )

    def _handle_logout(self, token: str | None) -> None:
        if self.command != "POST":
            self._send_json(
                405,
                {"ok": False, "error": "Method not allowed"},
                extra_headers=[("Allow", "POST")],
            )
            return
        if token:
            self.portal.sessions.revoke(token)
        clear_cookie = self._cookie_header("", max_age=0)
        if self._prefers_json() or not self._accepts_html():
            self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", clear_cookie)])
        else:
            self._send_redirect("/_portal/login", status=302, extra_headers=[("Set-Cookie", clear_cookie)])

    def _handle_portal_shell(self) -> None:
        if self.command not in ("GET", "HEAD"):
            self._send_json(405, {"ok": False, "error": "Method not allowed"}, extra_headers=[("Allow", "GET, HEAD")])
            return
        body = render_portal_shell_html(
            self.config.title,
            self.config.backend,
            has_files=self.config.upstream_files is not None,
        )
        self._send_bytes(
            200,
            body,
            "text/html; charset=utf-8",
            extra_headers=[("Content-Security-Policy", PORTAL_CSP)],
            send_body=self.command != "HEAD",
        )

    def _proxy_http(
        self,
        upstream: UpstreamTarget,
        ssl_ctx: ssl.SSLContext | None,
        upstream_path: str,
        query: str,
        *,
        is_files: bool,
    ) -> None:
        cl_values = self.headers.get_all("Content-Length") or []
        te_header = self.headers.get("Transfer-Encoding", "")
        if len(cl_values) > 1 or (cl_values and te_header):
            self._send_json(400, {"ok": False, "error": "Conflicting Content-Length / Transfer-Encoding headers"})
            return

        content_length: int | None = None
        is_chunked_req = False
        if cl_values:
            raw_cl = cl_values[0].strip()
            if not raw_cl.isdigit():
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length header"})
                return
            content_length = int(raw_cl)
        elif te_header:
            if "chunked" not in te_header.lower():
                self._send_json(501, {"ok": False, "error": "Unsupported Transfer-Encoding"})
                return
            is_chunked_req = True

        target = _join_upstream_target(upstream, upstream_path, query)
        fwd_headers = _build_forwarded_headers(
            self,
            upstream,
            self.config,
            is_websocket=False,
            forwarded_prefix=FILES_PREFIX if is_files else None,
        )

        if self.headers.get("Expect", "").lower().strip() == "100-continue":
            try:
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                self.wfile.flush()
            except OSError:
                return

        conn: HTTPConnection | None = None
        try:
            if upstream.scheme == "https":
                conn = HTTPSConnection(
                    upstream.hostname,
                    upstream.port,
                    timeout=UPSTREAM_TIMEOUT_SEC,
                    context=ssl_ctx,
                )
            else:
                conn = HTTPConnection(upstream.hostname, upstream.port, timeout=UPSTREAM_TIMEOUT_SEC)

            conn.putrequest(self.command, target, skip_host=True, skip_accept_encoding=True)
            for key, val in fwd_headers:
                conn.putheader(key, val)
            if content_length is not None:
                conn.putheader("Content-Length", str(content_length))
            elif is_chunked_req:
                conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()

            if content_length is not None and content_length > 0:
                remaining = content_length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, STREAM_CHUNK_SIZE))
                    if not chunk:
                        raise ConnectionError("Client closed connection mid-upload")
                    conn.send(chunk)
                    remaining -= len(chunk)
            elif is_chunked_req:
                while True:
                    line = self.rfile.readline(MAX_HEADER_BYTES)
                    if not line or not line.endswith(b"\n"):
                        raise ValueError("Malformed chunked request body")
                    size_part = line.split(b";", 1)[0].strip()
                    size = int(size_part, 16)
                    if size < 0:
                        raise ValueError("Negative chunk size")
                    if size == 0:
                        while True:
                            trailer = self.rfile.readline(MAX_HEADER_BYTES)
                            if not trailer:
                                raise ConnectionError("Truncated chunked trailer")
                            if trailer in (b"\r\n", b"\n"):
                                break
                        conn.send(b"0\r\n\r\n")
                        break
                    remaining = size
                    while remaining > 0:
                        piece = self.rfile.read(min(remaining, STREAM_CHUNK_SIZE))
                        if not piece:
                            raise ConnectionError("Truncated chunked upload")
                        conn.send(f"{len(piece):x}\r\n".encode("ascii"))
                        conn.send(piece)
                        conn.send(b"\r\n")
                        remaining -= len(piece)
                    crlf = self.rfile.readline(16)
                    if crlf not in (b"\r\n", b"\n"):
                        raise ValueError("Missing chunk terminator")

            resp = conn.getresponse()
            resp_hop = _connection_header_tokens(resp.headers.items())
            has_resp_cl = resp.headers.get("Content-Length") is not None
            body_allowed = (
                self.command != "HEAD"
                and resp.status not in (204, 304)
                and not (100 <= resp.status < 200)
            )
            use_chunked_resp = body_allowed and not has_resp_cl

            self.send_response_only(resp.status, resp.reason)
            for key, val in resp.headers.items():
                lk = key.lower()
                if lk in HOP_BY_HOP_HEADERS or lk in resp_hop:
                    continue
                if lk == "content-length" and not has_resp_cl:
                    continue
                if is_files and lk == "location":
                    val = _rewrite_files_location(val, upstream)
                self.send_header(key, val)
            if use_chunked_resp:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            if body_allowed:
                while True:
                    data = resp.read(STREAM_CHUNK_SIZE)
                    if not data:
                        break
                    if use_chunked_resp:
                        self.wfile.write(f"{len(data):x}\r\n".encode("ascii"))
                        self.wfile.write(data)
                        self.wfile.write(b"\r\n")
                    else:
                        self.wfile.write(data)
                if use_chunked_resp:
                    self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except TimeoutError:
            self._send_json(504, {"ok": False, "error": "Upstream timed out"})
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Malformed request body"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (OSError, HTTPException):
            try:
                self._send_json(502, {"ok": False, "error": "Upstream unavailable"})
            except OSError:
                self.close_connection = True
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def _proxy_websocket(
        self,
        upstream: UpstreamTarget,
        ssl_ctx: ssl.SSLContext | None,
        upstream_path: str,
        query: str,
    ) -> None:
        target = _join_upstream_target(upstream, upstream_path, query)
        fwd_headers = _build_forwarded_headers(
            self,
            upstream,
            self.config,
            is_websocket=True,
        )

        upstream_sock: socket.socket | None = None
        try:
            raw_sock = socket.create_connection((upstream.hostname, upstream.port), timeout=UPSTREAM_TIMEOUT_SEC)
            if ssl_ctx is not None:
                upstream_sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=upstream.hostname)
            else:
                upstream_sock = raw_sock
            upstream_sock.settimeout(UPSTREAM_TIMEOUT_SEC)

            req_lines = [f"{self.command} {target} HTTP/1.1"]
            for key, val in fwd_headers:
                if "\r" in key or "\n" in key or "\r" in val or "\n" in val:
                    raise ValueError("Invalid header line")
                req_lines.append(f"{key}: {val}")
            raw_req = ("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1")
            upstream_sock.sendall(raw_req)

            buf = bytearray()
            header_end = -1
            while header_end < 0:
                if len(buf) >= MAX_HEADER_BYTES:
                    self._send_json(502, {"ok": False, "error": "Upstream response headers too large"})
                    return
                chunk = upstream_sock.recv(4096)
                if not chunk:
                    self._send_json(502, {"ok": False, "error": "Upstream closed during WebSocket handshake"})
                    return
                buf.extend(chunk)
                header_end = buf.find(b"\r\n\r\n")

            head_bytes = bytes(buf[: header_end + 4])
            upstream_remainder = bytes(buf[header_end + 4 :])
            status_line = head_bytes.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            status_parts = status_line.split(" ", 2)
            status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 502

            if status_code != 101:
                self._relay_non_101_ws_response(head_bytes, upstream_remainder, upstream_sock)
                return

            client_sock = self.connection
            self.close_connection = True
            client_sock.sendall(head_bytes)
            if upstream_remainder:
                client_sock.sendall(upstream_remainder)

            upstream_sock.settimeout(None)
            client_sock.settimeout(None)
            self._tunnel_sockets(client_sock, upstream_sock)
        except TimeoutError:
            self._send_json(504, {"ok": False, "error": "Upstream WebSocket timed out"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (OSError, ValueError):
            try:
                self._send_json(502, {"ok": False, "error": "Upstream WebSocket unavailable"})
            except OSError:
                self.close_connection = True
        finally:
            if upstream_sock is not None:
                try:
                    upstream_sock.close()
                except OSError:
                    pass

    def _relay_non_101_ws_response(
        self,
        head_bytes: bytes,
        remainder: bytes,
        upstream_sock: socket.socket,
    ) -> None:
        lines = head_bytes[:-4].decode("latin-1", "replace").split("\r\n")
        status_parts = lines[0].split(" ", 2)
        status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 502
        reason = status_parts[2] if len(status_parts) >= 3 else ""
        self.send_response_only(status_code, reason)
        has_cl = False
        for header_line in lines[1:]:
            if ":" not in header_line:
                continue
            k, v = header_line.split(":", 1)
            lk = k.strip().lower()
            if lk in HOP_BY_HOP_HEADERS:
                continue
            if lk == "content-length":
                has_cl = True
            self.send_header(k.strip(), v.strip())
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if remainder:
            self.wfile.write(remainder)
        if not has_cl:
            while True:
                data = upstream_sock.recv(STREAM_CHUNK_SIZE)
                if not data:
                    break
                self.wfile.write(data)
        self.wfile.flush()

    def _tunnel_sockets(self, client_sock: socket.socket, upstream_sock: socket.socket) -> None:
        peer = {client_sock: upstream_sock, upstream_sock: client_sock}
        open_sides = {client_sock, upstream_sock}
        shutdown_event = self.portal.shutdown_event

        while open_sides and not shutdown_event.is_set():
            progressed = False
            for src in list(open_sides):
                if isinstance(src, ssl.SSLSocket) and src.pending() > 0:
                    if not self._forward_once(src, peer[src], open_sides):
                        return
                    progressed = True
            if progressed:
                continue

            try:
                readable, _, exceptional = select.select(list(open_sides), [], list(open_sides), 0.5)
            except (OSError, ValueError):
                return
            if exceptional:
                return
            for src in readable:
                if src not in open_sides:
                    continue
                if not self._forward_once(src, peer[src], open_sides):
                    return

    def _forward_once(
        self,
        src: socket.socket,
        dst: socket.socket,
        open_sides: set[socket.socket],
    ) -> bool:
        try:
            data = src.recv(STREAM_CHUNK_SIZE)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return True
        except OSError:
            return False
        if not data:
            open_sides.discard(src)
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                return False
            return bool(open_sides)
        try:
            dst.sendall(data)
        except OSError:
            return False
        return True

    def _dispatch(self) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path or "/"
        query = parsed.query

        # Public endpoints: ONLY GET/HEAD /_portal/healthz and GET/HEAD/POST /_portal/login.
        if raw_path == "/_portal/healthz":
            self._handle_healthz()
            return
        if raw_path == "/_portal/login":
            self._handle_login(query)
            return

        authenticated, token = self._is_authenticated()
        if not authenticated:
            self._reject_unauthenticated(raw_path)
            return

        if raw_path == "/_portal/logout":
            self._handle_logout(token)
            return
        if raw_path in ("/_portal", "/_portal/"):
            self._handle_portal_shell()
            return
        if raw_path.startswith("/_portal/"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        if raw_path == FILES_PREFIX or raw_path.startswith(f"{FILES_PREFIX}/"):
            if self.config.upstream_files is None:
                self._send_json(503, {"ok": False, "error": "File Bridge upstream is not configured"})
                return
            upstream_path = _strip_files_prefix(raw_path)
            self._proxy_http(
                self.config.upstream_files,
                self.portal.files_ssl_ctx,
                upstream_path,
                query,
                is_files=True,
            )
            return

        if self._is_websocket_upgrade():
            self._proxy_websocket(
                self.config.upstream_stream,
                self.portal.stream_ssl_ctx,
                raw_path,
                query,
            )
            return

        self._proxy_http(
            self.config.upstream_stream,
            self.portal.stream_ssl_ctx,
            raw_path,
            query,
            is_files=False,
        )

    def do_GET(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    def do_OPTIONS(self) -> None:
        self._dispatch()

    def do_PATCH(self) -> None:
        self._dispatch()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="web_portal_proxy.py",
        description="Single-port authenticated HTTP/WebSocket reverse proxy and Web Studio portal.",
    )
    parser.add_argument("--listen-host", default=DEFAULT_LISTEN_HOST, help="Bind address (default: 127.0.0.1).")
    parser.add_argument("--listen-port", type=int, default=DEFAULT_LISTEN_PORT, help="Bind port (default: 6900).")
    parser.add_argument("--upstream-stream-url", required=True, help="KasmVNC/Selkies upstream URL.")
    parser.add_argument("--upstream-files-url", default="", help="Optional File Bridge upstream URL.")
    parser.add_argument("--user", default=DEFAULT_USER, help="Auth username (default: rgbmocap).")
    parser.add_argument("--password-file", required=True, help="Path to 0600 password file.")
    parser.add_argument("--ssl-cert", default="", help="TLS certificate PEM path.")
    parser.add_argument("--ssl-key", default="", help="TLS private key PEM path.")
    parser.add_argument("--backend", choices=("kasmvnc", "selkies"), default=DEFAULT_BACKEND, help="Stream backend label.")
    parser.add_argument("--title", default=DEFAULT_TITLE, help="Portal page title.")
    return parser


def create_server(config: PortalConfig) -> PortalHTTPServer:
    """Create and configure a ``PortalHTTPServer`` (including optional TLS)."""
    server = PortalHTTPServer((config.listen_host, config.listen_port), config)
    if config.tls_enabled:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_ctx.load_cert_chain(certfile=config.ssl_cert, keyfile=config.ssl_key)
        server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    return server


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if not (1 <= args.listen_port <= 65535):
            raise ValueError(f"--listen-port must be between 1 and 65535, got {args.listen_port}")
        if bool(args.ssl_cert) != bool(args.ssl_key):
            raise ValueError("--ssl-cert and --ssl-key must be provided together")
        if args.ssl_cert and not Path(args.ssl_cert).is_file():
            raise ValueError(f"--ssl-cert not found: {args.ssl_cert}")
        if args.ssl_key and not Path(args.ssl_key).is_file():
            raise ValueError(f"--ssl-key not found: {args.ssl_key}")
        if not args.user:
            raise ValueError("--user must be non-empty")

        upstream_stream = parse_upstream_url(args.upstream_stream_url, "--upstream-stream-url")
        upstream_files = (
            parse_upstream_url(args.upstream_files_url, "--upstream-files-url")
            if args.upstream_files_url.strip()
            else None
        )
        password = read_password_file(args.password_file)

        config = PortalConfig(
            listen_host=args.listen_host,
            listen_port=args.listen_port,
            upstream_stream=upstream_stream,
            upstream_files=upstream_files,
            user=args.user,
            password=password,
            ssl_cert=args.ssl_cert,
            ssl_key=args.ssl_key,
            backend=args.backend,
            title=args.title,
        )
        server = create_server(config)
    except (ValueError, OSError, ssl.SSLError) as exc:
        print(f"web_portal_proxy: error: {exc}", file=sys.stderr)
        return 2

    def _request_shutdown(signum: int, _frame: object) -> None:
        server.shutdown_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _request_shutdown)
        except (OSError, ValueError):
            pass

    scheme = "https" if config.tls_enabled else "http"
    host = server.server_address[0]
    port = server.server_address[1]
    host_fmt = f"[{host}]" if ":" in host else host
    print(f"web_portal_proxy: listening on {scheme}://{host_fmt}:{port}/_portal/ (backend={config.backend})", flush=True)
    try:
        server.serve_forever()
    finally:
        server.shutdown_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
