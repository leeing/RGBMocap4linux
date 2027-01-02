#!/usr/bin/env bash
# RGB MoCap Web Desktop Launcher (KasmVNC / Selkies + Openbox + File Bridge)
# Provides an isolated browser-accessible X11 + OpenGL session with optional TLS and PulseAudio null sink.
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
ROOT="$(cd "$(dirname "$SCRIPT_PATH")/../.." && pwd)"
ORIG_ARGS=("$@")

WEB_DIR="${WEB_DIR:-$HOME/.rgbmocap-web}"
RGB_MOCAP_DATA="${RGB_MOCAP_DATA:-$ROOT}"
WEB_BACKEND="${WEB_BACKEND:-auto}"
WEB_USER="${WEB_USER:-rgbmocap}"
WEB_LOCALHOST="${WEB_LOCALHOST:-1}"
WEB_SSL="${WEB_SSL:-1}"
WEB_GL_DRIVER="${WEB_GL_DRIVER:-auto}"
WEB_AUTORESTART="${WEB_AUTORESTART:-on-crash}"
WEB_SINGLE_PORT="${WEB_SINGLE_PORT:-0}"
WEB_PORTAL_PORT="${WEB_PORTAL_PORT:-}"
WEB_SYNC_DRIVE_ROOT="${WEB_SYNC_DRIVE_ROOT:-}"
WEB_RCLONE_REMOTE="${WEB_RCLONE_REMOTE:-}"
KASMVNC_VERSION="${KASMVNC_VERSION:-1.5.2}"

WEB_DISPLAY=""
WEB_PORT=""
FILES_PORT=""
DISPLAY_SET=0
PORT_SET=0
FILES_PORT_SET=0
PORTAL_PORT_SET=0
BACKEND_FLAG_SET=0
[ -n "$WEB_PORTAL_PORT" ] && PORTAL_PORT_SET=1

WEB_GEOMETRY="1920x1080"
WEB_FPS="60"
ENABLE_FILES=1
ENABLE_AUDIO=1
ENABLE_HW3D=0
DRI_NODE="/dev/dri/renderD128"
SELKIES_MODE="websockets"
SELKIES_ENCODER="h264enc"
KASM_PUBLIC_IP="127.0.0.1"
LAUNCH_APP=1
DRY_RUN=0
FOREGROUND=0
INSTALL_YES=0

# Resolved runtime state
BACKEND=""
SELKIES_VARIANT=""
BACKEND_BIN=""
KASM_WWW_DIR=""
XVFB_BIN=""
BIND_ADDR="127.0.0.1"
STREAM_BIND_ADDR="127.0.0.1"
FILES_BIND_ADDR="127.0.0.1"
PORTAL_BIND_ADDR="127.0.0.1"
DISPLAY_NUM=""
KIOSK_SCHEME="https"
FILES_SCHEME="https"
PORTAL_SCHEME="https"
URL_HOST="127.0.0.1"
KIOSK_URL=""
FILES_URL=""
PORTAL_URL=""
UPSTREAM_STREAM_URL=""
UPSTREAM_FILES_URL=""
AUDIO_ACTIVE=0
PA_SOCK=""

PASSWD_FILE=""
KASMVNC_PASSWD_FILE=""
TLS_DIR=""
TLS_CERT=""
TLS_KEY=""
DISPLAY_PID_FILE=""
STREAM_PID_FILE=""
SUP_PID_FILE=""
AUDIO_PID_FILE=""
FILES_PID_FILE=""
PORTAL_PID_FILE=""
SESSION_ENV_FILE=""
DISPLAY_LOG=""
STREAM_LOG=""
SESSION_LOG=""
APP_LOG=""
AUDIO_LOG=""
FILES_LOG=""
PORTAL_LOG=""
OB_RC=""
OB_MENU=""
PA_DIR=""

usage() {
    cat <<'EOF'
Usage: ./scripts/web/rgbmocap-web.sh [start|stop|restart|status|passwd|doctor|install-deps] [options] [-- <rgbmocap.sh args>]

Subcommands:
  start         Start web desktop backend, Openbox, optional File Bridge, optional Portal, and RGB MoCap (default)
  stop          Stop the web desktop session and all recorded child processes cleanly
  restart       Stop and start the web desktop session
  status        Show live components, listening sockets, OpenGL info, windows, and URLs
  passwd        Set or update the web password (uses WEB_PASSWORD env or prompts on TTY)
  doctor        Inspect required/optional host tools, backends, GPU rendering profile, disk headroom, and hints
  install-deps  Install missing Ubuntu/Debian kiosk packages, KasmVNC .deb, and/or Selkies

Options:
  --backend NAME         auto (default: KasmVNC -> selkies -> selkies-gstreamer) | kasmvnc | selkies | both (install-deps)
  --localhost            Bind web, file bridge, or portal strictly to 127.0.0.1 (default)
  --listen-all           Bind external listener (or portal in --single-port mode) to 0.0.0.0 (password protected)
  --single-port          Run unified authenticated portal proxy on one port (upstreams forced to 127.0.0.1)
  --portal-port PORT     Portal listen port when --single-port is enabled (default: 6900 for kasmvnc, 8079 for selkies)
  --foreground           Keep start in the foreground with SIGINT/SIGTERM cleanup (for containers / PID 1)
  --display :N           X11 display number (default: :2 for kasmvnc, :3 for selkies)
  --port PORT            Web UI / stream port (default: 6901 for kasmvnc, 8080 for selkies)
  --files-port PORT      File Bridge port (default: WEB_PORT + 1)
  --no-files             Disable the HTTP/HTTPS File Bridge
  --sync-drive-root PATH Optional Google Drive sync root forwarded to File Bridge
  --rclone-remote REMOTE Optional rclone remote destination forwarded to File Bridge
  --geometry WxH         Desktop resolution (default: 1920x1080)
  --fps N                Target frame rate, 1-240 (default: 60)
  --http                 Disable TLS (serve plain HTTP)
  --ssl                  Enable HTTPS with auto-generated self-signed cert (default)
  --hw3d                 Opt-in KasmVNC DRI3 hardware 3D rendering (default: off)
  --dri-node PATH        DRI render node for KasmVNC --hw3d (default: /dev/dri/renderD128)
  --webrtc               Use --mode=webrtc for modern Selkies (default: websockets)
  --encoder ENC          Selkies video encoder (default: h264enc)
  --kasm-public-ip IP    Override KasmVNC -PublicIP (default: 127.0.0.1)
  --kasmvnc-version VER  KasmVNC GitHub Release version for install-deps (default: 1.5.2)
  --yes, -y              Skip confirmation prompt in install-deps
  --no-audio             Disable isolated PulseAudio null sink
  --no-app               Start desktop session without auto-launching ./scripts/run/rgbmocap.sh
  --user NAME            Basic/KasmVNC username (default: rgbmocap)
  --dry-run              Validate config and print planned commands/URLs without making changes
  -h, --help             Show this help message

Environment overrides:
  WEB_DIR, RGB_MOCAP_DATA, WEB_BACKEND, WEB_USER, WEB_PASSWORD,
  WEB_LOCALHOST (1|0|auto), WEB_SSL (1|0), WEB_SINGLE_PORT (0|1), WEB_PORTAL_PORT,
  WEB_SYNC_DRIVE_ROOT, WEB_RCLONE_REMOTE, WEB_GL_DRIVER (auto|d3d12|llvmpipe|system),
  WEB_AUTORESTART (on-crash|always|never), KASMVNC_VERSION, KASMVNC_XVNC,
  KASMVNC_PASSWD_BIN, KASMVNC_WWW_DIR, KASMVNC_SKIP_VERSION_CHECK, SELKIES_BIN,
  SELKIES_GSTREAMER_BIN
EOF
}

require_arg() {
    local flag="$1"
    local count="$2"
    if [ "$count" -lt 2 ]; then
        echo "[rgbmocap-web] Error: $flag requires a value." >&2
        exit 2
    fi
}

is_uint_in_range() {
    local val="$1"
    local min="$2"
    local max="$3"
    [[ "$val" =~ ^[0-9]+$ ]] && [ "$val" -ge "$min" ] && [ "$val" -le "$max" ]
}

normalize_bool() {
    local name="$1"
    local raw="$2"
    case "${raw,,}" in
        1|yes|true|on)  echo "1" ;;
        0|no|false|off) echo "0" ;;
        *)
            echo "[rgbmocap-web] Invalid ${name}='${raw}' (expected 1 or 0)." >&2
            exit 2
            ;;
    esac
}

SUBCOMMAND="start"
if [ $# -gt 0 ]; then
    case "$1" in
        start|stop|restart|status|passwd|doctor|install-deps)
            SUBCOMMAND="$1"
            shift
            ;;
        -h|--help|help)
            usage
            exit 0
            ;;
    esac
fi

APP_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --backend)
            require_arg "$1" "$#"
            WEB_BACKEND="${2,,}"
            BACKEND_FLAG_SET=1
            shift 2
            ;;
        --localhost)
            WEB_LOCALHOST="1"
            shift
            ;;
        --listen-all)
            WEB_LOCALHOST="0"
            shift
            ;;
        --single-port)
            WEB_SINGLE_PORT="1"
            shift
            ;;
        --portal-port)
            require_arg "$1" "$#"
            WEB_PORTAL_PORT="$2"
            PORTAL_PORT_SET=1
            shift 2
            ;;
        --foreground)
            FOREGROUND=1
            shift
            ;;
        --display)
            require_arg "$1" "$#"
            WEB_DISPLAY="$2"
            DISPLAY_SET=1
            shift 2
            ;;
        --port)
            require_arg "$1" "$#"
            WEB_PORT="$2"
            PORT_SET=1
            shift 2
            ;;
        --files-port)
            require_arg "$1" "$#"
            FILES_PORT="$2"
            FILES_PORT_SET=1
            shift 2
            ;;
        --no-files)
            ENABLE_FILES=0
            shift
            ;;
        --sync-drive-root)
            require_arg "$1" "$#"
            WEB_SYNC_DRIVE_ROOT="$2"
            shift 2
            ;;
        --rclone-remote)
            require_arg "$1" "$#"
            WEB_RCLONE_REMOTE="$2"
            shift 2
            ;;
        --geometry)
            require_arg "$1" "$#"
            WEB_GEOMETRY="$2"
            shift 2
            ;;
        --fps)
            require_arg "$1" "$#"
            WEB_FPS="$2"
            shift 2
            ;;
        --http)
            WEB_SSL="0"
            shift
            ;;
        --ssl)
            WEB_SSL="1"
            shift
            ;;
        --hw3d)
            ENABLE_HW3D=1
            shift
            ;;
        --dri-node)
            require_arg "$1" "$#"
            DRI_NODE="$2"
            shift 2
            ;;
        --webrtc)
            SELKIES_MODE="webrtc"
            shift
            ;;
        --encoder)
            require_arg "$1" "$#"
            SELKIES_ENCODER="$2"
            shift 2
            ;;
        --kasm-public-ip)
            require_arg "$1" "$#"
            KASM_PUBLIC_IP="$2"
            shift 2
            ;;
        --kasmvnc-version)
            require_arg "$1" "$#"
            KASMVNC_VERSION="$2"
            shift 2
            ;;
        --yes|-y)
            INSTALL_YES=1
            shift
            ;;
        --no-audio)
            ENABLE_AUDIO=0
            shift
            ;;
        --no-app)
            LAUNCH_APP=0
            shift
            ;;
        --user)
            require_arg "$1" "$#"
            WEB_USER="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            APP_ARGS+=("$@")
            break
            ;;
        *)
            echo "[rgbmocap-web] Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

WEB_BACKEND="${WEB_BACKEND,,}"
if [ "$SUBCOMMAND" = "install-deps" ]; then
    if [ "$BACKEND_FLAG_SET" -eq 0 ] && [ "$WEB_BACKEND" = "auto" ]; then
        WEB_BACKEND="kasmvnc"
    fi
    case "$WEB_BACKEND" in
        kasmvnc|selkies|both) ;;
        *)
            echo "[rgbmocap-web] Invalid --backend '$WEB_BACKEND' for install-deps (expected kasmvnc, selkies, or both)." >&2
            exit 2
            ;;
    esac
    KASMVNC_VERSION="${KASMVNC_VERSION#v}"
    if ! [[ "$KASMVNC_VERSION" =~ ^[0-9A-Za-z._+-]+$ ]]; then
        echo "[rgbmocap-web] Invalid --kasmvnc-version '$KASMVNC_VERSION'." >&2
        exit 2
    fi
else
    case "$WEB_BACKEND" in
        auto|kasmvnc|selkies) ;;
        *)
            echo "[rgbmocap-web] Invalid --backend '$WEB_BACKEND' (expected auto, kasmvnc, or selkies)." >&2
            exit 2
            ;;
    esac
fi

WEB_SSL="$(normalize_bool WEB_SSL "$WEB_SSL")"
WEB_SINGLE_PORT="$(normalize_bool WEB_SINGLE_PORT "$WEB_SINGLE_PORT")"

if ! [[ "$WEB_GEOMETRY" =~ ^[0-9]+x[0-9]+$ ]]; then
    echo "[rgbmocap-web] Invalid --geometry '$WEB_GEOMETRY' (expected WxH, e.g. 1920x1080)." >&2
    exit 2
fi

if ! is_uint_in_range "$WEB_FPS" 1 240; then
    echo "[rgbmocap-web] Invalid --fps '$WEB_FPS' (expected integer 1..240)." >&2
    exit 2
fi

if ! [[ "$WEB_USER" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "[rgbmocap-web] Invalid --user '$WEB_USER' (use alphanumeric, '.', '_', or '-')." >&2
    exit 2
fi

if [ -z "$SELKIES_ENCODER" ]; then
    echo "[rgbmocap-web] Invalid --encoder: value must be non-empty." >&2
    exit 2
fi

if [ -z "$KASM_PUBLIC_IP" ]; then
    echo "[rgbmocap-web] Invalid --kasm-public-ip: value must be non-empty." >&2
    exit 2
fi

if [ "$ENABLE_HW3D" -eq 1 ] && [ -z "$DRI_NODE" ]; then
    echo "[rgbmocap-web] Invalid --dri-node: value must be non-empty when --hw3d is set." >&2
    exit 2
fi

case "${WEB_AUTORESTART,,}" in
    on-crash|always|never) WEB_AUTORESTART="${WEB_AUTORESTART,,}" ;;
    *)
        echo "[rgbmocap-web] Invalid WEB_AUTORESTART='$WEB_AUTORESTART' (use on-crash, always, or never)." >&2
        exit 2
        ;;
esac

if [ "$DISPLAY_SET" -eq 1 ]; then
    case "$WEB_DISPLAY" in
        :[0-9]*)
            DISPLAY_NUM="${WEB_DISPLAY#:}"
            [[ "$DISPLAY_NUM" =~ ^[0-9]+$ ]] || {
                echo "[rgbmocap-web] Invalid --display '$WEB_DISPLAY' (expected e.g. :2)." >&2
                exit 2
            }
            ;;
        [0-9]*)
            [[ "$WEB_DISPLAY" =~ ^[0-9]+$ ]] || {
                echo "[rgbmocap-web] Invalid --display '$WEB_DISPLAY' (expected e.g. :2)." >&2
                exit 2
            }
            DISPLAY_NUM="$WEB_DISPLAY"
            WEB_DISPLAY=":$DISPLAY_NUM"
            ;;
        *)
            echo "[rgbmocap-web] Invalid --display '$WEB_DISPLAY' (expected e.g. :2)." >&2
            exit 2
            ;;
    esac
fi

if [ "$PORT_SET" -eq 1 ] && ! is_uint_in_range "$WEB_PORT" 1 65535; then
    echo "[rgbmocap-web] Invalid --port '$WEB_PORT' (expected 1..65535)." >&2
    exit 2
fi

if [ "$FILES_PORT_SET" -eq 1 ] && ! is_uint_in_range "$FILES_PORT" 1 65535; then
    echo "[rgbmocap-web] Invalid --files-port '$FILES_PORT' (expected 1..65535)." >&2
    exit 2
fi

if [ "$PORTAL_PORT_SET" -eq 1 ] && ! is_uint_in_range "$WEB_PORTAL_PORT" 1 65535; then
    echo "[rgbmocap-web] Invalid --portal-port '$WEB_PORTAL_PORT' (expected 1..65535)." >&2
    exit 2
fi

PASSWD_FILE="$WEB_DIR/password"
KASMVNC_PASSWD_FILE="$WEB_DIR/kasmpasswd"
TLS_DIR="$WEB_DIR/tls"
TLS_CERT="$TLS_DIR/cert.pem"
TLS_KEY="$TLS_DIR/key.pem"

set_display_paths() {
    local dnum="$1"
    DISPLAY_PID_FILE="$WEB_DIR/rgbmocap-web-display-${dnum}.pid"
    STREAM_PID_FILE="$WEB_DIR/rgbmocap-web-stream-${dnum}.pid"
    SUP_PID_FILE="$WEB_DIR/rgbmocap-web-supervisor-${dnum}.pid"
    AUDIO_PID_FILE="$WEB_DIR/rgbmocap-web-audio-${dnum}.pid"
    FILES_PID_FILE="$WEB_DIR/rgbmocap-web-files-${dnum}.pid"
    PORTAL_PID_FILE="$WEB_DIR/rgbmocap-web-portal-${dnum}.pid"
    SESSION_ENV_FILE="$WEB_DIR/session-${dnum}.env"
    DISPLAY_LOG="$WEB_DIR/rgbmocap-web-display-${dnum}.log"
    STREAM_LOG="$WEB_DIR/rgbmocap-web-stream-${dnum}.log"
    SESSION_LOG="$WEB_DIR/rgbmocap-web-session-${dnum}.log"
    APP_LOG="$WEB_DIR/rgbmocap-web-app-${dnum}.log"
    AUDIO_LOG="$WEB_DIR/rgbmocap-web-audio-${dnum}.log"
    FILES_LOG="$WEB_DIR/rgbmocap-web-files-${dnum}.log"
    PORTAL_LOG="$WEB_DIR/rgbmocap-web-portal-${dnum}.log"
    OB_RC="$WEB_DIR/rgbmocap-openbox-rc-${dnum}.xml"
    OB_MENU="$WEB_DIR/rgbmocap-openbox-menu-${dnum}.xml"
    PA_DIR="$WEB_DIR/pulse-${dnum}"
    PA_SOCK="$PA_DIR/native"
}

ensure_web_dir() {
    mkdir -p "$WEB_DIR"
    chmod 700 "$WEB_DIR"
}

has_public_ipv4() {
    if ! command -v ip >/dev/null 2>&1; then
        return 1
    fi
    local cidr addr
    while read -r cidr; do
        addr="${cidr%/*}"
        [ -z "$addr" ] && continue
        case "$addr" in
            127.*|10.*|192.168.*|169.254.*) continue ;;
            172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) continue ;;
            100.6[4-9].*|100.[7-9][0-9].*|100.1[0-1][0-9].*|100.12[0-7].*) continue ;; # RFC6598 Tailscale / CGNAT
            *) return 0 ;;
        esac
    done < <(ip -4 -o addr show up scope global 2>/dev/null | awk '{print $4}' || true)
    return 1
}

resolve_localhost_flag() {
    case "${WEB_LOCALHOST,,}" in
        1|yes|true|on)
            echo "1"
            ;;
        0|no|false|off)
            echo "0"
            ;;
        auto|"")
            if has_public_ipv4; then
                echo "1"
            else
                echo "0"
            fi
            ;;
        *)
            echo "[rgbmocap-web] Invalid WEB_LOCALHOST='$WEB_LOCALHOST' (use auto, 1, or 0)." >&2
            exit 2
            ;;
    esac
}

detect_ips() {
    TS_IP=""
    LAN_IP=""
    ALL_IPS=()
    local ip_addr
    if command -v tailscale >/dev/null 2>&1; then
        TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
    fi
    if [ -z "$TS_IP" ] && command -v ip >/dev/null 2>&1; then
        TS_IP="$(ip -4 -o addr show dev tailscale0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n 1 || true)"
    fi
    if command -v ip >/dev/null 2>&1; then
        LAN_IP="$(ip -4 -o addr show dev eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n 1 || true)"
        if [ -z "$LAN_IP" ]; then
            LAN_IP="$(ip -4 -o addr show up scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -v '^100\.' | head -n 1 || true)"
        fi
        while read -r ip_addr; do
            [ -z "$ip_addr" ] && continue
            [[ "$ip_addr" =~ ^[0-9.]+$ ]] || continue
            ALL_IPS+=("$ip_addr")
        done < <(ip -4 -o addr show up scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 || true)
    fi
    if [ -n "$TS_IP" ] && [[ "$TS_IP" =~ ^[0-9.]+$ ]]; then
        local seen=0 existing
        for existing in "${ALL_IPS[@]+"${ALL_IPS[@]}"}"; do
            if [ "$existing" = "$TS_IP" ]; then
                seen=1
                break
            fi
        done
        if [ "$seen" -eq 0 ]; then
            ALL_IPS+=("$TS_IP")
        fi
    fi
}

prepare_gl_env() {
    if [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
        case ":${LD_LIBRARY_PATH:-}:" in
            *":/usr/lib/wsl/lib:"*) ;;
            *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
        esac
    fi
    case "${WEB_GL_DRIVER,,}" in
        auto|"")
            if [ -e /dev/dxg ] && [ -f /usr/lib/wsl/lib/libd3d12.so ]; then
                export GALLIUM_DRIVER=d3d12
            fi
            ;;
        d3d12)
            export GALLIUM_DRIVER=d3d12
            ;;
        llvmpipe|swrast)
            export LIBGL_ALWAYS_SOFTWARE=1
            export GALLIUM_DRIVER=llvmpipe
            ;;
        system|native)
            ;;
        *)
            export GALLIUM_DRIVER="$WEB_GL_DRIVER"
            ;;
    esac
}

pid_alive() {
    local pid_file="$1"
    if [ -f "$pid_file" ]; then
        local pid
        pid="$(cat "$pid_file" 2>/dev/null || true)"
        if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
    fi
    return 1
}

resolve_exec_bin() {
    local spec="$1"
    if [ -z "$spec" ]; then
        return 1
    fi
    if [[ "$spec" == */* ]]; then
        [ -x "$spec" ] && [ ! -d "$spec" ] && { echo "$spec"; return 0; }
        return 1
    fi
    local found
    found="$(command -v "$spec" 2>/dev/null || true)"
    [ -n "$found" ] && { echo "$found"; return 0; }
    return 1
}

detect_kasmvnc() {
    local xvnc=""
    if [ -n "${KASMVNC_XVNC:-}" ]; then
        xvnc="$(resolve_exec_bin "$KASMVNC_XVNC" || true)"
    else
        xvnc="$(command -v Xvnc 2>/dev/null || true)"
    fi
    [ -n "$xvnc" ] || return 1

    if [ "${KASMVNC_SKIP_VERSION_CHECK:-0}" != "1" ]; then
        local ver_out=""
        ver_out="$("$xvnc" -version 2>&1 || true)"
        printf '%s\n' "$ver_out" | grep -qi kasmvnc || return 1
    fi

    BACKEND="kasmvnc"
    SELKIES_VARIANT=""
    BACKEND_BIN="$xvnc"
    KASM_WWW_DIR="${KASMVNC_WWW_DIR:-/usr/share/kasmvnc/www}"
    return 0
}

detect_selkies() {
    local sbin=""
    if [ -n "${SELKIES_BIN:-}" ]; then
        sbin="$(resolve_exec_bin "$SELKIES_BIN" || true)"
    else
        sbin="$(command -v selkies 2>/dev/null || true)"
    fi
    if [ -n "$sbin" ]; then
        BACKEND="selkies"
        SELKIES_VARIANT="modern"
        BACKEND_BIN="$sbin"
        return 0
    fi

    local gsbin=""
    if [ -n "${SELKIES_GSTREAMER_BIN:-}" ]; then
        gsbin="$(resolve_exec_bin "$SELKIES_GSTREAMER_BIN" || true)"
    else
        gsbin="$(command -v selkies-gstreamer 2>/dev/null || true)"
    fi
    if [ -n "$gsbin" ]; then
        BACKEND="selkies"
        SELKIES_VARIANT="gstreamer"
        BACKEND_BIN="$gsbin"
        return 0
    fi

    return 1
}

detect_kasmvnc_passwd_bin() {
    local cand=""
    if [ -n "${KASMVNC_PASSWD_BIN:-}" ]; then
        cand="$(resolve_exec_bin "$KASMVNC_PASSWD_BIN" || true)"
        [ -n "$cand" ] && { echo "$cand"; return 0; }
        return 1
    fi
    cand="$(command -v kasmvncpasswd 2>/dev/null || true)"
    if [ -n "$cand" ]; then
        echo "$cand"
        return 0
    fi
    cand="$(command -v vncpasswd 2>/dev/null || true)"
    if [ -n "$cand" ]; then
        # Only accept vncpasswd if it supports KasmVNC's -u flag (reject TigerVNC vncpasswd).
        local help_out=""
        help_out="$("$cand" -h 2>&1 || true)"
        if printf '%s\n' "$help_out" | grep -qE '(^|[[:space:]])-u([[:space:],]|$)|kasmvnc'; then
            echo "$cand"
            return 0
        fi
    fi
    return 1
}

resolve_backend() {
    BACKEND=""
    SELKIES_VARIANT=""
    BACKEND_BIN=""
    KASM_WWW_DIR=""
    case "$WEB_BACKEND" in
        kasmvnc)
            if ! detect_kasmvnc; then
                echo "[rgbmocap-web] Error: KasmVNC 'Xvnc' not found (or not KasmVNC). Run './scripts/web/rgbmocap-web.sh doctor' for install hints." >&2
                exit 1
            fi
            ;;
        selkies)
            if ! detect_selkies; then
                echo "[rgbmocap-web] Error: Neither 'selkies' nor 'selkies-gstreamer' found. Run './scripts/web/rgbmocap-web.sh doctor' for install hints." >&2
                exit 1
            fi
            ;;
        auto)
            if ! detect_kasmvnc && ! detect_selkies; then
                echo "[rgbmocap-web] Error: No web desktop backend found (checked KasmVNC Xvnc, selkies, selkies-gstreamer)." >&2
                echo "[rgbmocap-web] Run './scripts/web/rgbmocap-web.sh doctor' for installation instructions." >&2
                exit 1
            fi
            ;;
    esac
}

apply_backend_defaults() {
    if [ "$DISPLAY_SET" -eq 0 ]; then
        if [ "$BACKEND" = "kasmvnc" ]; then
            WEB_DISPLAY=":2"
            DISPLAY_NUM="2"
        else
            WEB_DISPLAY=":3"
            DISPLAY_NUM="3"
        fi
    fi
    if [ "$PORT_SET" -eq 0 ]; then
        if [ "$BACKEND" = "kasmvnc" ]; then
            WEB_PORT="6901"
        else
            WEB_PORT="8080"
        fi
    fi
    if [ "$FILES_PORT_SET" -eq 0 ]; then
        FILES_PORT="$((WEB_PORT + 1))"
    fi
    if [ "$ENABLE_FILES" -eq 1 ]; then
        if ! is_uint_in_range "$FILES_PORT" 1 65535; then
            echo "[rgbmocap-web] Invalid derived files port '$FILES_PORT' (use --files-port 1..65535)." >&2
            exit 2
        fi
        if [ "$FILES_PORT" -eq "$WEB_PORT" ]; then
            echo "[rgbmocap-web] Error: --port and --files-port must differ (both are ${WEB_PORT})." >&2
            exit 2
        fi
    fi
    if [ "$PORTAL_PORT_SET" -eq 0 ]; then
        if [ "$BACKEND" = "kasmvnc" ]; then
            WEB_PORTAL_PORT="6900"
        else
            WEB_PORTAL_PORT="8079"
        fi
    fi
    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        if ! is_uint_in_range "$WEB_PORTAL_PORT" 1 65535; then
            echo "[rgbmocap-web] Invalid portal port '$WEB_PORTAL_PORT' (use --portal-port 1..65535)." >&2
            exit 2
        fi
        if [ "$WEB_PORTAL_PORT" -eq "$WEB_PORT" ]; then
            echo "[rgbmocap-web] Error: --portal-port and --port must differ (both are ${WEB_PORTAL_PORT})." >&2
            exit 2
        fi
        if [ "$ENABLE_FILES" -eq 1 ] && [ "$WEB_PORTAL_PORT" -eq "$FILES_PORT" ]; then
            echo "[rgbmocap-web] Error: --portal-port and --files-port must differ (both are ${WEB_PORTAL_PORT})." >&2
            exit 2
        fi
    fi
    set_display_paths "$DISPLAY_NUM"
}

compute_urls() {
    detect_ips
    local localhost_num
    localhost_num="$(resolve_localhost_flag)"
    if [ "$localhost_num" = "1" ]; then
        BIND_ADDR="127.0.0.1"
        URL_HOST="127.0.0.1"
    else
        BIND_ADDR="0.0.0.0"
        URL_HOST="${TS_IP:-${LAN_IP:-127.0.0.1}}"
    fi

    if [ "$WEB_SSL" -eq 1 ]; then
        FILES_SCHEME="https"
        PORTAL_SCHEME="https"
        if [ "$BACKEND" = "selkies" ] && [ "$SELKIES_VARIANT" = "gstreamer" ]; then
            KIOSK_SCHEME="http"
        else
            KIOSK_SCHEME="https"
        fi
    else
        FILES_SCHEME="http"
        PORTAL_SCHEME="http"
        KIOSK_SCHEME="http"
    fi

    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        STREAM_BIND_ADDR="127.0.0.1"
        FILES_BIND_ADDR="127.0.0.1"
        PORTAL_BIND_ADDR="$BIND_ADDR"
        UPSTREAM_STREAM_URL="${KIOSK_SCHEME}://127.0.0.1:${WEB_PORT}/"
        UPSTREAM_FILES_URL="${FILES_SCHEME}://127.0.0.1:${FILES_PORT}/"
        PORTAL_URL="${PORTAL_SCHEME}://${URL_HOST}:${WEB_PORTAL_PORT}/_portal/"
        KIOSK_URL="$PORTAL_URL"
        FILES_URL="${PORTAL_SCHEME}://${URL_HOST}:${WEB_PORTAL_PORT}/_files/"
    else
        STREAM_BIND_ADDR="$BIND_ADDR"
        FILES_BIND_ADDR="$BIND_ADDR"
        PORTAL_BIND_ADDR=""
        UPSTREAM_STREAM_URL=""
        UPSTREAM_FILES_URL=""
        PORTAL_URL=""
        KIOSK_URL="${KIOSK_SCHEME}://${URL_HOST}:${WEB_PORT}/"
        FILES_URL="${FILES_SCHEME}://${URL_HOST}:${FILES_PORT}/"
    fi
}

generate_password() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -B -c 'import secrets, string; alpha = string.ascii_letters + string.digits; print("".join(secrets.choice(alpha) for _ in range(16)))'
    else
        tr -dc 'A-Za-z0-9' </dev/urandom | head -c 16
    fi
}

read_password_file() {
    local line=""
    if [ ! -f "$PASSWD_FILE" ]; then
        return 1
    fi
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        if [ -n "$line" ]; then
            printf '%s' "$line"
            return 0
        fi
    done < "$PASSWD_FILE"
    return 1
}

write_password_file() {
    local pass="$1"
    local tmp_pass="${PASSWD_FILE}.tmp.$$"
    (
        umask 077
        printf '%s\n' "$pass" > "$tmp_pass"
    )
    chmod 600 "$tmp_pass"
    mv -f "$tmp_pass" "$PASSWD_FILE"
}

sync_kasmpasswd() {
    local pass="$1"
    local required="${2:-0}"
    local passwd_bin=""
    passwd_bin="$(detect_kasmvnc_passwd_bin || true)"
    if [ -z "$passwd_bin" ]; then
        if [ "$required" -eq 1 ]; then
            echo "[rgbmocap-web] Error: KasmVNC password tool not found (install kasmvncpasswd or set KASMVNC_PASSWD_BIN)." >&2
            exit 1
        fi
        return 1
    fi

    local tmp_kasm="${KASMVNC_PASSWD_FILE}.tmp.$$"
    rm -f "$tmp_kasm"
    if ! printf '%s\n%s\n' "$pass" "$pass" | "$passwd_bin" -u "$WEB_USER" -w "$tmp_kasm" >/dev/null 2>&1; then
        rm -f "$tmp_kasm"
        echo "[rgbmocap-web] Error: Failed to write KasmVNC password file using $passwd_bin." >&2
        exit 1
    fi
    if [ ! -s "$tmp_kasm" ]; then
        rm -f "$tmp_kasm"
        echo "[rgbmocap-web] Error: $passwd_bin exited 0 but produced an empty file." >&2
        exit 1
    fi
    chmod 600 "$tmp_kasm"
    mv -f "$tmp_kasm" "$KASMVNC_PASSWD_FILE"
    return 0
}

validate_password() {
    local pass="$1"
    if [[ "$pass" == *$'\n'* ]] || [[ "$pass" == *$'\r'* ]]; then
        echo "[rgbmocap-web] Error: Password must not contain newline characters." >&2
        exit 1
    fi
    if [ "${#pass}" -lt 6 ]; then
        echo "[rgbmocap-web] Error: Password must be at least 6 characters (KasmVNC requirement)." >&2
        exit 1
    fi
}

ensure_password() {
    local force_update="${1:-0}"
    local need_kasm="${2:-0}"
    ensure_web_dir

    local active_pass=""
    if [ -n "${WEB_PASSWORD:-}" ]; then
        validate_password "$WEB_PASSWORD"
        active_pass="$WEB_PASSWORD"
        write_password_file "$active_pass"
        if [ "$need_kasm" -eq 1 ]; then
            sync_kasmpasswd "$active_pass" 1
        elif sync_kasmpasswd "$active_pass" 0; then
            [ "$force_update" -eq 1 ] && echo "[rgbmocap-web] Synced KasmVNC password file: $KASMVNC_PASSWD_FILE"
        elif [ "$force_update" -eq 1 ]; then
            echo "[rgbmocap-web] Note: No KasmVNC password tool found; skipped $KASMVNC_PASSWD_FILE sync."
        fi
        if [ "$force_update" -eq 1 ]; then
            echo "[rgbmocap-web] Updated web password in $PASSWD_FILE from WEB_PASSWORD."
        fi
        return 0
    fi

    if [ "$force_update" -eq 1 ]; then
        if [ -t 0 ]; then
            local p1="" p2=""
            read -rs -p "New web password (min 6 chars): " p1
            echo ""
            read -rs -p "Confirm web password: " p2
            echo ""
            if [ "$p1" != "$p2" ]; then
                echo "[rgbmocap-web] Error: Passwords do not match." >&2
                exit 1
            fi
            validate_password "$p1"
            write_password_file "$p1"
            if sync_kasmpasswd "$p1" 0; then
                echo "[rgbmocap-web] Synced KasmVNC password file: $KASMVNC_PASSWD_FILE"
            else
                echo "[rgbmocap-web] Note: No KasmVNC password tool found; skipped $KASMVNC_PASSWD_FILE sync."
            fi
            echo "[rgbmocap-web] Updated web password in $PASSWD_FILE."
            return 0
        else
            echo "[rgbmocap-web] Non-interactive shell: pass WEB_PASSWORD='<password>' ./scripts/web/rgbmocap-web.sh passwd" >&2
            exit 1
        fi
    fi

    if [ ! -s "$PASSWD_FILE" ]; then
        active_pass="$(generate_password)"
        write_password_file "$active_pass"
        echo "[rgbmocap-web] Initialized one-time web password ('$active_pass') for user '${WEB_USER}' in $PASSWD_FILE"
        echo "[rgbmocap-web] Change it anytime with: ./scripts/web/rgbmocap-web.sh passwd"
    else
        chmod 600 "$PASSWD_FILE"
        active_pass="$(read_password_file || true)"
        if [ -z "$active_pass" ]; then
            echo "[rgbmocap-web] Error: Password file $PASSWD_FILE is empty. Reset via ./scripts/web/rgbmocap-web.sh passwd." >&2
            exit 1
        fi
        validate_password "$active_pass"
    fi

    if [ "$need_kasm" -eq 1 ]; then
        sync_kasmpasswd "$active_pass" 1
    fi
}

ensure_tls_cert() {
    if [ "$WEB_SSL" -ne 1 ]; then
        return 0
    fi
    if [ -s "$TLS_CERT" ] && [ -s "$TLS_KEY" ]; then
        chmod 600 "$TLS_KEY"
        return 0
    fi
    if ! command -v openssl >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: 'openssl' not found (required for HTTPS). Install openssl or pass --http." >&2
        exit 1
    fi

    mkdir -p "$TLS_DIR"
    chmod 700 "$TLS_DIR"

    local san="DNS:localhost,IP:127.0.0.1"
    local ip_addr
    for ip_addr in "${ALL_IPS[@]+"${ALL_IPS[@]}"}"; do
        if [ "$ip_addr" != "127.0.0.1" ]; then
            san="${san},IP:${ip_addr}"
        fi
    done

    local tmp_cert="${TLS_CERT}.tmp.$$"
    local tmp_key="${TLS_KEY}.tmp.$$"
    rm -f "$tmp_cert" "$tmp_key"
    if ! openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$tmp_key" \
        -out "$tmp_cert" \
        -days 365 \
        -subj "/CN=rgbmocap-web" \
        -addext "subjectAltName=${san}" >/dev/null 2>&1; then
        rm -f "$tmp_cert" "$tmp_key"
        echo "[rgbmocap-web] Error: Failed to generate self-signed TLS certificate via openssl." >&2
        exit 1
    fi
    chmod 600 "$tmp_key"
    chmod 644 "$tmp_cert"
    mv -f "$tmp_key" "$TLS_KEY"
    mv -f "$tmp_cert" "$TLS_CERT"
    echo "[rgbmocap-web] Generated self-signed TLS cert in $TLS_DIR (SAN: ${san})"
}

read_nul_cmd() {
    local -n _rnc_out="$1"
    shift
    local _rnc_fd _rnc_pid _rnc_rc=0
    exec {_rnc_fd}< <("$@")
    _rnc_pid=$!
    _rnc_out=()
    mapfile -d '' -t _rnc_out <&"$_rnc_fd"
    exec {_rnc_fd}<&-
    wait "$_rnc_pid" || _rnc_rc=$?
    if [ "$_rnc_rc" -ne 0 ]; then
        return "$_rnc_rc"
    fi
    if [ "${#_rnc_out[@]}" -eq 0 ]; then
        return 1
    fi
    return 0
}

format_cmd() {
    local out="" arg
    for arg in "$@"; do
        out+="$(printf '%q' "$arg") "
    done
    printf '%s' "${out% }"
}

build_stream_cmd() {
    local audio_flag="$1"
    local -n _bsc_out="$2"
    local host_label
    host_label="$(hostname 2>/dev/null || echo linux)"

    if [ ! -f "$ROOT/tools/web_kiosk_config.py" ]; then
        echo "[rgbmocap-web] Error: Missing helper $ROOT/tools/web_kiosk_config.py." >&2
        exit 1
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: 'python3' not found." >&2
        exit 1
    fi

    if [ "$BACKEND" = "kasmvnc" ]; then
        local args=(
            python3 -B "$ROOT/tools/web_kiosk_config.py" kasmvnc-cmd
            --xvnc "$BACKEND_BIN"
            --display "$WEB_DISPLAY"
            --geometry "$WEB_GEOMETRY"
            --bind "$STREAM_BIND_ADDR"
            --port "$WEB_PORT"
            --www "$KASM_WWW_DIR"
            --passwd-file "$KASMVNC_PASSWD_FILE"
            --fps "$WEB_FPS"
            --ssl "$WEB_SSL"
            --hw3d "$ENABLE_HW3D"
            --public-ip "$KASM_PUBLIC_IP"
            --desktop "RGB MoCap Web (${host_label}${WEB_DISPLAY})"
        )
        if [ "$WEB_SSL" -eq 1 ]; then
            args+=(--cert "$TLS_CERT" --key "$TLS_KEY")
        fi
        if [ "$ENABLE_HW3D" -eq 1 ]; then
            args+=(--dri-node "$DRI_NODE")
        fi
        args+=(--nul)
        if ! read_nul_cmd _bsc_out "${args[@]}"; then
            echo "[rgbmocap-web] Error: Failed to build KasmVNC command via tools/web_kiosk_config.py." >&2
            exit 1
        fi
    else
        local args=(
            python3 -B "$ROOT/tools/web_kiosk_config.py" selkies-cmd
            --variant "$SELKIES_VARIANT"
            --bin "$BACKEND_BIN"
            --bind "$STREAM_BIND_ADDR"
            --port "$WEB_PORT"
            --user "$WEB_USER"
            --passwd-file "$PASSWD_FILE"
            --fps "$WEB_FPS"
            --mode "$SELKIES_MODE"
            --encoder "$SELKIES_ENCODER"
            --ssl "$WEB_SSL"
            --audio "$audio_flag"
            --audio-device "rgbmocap_out.monitor"
        )
        if [ "$WEB_SSL" -eq 1 ]; then
            args+=(--cert "$TLS_CERT" --key "$TLS_KEY")
        fi
        args+=(--nul)
        if ! read_nul_cmd _bsc_out "${args[@]}"; then
            echo "[rgbmocap-web] Error: Failed to build Selkies command via tools/web_kiosk_config.py." >&2
            exit 1
        fi
    fi
}

build_files_cmd() {
    local -n _bfc_out="$1"
    _bfc_out=(
        python3 -B "$ROOT/tools/web_file_bridge.py"
        --host "$FILES_BIND_ADDR"
        --port "$FILES_PORT"
        --data-root "$RGB_MOCAP_DATA"
        --user "$WEB_USER"
        --password-file "$PASSWD_FILE"
        --kiosk-url "$KIOSK_URL"
    )
    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        _bfc_out+=(--base-path /_files)
    fi
    if [ -n "$WEB_SYNC_DRIVE_ROOT" ]; then
        _bfc_out+=(--sync-drive-root "$WEB_SYNC_DRIVE_ROOT")
    fi
    if [ -n "$WEB_RCLONE_REMOTE" ]; then
        _bfc_out+=(--rclone-remote "$WEB_RCLONE_REMOTE")
    fi
    if [ "$WEB_SSL" -eq 1 ]; then
        _bfc_out+=(--cert "$TLS_CERT" --key "$TLS_KEY")
    fi
}

build_portal_cmd() {
    local -n _bpc_out="$1"
    if [ ! -f "$ROOT/tools/web_kiosk_config.py" ]; then
        echo "[rgbmocap-web] Error: Missing helper $ROOT/tools/web_kiosk_config.py." >&2
        exit 1
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: 'python3' not found." >&2
        exit 1
    fi
    local py_bin
    py_bin="$(command -v python3 2>/dev/null || echo python3)"
    local args=(
        python3 -B "$ROOT/tools/web_kiosk_config.py" portal-cmd
        --python "$py_bin"
        --script "$ROOT/tools/web_portal_proxy.py"
        --listen-host "$PORTAL_BIND_ADDR"
        --listen-port "$WEB_PORTAL_PORT"
        --upstream-stream-url "$UPSTREAM_STREAM_URL"
        --user "$WEB_USER"
        --passwd-file "$PASSWD_FILE"
        --ssl "$WEB_SSL"
        --backend "$BACKEND"
    )
    if [ "$ENABLE_FILES" -eq 1 ]; then
        args+=(--upstream-files-url "$UPSTREAM_FILES_URL")
    fi
    if [ "$WEB_SSL" -eq 1 ]; then
        args+=(--cert "$TLS_CERT" --key "$TLS_KEY")
    fi
    args+=(--nul)
    if ! read_nul_cmd _bpc_out "${args[@]}"; then
        echo "[rgbmocap-web] Error: Failed to build portal proxy command via tools/web_kiosk_config.py." >&2
        exit 1
    fi
}

port_is_listening() {
    local port="$1"
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${port}$"
        return $?
    fi
    return 1
}

check_loopback_health() {
    local url="$1"
    python3 -B - "$url" <<'PYEOF'
import ssl
import sys
import urllib.request

url = sys.argv[1]
ctx = ssl._create_unverified_context() if url.startswith("https://") else None
req = urllib.request.Request(url, method="GET")
try:
    with urllib.request.urlopen(req, timeout=2.0, context=ctx) as resp:
        raise SystemExit(0 if resp.status == 200 else 1)
except Exception:
    raise SystemExit(1)
PYEOF
}

wait_for_x11() {
    local xpid="$1"
    local log_file="$2"
    local ready=0
    local i
    if command -v xdpyinfo >/dev/null 2>&1; then
        for i in $(seq 1 50); do
            if ! kill -0 "$xpid" 2>/dev/null; then
                echo "[rgbmocap-web] Error: Display server exited early. Log output:" >&2
                [ -f "$log_file" ] && cat "$log_file" >&2 || true
                return 1
            fi
            if DISPLAY="$WEB_DISPLAY" xdpyinfo >/dev/null 2>&1; then
                ready=1
                break
            fi
            sleep 0.1
        done
    else
        sleep 0.5
        if kill -0 "$xpid" 2>/dev/null; then
            ready=1
        else
            echo "[rgbmocap-web] Error: Display server exited early. Log output:" >&2
            [ -f "$log_file" ] && cat "$log_file" >&2 || true
            return 1
        fi
    fi
    if [ "$ready" -ne 1 ]; then
        echo "[rgbmocap-web] Error: Timed out waiting for X11 display ${WEB_DISPLAY}." >&2
        [ -f "$log_file" ] && cat "$log_file" >&2 || true
        return 1
    fi
    return 0
}

wait_for_service() {
    local pid="$1"
    local port="$2"
    local log_file="$3"
    local label="$4"
    local health_url="${5:-}"
    local i max_tries=30
    [ -n "$health_url" ] && max_tries=50
    for i in $(seq 1 "$max_tries"); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "[rgbmocap-web] Error: ${label} exited early. Log output:" >&2
            [ -f "$log_file" ] && tail -n 50 "$log_file" >&2 || true
            return 1
        fi
        if [ -n "$health_url" ]; then
            if { ! command -v ss >/dev/null 2>&1 || port_is_listening "$port"; } \
                && check_loopback_health "$health_url" >/dev/null 2>&1; then
                return 0
            fi
        elif port_is_listening "$port"; then
            return 0
        fi
        sleep 0.1
    done
    if [ -n "$health_url" ]; then
        echo "[rgbmocap-web] Error: Timed out waiting for ${label} health check (${health_url}). Log output:" >&2
        [ -f "$log_file" ] && tail -n 50 "$log_file" >&2 || true
        return 1
    fi
    return 0
}

start_audio_if_enabled() {
    AUDIO_ACTIVE=0
    if [ "$ENABLE_AUDIO" -ne 1 ]; then
        return 0
    fi
    if ! command -v pulseaudio >/dev/null 2>&1 || ! command -v pactl >/dev/null 2>&1; then
        echo "[rgbmocap-web] Info: pulseaudio/pactl not installed; skipping isolated audio null sink."
        return 0
    fi

    mkdir -p "$PA_DIR"
    chmod 700 "$PA_DIR"
    rm -f "$PA_SOCK"
    : > "$AUDIO_LOG"

    env PULSE_RUNTIME_PATH="$PA_DIR" XDG_RUNTIME_DIR="$PA_DIR" \
        setsid pulseaudio \
            --daemonize=no \
            --exit-idle-time=-1 \
            --disallow-exit \
            --load="module-native-protocol-unix socket=$PA_SOCK auth-anonymous=1" \
            --load="module-null-sink sink_name=rgbmocap_out sink_properties=device.description=RGBMoCap" \
            </dev/null >>"$AUDIO_LOG" 2>&1 &
    local apid=$!
    echo "$apid" > "$AUDIO_PID_FILE"

    local i
    for i in $(seq 1 20); do
        if ! kill -0 "$apid" 2>/dev/null; then
            echo "[rgbmocap-web] Warning: PulseAudio exited early; continuing without audio." >&2
            rm -f "$AUDIO_PID_FILE"
            return 0
        fi
        if [ -S "$PA_SOCK" ]; then
            AUDIO_ACTIVE=1
            return 0
        fi
        sleep 0.1
    done
    AUDIO_ACTIVE=1
    return 0
}

write_openbox_files() {
    local menu_cmd=(
        python3 -B "$ROOT/tools/web_kiosk_config.py" openbox-menu
        --root "$ROOT"
        --app-log "$APP_LOG"
        --out "$OB_MENU"
    )
    if [ "$ENABLE_FILES" -eq 1 ]; then
        menu_cmd+=(--files-url "$FILES_URL")
    fi
    "${menu_cmd[@]}"

    python3 -B "$ROOT/tools/web_kiosk_config.py" openbox-rc \
        --menu "$OB_MENU" \
        --out "$OB_RC"
}

write_session_env() {
    local tmp_env="${SESSION_ENV_FILE}.tmp.$$"
    (
        umask 077
        {
            printf 'BACKEND=%s\n' "$BACKEND"
            printf 'SELKIES_VARIANT=%s\n' "$SELKIES_VARIANT"
            printf 'WEB_DISPLAY=%s\n' "$WEB_DISPLAY"
            printf 'DISPLAY_NUM=%s\n' "$DISPLAY_NUM"
            printf 'BIND_ADDR=%s\n' "$BIND_ADDR"
            printf 'WEB_PORT=%s\n' "$WEB_PORT"
            printf 'FILES_PORT=%s\n' "$FILES_PORT"
            printf 'WEB_SSL=%s\n' "$WEB_SSL"
            printf 'WEB_USER=%s\n' "$WEB_USER"
            printf 'ENABLE_FILES=%s\n' "$ENABLE_FILES"
            printf 'ENABLE_AUDIO=%s\n' "$AUDIO_ACTIVE"
            printf 'RGB_MOCAP_DATA=%s\n' "$RGB_MOCAP_DATA"
            printf 'SINGLE_PORT=%s\n' "$WEB_SINGLE_PORT"
            printf 'PORTAL_PORT=%s\n' "$([ "$WEB_SINGLE_PORT" -eq 1 ] && echo "$WEB_PORTAL_PORT" || echo "")"
            printf 'PORTAL_URL=%s\n' "$PORTAL_URL"
        } > "$tmp_env"
    )
    chmod 600 "$tmp_env"
    mv -f "$tmp_env" "$SESSION_ENV_FILE"
}

load_session_env() {
    local env_file="$1"
    [ -f "$env_file" ] || return 1
    local key val
    while IFS='=' read -r key val || [ -n "$key" ]; do
        val="${val%$'\r'}"
        case "$key" in
            BACKEND)         S_BACKEND="$val" ;;
            SELKIES_VARIANT) S_SELKIES_VARIANT="$val" ;;
            WEB_DISPLAY)     S_DISPLAY="$val" ;;
            DISPLAY_NUM)     S_DISPLAY_NUM="$val" ;;
            BIND_ADDR)       S_BIND_ADDR="$val" ;;
            WEB_PORT)        S_WEB_PORT="$val" ;;
            FILES_PORT)      S_FILES_PORT="$val" ;;
            WEB_SSL)         S_WEB_SSL="$val" ;;
            WEB_USER)        S_WEB_USER="$val" ;;
            ENABLE_FILES)    S_ENABLE_FILES="$val" ;;
            ENABLE_AUDIO)    S_ENABLE_AUDIO="$val" ;;
            RGB_MOCAP_DATA)  S_DATA_ROOT="$val" ;;
            SINGLE_PORT)     S_SINGLE_PORT="$val" ;;
            PORTAL_PORT)     S_PORTAL_PORT="$val" ;;
            PORTAL_URL)      S_PORTAL_URL="$val" ;;
        esac
    done < "$env_file"
    return 0
}

select_existing_display_num() {
    if [ "$DISPLAY_SET" -eq 1 ]; then
        echo "$DISPLAY_NUM"
        return 0
    fi
    if [ "$WEB_BACKEND" = "kasmvnc" ]; then
        echo "2"
        return 0
    fi
    if [ "$WEB_BACKEND" = "selkies" ]; then
        echo "3"
        return 0
    fi
    local cand=""
    for cand in 2 3; do
        if [ -f "$WEB_DIR/session-${cand}.env" ] || [ -f "$WEB_DIR/rgbmocap-web-display-${cand}.pid" ]; then
            echo "$cand"
            return 0
        fi
    done
    local first_env=""
    first_env="$(find "$WEB_DIR" -maxdepth 1 -name 'session-*.env' 2>/dev/null | sort | head -n 1 || true)"
    if [ -n "$first_env" ]; then
        local base
        base="$(basename "$first_env")"
        base="${base#session-}"
        base="${base%.env}"
        if [[ "$base" =~ ^[0-9]+$ ]]; then
            echo "$base"
            return 0
        fi
    fi
    if detect_kasmvnc 2>/dev/null; then
        echo "2"
    elif detect_selkies 2>/dev/null; then
        echo "3"
    else
        echo "2"
    fi
}

stop_pid_file() {
    local pid_file="$1"
    if [ ! -f "$pid_file" ]; then
        return 1
    fi
    local pid
    pid="$(cat "$pid_file" 2>/dev/null || true)"
    rm -f "$pid_file"
    if ! [[ "$pid" =~ ^[0-9]+$ ]] || ! kill -0 "$pid" 2>/dev/null; then
        return 1
    fi
    kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    local i
    for i in $(seq 1 25); do
        kill -0 "$pid" 2>/dev/null || return 0
        sleep 0.1
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    fi
    return 0
}

cleanup_display_procs() {
    local dnum="$1"
    local prev_portal="$PORTAL_PID_FILE"
    local prev_files="$FILES_PID_FILE"
    local prev_stream="$STREAM_PID_FILE"
    local prev_sup="$SUP_PID_FILE"
    local prev_audio="$AUDIO_PID_FILE"
    local prev_disp="$DISPLAY_PID_FILE"
    local prev_env="$SESSION_ENV_FILE"
    local prev_pa="$PA_DIR"
    set_display_paths "$dnum"

    local stopped=0
    stop_pid_file "$PORTAL_PID_FILE" && stopped=1 || true
    stop_pid_file "$FILES_PID_FILE" && stopped=1 || true
    stop_pid_file "$STREAM_PID_FILE" && stopped=1 || true
    stop_pid_file "$SUP_PID_FILE" && stopped=1 || true
    stop_pid_file "$AUDIO_PID_FILE" && stopped=1 || true
    stop_pid_file "$DISPLAY_PID_FILE" && stopped=1 || true
    rm -f "$SESSION_ENV_FILE"
    if [ -d "$PA_DIR" ]; then
        rm -rf "$PA_DIR"
    fi

    PORTAL_PID_FILE="$prev_portal"
    FILES_PID_FILE="$prev_files"
    STREAM_PID_FILE="$prev_stream"
    SUP_PID_FILE="$prev_sup"
    AUDIO_PID_FILE="$prev_audio"
    DISPLAY_PID_FILE="$prev_disp"
    SESSION_ENV_FILE="$prev_env"
    PA_DIR="$prev_pa"

    [ "$stopped" -eq 1 ] && return 0 || return 1
}

stop_web() {
    local dnum
    dnum="$(select_existing_display_num)"
    local S_BACKEND="" S_SELKIES_VARIANT="" S_DISPLAY=":$dnum" S_DISPLAY_NUM="$dnum"
    local S_BIND_ADDR="" S_WEB_PORT="" S_FILES_PORT="" S_WEB_SSL="" S_WEB_USER=""
    local S_ENABLE_FILES="" S_ENABLE_AUDIO="" S_DATA_ROOT=""
    local S_SINGLE_PORT="" S_PORTAL_PORT="" S_PORTAL_URL=""

    load_session_env "$WEB_DIR/session-${dnum}.env" || true
    if [ -n "$S_DISPLAY_NUM" ]; then
        dnum="$S_DISPLAY_NUM"
    fi

    if cleanup_display_procs "$dnum"; then
        local detail="${S_DISPLAY}"
        [ -n "$S_BACKEND" ] && detail="${S_BACKEND} on ${detail}"
        [ "${S_SINGLE_PORT:-0}" = "1" ] && [ -n "$S_PORTAL_PORT" ] && detail="${detail}, portal :${S_PORTAL_PORT}"
        [ -n "$S_WEB_PORT" ] && detail="${detail}, web :${S_WEB_PORT}"
        [ "${S_ENABLE_FILES:-0}" = "1" ] && [ -n "$S_FILES_PORT" ] && detail="${detail}, files :${S_FILES_PORT}"
        echo "[rgbmocap-web] Stopped web session (${detail})."
    else
        echo "[rgbmocap-web] No active web session on :${dnum}."
    fi
}

print_connection_info() {
    local b_name="$1"
    local b_variant="$2"
    local disp="$3"
    local bind="$4"
    local wport="$5"
    local fport="$6"
    local f_enabled="$7"
    local ssl_flag="$8"
    local user="$9"
    local data_root="${10}"
    local a_enabled="${11}"
    local single_port="${12:-0}"
    local portal_port="${13:-}"
    local portal_url="${14:-}"

    detect_ips
    local f_scheme="http" k_scheme="http" p_scheme="http"
    if [ "$ssl_flag" = "1" ]; then
        f_scheme="https"
        p_scheme="https"
        if [ "$b_name" = "selkies" ] && [ "$b_variant" = "gstreamer" ]; then
            k_scheme="http"
        else
            k_scheme="https"
        fi
    fi

    local label="$b_name"
    [ -n "$b_variant" ] && label="${b_name} (${b_variant})"

    local local_url="${k_scheme}://127.0.0.1:${wport}/"
    local local_furl="${f_scheme}://127.0.0.1:${fport}/"
    local local_portal_url=""
    [ -n "$portal_port" ] && local_portal_url="${p_scheme}://127.0.0.1:${portal_port}/_portal/"
    local ssh_target="${TS_IP:-${LAN_IP:-<server-ip>}}"

    echo "----------------------------------------------------------------------"
    echo "RGB MoCap Web Desktop (${label})"
    if [ "$single_port" = "1" ]; then
        echo "  Portal         : ${bind}:${portal_port} -> /_portal/ (TLS=$([ "$ssl_flag" = "1" ] && echo on || echo off))"
        echo "  Display / Bind : ${disp} -> 127.0.0.1:${wport} (internal loopback, ${WEB_GEOMETRY}, ${WEB_FPS} fps, TLS=$([ "$k_scheme" = "https" ] && echo on || echo off))"
        if [ "$f_enabled" = "1" ]; then
            echo "  File Bridge    : 127.0.0.1:${fport} -> ${data_root} (internal loopback, proxied at /_files/)"
        else
            echo "  File Bridge    : disabled"
        fi
    else
        echo "  Display / Bind : ${disp} -> ${bind}:${wport} (${WEB_GEOMETRY}, ${WEB_FPS} fps, TLS=$([ "$ssl_flag" = "1" ] && echo on || echo off))"
        if [ "$f_enabled" = "1" ]; then
            echo "  File Bridge    : ${bind}:${fport} -> ${data_root}"
        else
            echo "  File Bridge    : disabled"
        fi
    fi
    echo "  Audio Sink     : $([ "$a_enabled" = "1" ] && echo rgbmocap_out || echo disabled)"
    echo "  Username       : ${user}"
    echo "  Password File  : ${PASSWD_FILE} (reset via ./scripts/web/rgbmocap-web.sh passwd)"
    if [ "$b_name" = "kasmvnc" ]; then
        echo "  Kasm Passwd    : ${KASMVNC_PASSWD_FILE}"
    fi
    echo ""
    echo "Connect from browser:"
    if [ "$single_port" = "1" ]; then
        echo "  *) Unified Portal (local)         : ${local_portal_url}"
        if [ "$bind" = "0.0.0.0" ] && [ -n "$TS_IP" ]; then
            echo "  *) Unified Portal (Tailscale)     : ${p_scheme}://${TS_IP}:${portal_port}/_portal/"
        fi
        if [ "$bind" = "0.0.0.0" ] && [ -n "$LAN_IP" ]; then
            echo "  *) Unified Portal (LAN / WSL2)    : ${p_scheme}://${LAN_IP}:${portal_port}/_portal/"
        fi
        if [ -n "$portal_url" ] && [ "$portal_url" != "$local_portal_url" ]; then
            echo "  *) Active Portal URL              : ${portal_url}"
        fi
        echo "  *) Via SSH Tunnel (single-port)   : ssh -L ${portal_port}:127.0.0.1:${portal_port} <user>@${ssh_target}"
        if [ "$ssl_flag" = "1" ]; then
            echo "  Note: First visit shows a browser warning for the self-signed certificate."
        fi
    else
        echo "  *) Local / loopback               : ${local_url}"
        [ "$f_enabled" = "1" ] && echo "     File Bridge                    : ${local_furl}"
        if [ "$bind" = "0.0.0.0" ] && [ -n "$TS_IP" ]; then
            echo "  *) Tailscale                      : ${k_scheme}://${TS_IP}:${wport}/"
            [ "$f_enabled" = "1" ] && echo "     File Bridge (Tailscale)        : ${f_scheme}://${TS_IP}:${fport}/"
        fi
        if [ "$bind" = "0.0.0.0" ] && [ -n "$LAN_IP" ]; then
            echo "  *) Direct LAN / WSL2              : ${k_scheme}://${LAN_IP}:${wport}/"
            [ "$f_enabled" = "1" ] && echo "     File Bridge (LAN)              : ${f_scheme}://${LAN_IP}:${fport}/"
        fi
        if [ "$f_enabled" = "1" ]; then
            echo "  *) Via SSH Tunnel                 : ssh -L ${wport}:127.0.0.1:${wport} -L ${fport}:127.0.0.1:${fport} <user>@${ssh_target}"
        else
            echo "  *) Via SSH Tunnel                 : ssh -L ${wport}:127.0.0.1:${wport} <user>@${ssh_target}"
        fi
        if [ "$ssl_flag" = "1" ] && [ "$k_scheme" = "https" ]; then
            echo "  Note: First visit shows a browser warning for the self-signed certificate."
        fi
    fi
    echo "----------------------------------------------------------------------"
}

run_dry_run() {
    local audio_plan=0
    if [ "$ENABLE_AUDIO" -eq 1 ]; then
        if command -v pulseaudio >/dev/null 2>&1 && command -v pactl >/dev/null 2>&1; then
            audio_plan=1
        else
            echo "[rgbmocap-web] Info: pulseaudio/pactl not found; audio null sink would be skipped."
        fi
    fi

    if [ "$BACKEND" = "kasmvnc" ] && [ ! -d "$KASM_WWW_DIR" ]; then
        echo "[rgbmocap-web] Warning: KasmVNC www dir not found: $KASM_WWW_DIR" >&2
    fi
    if [ "$BACKEND" = "selkies" ]; then
        XVFB_BIN="$(command -v Xvfb 2>/dev/null || echo Xvfb)"
        if ! command -v Xvfb >/dev/null 2>&1; then
            echo "[rgbmocap-web] Warning: 'Xvfb' not found (required for real Selkies start)." >&2
        fi
        if [ "$SELKIES_VARIANT" = "gstreamer" ] && [ "$WEB_SSL" -eq 1 ]; then
            echo "[rgbmocap-web] Warning: legacy selkies-gstreamer does not terminate TLS natively; stream URL uses HTTP while File Bridge uses HTTPS." >&2
        fi
    fi
    if ! command -v openbox >/dev/null 2>&1; then
        echo "[rgbmocap-web] Warning: 'openbox' not found (required for real start)." >&2
    fi

    local stream_cmd=()
    build_stream_cmd "$audio_plan" stream_cmd

    local menu_cmd=(
        python3 -B "$ROOT/tools/web_kiosk_config.py" openbox-menu
        --root "$ROOT"
        --app-log "$APP_LOG"
        --out "$OB_MENU"
    )
    if [ "$ENABLE_FILES" -eq 1 ]; then
        menu_cmd+=(--files-url "$FILES_URL")
    fi
    local rc_cmd=(
        python3 -B "$ROOT/tools/web_kiosk_config.py" openbox-rc
        --menu "$OB_MENU"
        --out "$OB_RC"
    )

    echo "[rgbmocap-web] DRY RUN (no files created, no processes started)"
    echo "  Backend        : ${BACKEND}${SELKIES_VARIANT:+ ($SELKIES_VARIANT)}"
    echo "  Display        : ${WEB_DISPLAY} (${WEB_GEOMETRY}, ${WEB_FPS} fps)"
    echo "  Single-Port    : $([ "$WEB_SINGLE_PORT" -eq 1 ] && echo "on (${PORTAL_BIND_ADDR}:${WEB_PORTAL_PORT} -> /_portal/, ${PORTAL_SCHEME})" || echo off)"
    echo "  Bind / Port    : ${STREAM_BIND_ADDR}:${WEB_PORT} (${KIOSK_SCHEME})"
    echo "  Files Port     : $([ "$ENABLE_FILES" -eq 1 ] && echo "${FILES_BIND_ADDR}:${FILES_PORT} (${FILES_SCHEME})" || echo disabled)"
    echo "  Foreground     : $([ "$FOREGROUND" -eq 1 ] && echo "on (SIGTERM/SIGINT trap + monitor loop)" || echo off)"
    echo "  Data Root      : ${RGB_MOCAP_DATA}"
    echo "  Web Dir        : ${WEB_DIR}"
    echo "  TLS            : $([ "$WEB_SSL" -eq 1 ] && echo "self-signed ($TLS_CERT, $TLS_KEY)" || echo disabled)"
    echo "  HW3D           : $([ "$ENABLE_HW3D" -eq 1 ] && echo "on ($DRI_NODE)" || echo off)"
    echo "  Audio          : $([ "$audio_plan" -eq 1 ] && echo "rgbmocap_out ($PA_SOCK)" || echo disabled)"
    echo "  Auto-launch    : $([ "$LAUNCH_APP" -eq 1 ] && echo "./scripts/run/rgbmocap.sh ${APP_ARGS[*]:-}" || echo disabled)"
    echo ""
    echo "Planned commands:"
    echo "  Openbox menu   : $(format_cmd "${menu_cmd[@]}")"
    echo "  Openbox rc     : $(format_cmd "${rc_cmd[@]}")"
    if [ "$audio_plan" -eq 1 ]; then
        echo "  PulseAudio     : pulseaudio --daemonize=no --exit-idle-time=-1 --disallow-exit --load=$(printf '%q' "module-native-protocol-unix socket=$PA_SOCK auth-anonymous=1") --load=$(printf '%q' "module-null-sink sink_name=rgbmocap_out sink_properties=device.description=RGBMoCap")"
    fi
    if [ "$BACKEND" = "kasmvnc" ]; then
        echo "  KasmVNC Xvnc   : $(format_cmd "${stream_cmd[@]}")"
    else
        echo "  Xvfb           : $(format_cmd "$XVFB_BIN" "$WEB_DISPLAY" -screen 0 "${WEB_GEOMETRY}x24" +extension GLX +iglx +render -noreset)"
        if [ "$SELKIES_VARIANT" = "gstreamer" ]; then
            echo "  Selkies        : BASIC_AUTH_PASSWORD=<redacted> $(format_cmd "${stream_cmd[@]}")"
        else
            echo "  Selkies        : $(format_cmd "${stream_cmd[@]}")"
        fi
    fi
    if [ "$ENABLE_FILES" -eq 1 ]; then
        local files_cmd=()
        build_files_cmd files_cmd
        echo "  File Bridge    : $(format_cmd "${files_cmd[@]}")"
    fi
    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        local portal_cmd=()
        build_portal_cmd portal_cmd
        echo "  Portal Proxy   : $(format_cmd "${portal_cmd[@]}")"
    fi
    echo ""
    print_connection_info "$BACKEND" "$SELKIES_VARIANT" "$WEB_DISPLAY" "$BIND_ADDR" \
        "$WEB_PORT" "$FILES_PORT" "$ENABLE_FILES" "$WEB_SSL" "$WEB_USER" "$RGB_MOCAP_DATA" "$audio_plan" \
        "$WEB_SINGLE_PORT" "$WEB_PORTAL_PORT" "$PORTAL_URL"
}

start_web() {
    resolve_backend
    apply_backend_defaults
    compute_urls

    if [ "$DRY_RUN" -eq 1 ]; then
        run_dry_run
        return 0
    fi

    # WSL2 mounts /tmp/.X11-unix read-only (WSLg). Selkies' native capture client
    # requires a filesystem Unix socket under /tmp/.X11-unix rather than abstract sockets.
    # Re-enter a private mount namespace with a writable tmpfs so host :0 stays untouched.
    if [ "$BACKEND" = "selkies" ] && [ "${_RGBMOCAP_X11_NS:-0}" -eq 0 ] \
        && [ -d /tmp/.X11-unix ] && [ ! -w /tmp/.X11-unix ]; then
        if [ "$(id -u)" -eq 0 ] && command -v unshare >/dev/null 2>&1; then
            echo "[rgbmocap-web] Info: /tmp/.X11-unix is read-only; re-entering private mount namespace for Selkies X11 socket."
            exec env _RGBMOCAP_X11_NS=1 unshare -m /bin/bash -c \
                'mount --make-rprivate / && mount -t tmpfs -o mode=1777 tmpfs /tmp/.X11-unix && exec "$0" "$@"' \
                "$SCRIPT_PATH" "${ORIG_ARGS[@]}"
        else
            echo "[rgbmocap-web] Warning: /tmp/.X11-unix is read-only; Selkies may fail to connect to Xvfb (run as root with unshare available)." >&2
        fi
    fi

    if ! command -v python3 >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: 'python3' not found." >&2
        exit 1
    fi
    if [ ! -f "$ROOT/tools/web_kiosk_config.py" ]; then
        echo "[rgbmocap-web] Error: Missing helper $ROOT/tools/web_kiosk_config.py." >&2
        exit 1
    fi
    if [ "$ENABLE_FILES" -eq 1 ] && [ ! -f "$ROOT/tools/web_file_bridge.py" ]; then
        echo "[rgbmocap-web] Error: Missing helper $ROOT/tools/web_file_bridge.py." >&2
        exit 1
    fi
    if [ "$WEB_SINGLE_PORT" -eq 1 ] && [ ! -f "$ROOT/tools/web_portal_proxy.py" ]; then
        echo "[rgbmocap-web] Error: Missing helper $ROOT/tools/web_portal_proxy.py." >&2
        exit 1
    fi
    if ! command -v openbox >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: 'openbox' not found. Install openbox." >&2
        exit 1
    fi
    if [ "$BACKEND" = "kasmvnc" ] && [ ! -d "$KASM_WWW_DIR" ]; then
        echo "[rgbmocap-web] Error: KasmVNC www directory not found at '$KASM_WWW_DIR'. Set KASMVNC_WWW_DIR or reinstall KasmVNC." >&2
        exit 1
    fi
    if [ "$BACKEND" = "selkies" ]; then
        XVFB_BIN="$(command -v Xvfb 2>/dev/null || true)"
        if [ -z "$XVFB_BIN" ]; then
            echo "[rgbmocap-web] Error: 'Xvfb' not found (required for Selkies). Install xvfb." >&2
            exit 1
        fi
        if [ "$SELKIES_VARIANT" = "gstreamer" ] && [ "$WEB_SSL" -eq 1 ]; then
            echo "[rgbmocap-web] Warning: legacy selkies-gstreamer does not terminate TLS natively; stream URL uses HTTP while File Bridge uses HTTPS." >&2
        fi
    fi

    local existing_pid=""
    if existing_pid="$(pid_alive "$DISPLAY_PID_FILE")"; then
        echo "[rgbmocap-web] Web session already running on ${WEB_DISPLAY} (PID ${existing_pid})."
        local S_BACKEND="$BACKEND" S_SELKIES_VARIANT="$SELKIES_VARIANT" S_DISPLAY="$WEB_DISPLAY"
        local S_DISPLAY_NUM="$DISPLAY_NUM" S_BIND_ADDR="$BIND_ADDR" S_WEB_PORT="$WEB_PORT"
        local S_FILES_PORT="$FILES_PORT" S_WEB_SSL="$WEB_SSL" S_WEB_USER="$WEB_USER"
        local S_ENABLE_FILES="$ENABLE_FILES" S_ENABLE_AUDIO="$ENABLE_AUDIO" S_DATA_ROOT="$RGB_MOCAP_DATA"
        local S_SINGLE_PORT="$WEB_SINGLE_PORT" S_PORTAL_PORT="$WEB_PORTAL_PORT" S_PORTAL_URL="$PORTAL_URL"
        load_session_env "$SESSION_ENV_FILE" || true
        print_connection_info "$S_BACKEND" "$S_SELKIES_VARIANT" "$S_DISPLAY" "$S_BIND_ADDR" \
            "$S_WEB_PORT" "$S_FILES_PORT" "$S_ENABLE_FILES" "$S_WEB_SSL" "$S_WEB_USER" "$S_DATA_ROOT" "$S_ENABLE_AUDIO" \
            "$S_SINGLE_PORT" "$S_PORTAL_PORT" "$S_PORTAL_URL"
        return 0
    fi

    ensure_web_dir
    local need_kasm=0
    [ "$BACKEND" = "kasmvnc" ] && need_kasm=1
    ensure_password 0 "$need_kasm"
    ensure_tls_cert
    prepare_gl_env
    write_openbox_files

    if [ -d /tmp/.X11-unix ] && [ -w /tmp/.X11-unix ]; then
        chmod 1777 /tmp/.X11-unix 2>/dev/null || true
    fi

    : > "$DISPLAY_LOG"
    : > "$STREAM_LOG"
    : > "$SESSION_LOG"
    : > "$FILES_LOG"
    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        : > "$PORTAL_LOG"
    fi

    start_audio_if_enabled

    local stream_cmd=()
    build_stream_cmd "$AUDIO_ACTIVE" stream_cmd

    local xpid=""
    if [ "$BACKEND" = "kasmvnc" ]; then
        setsid "${stream_cmd[@]}" </dev/null >>"$DISPLAY_LOG" 2>&1 &
        xpid=$!
        echo "$xpid" > "$DISPLAY_PID_FILE"
        if ! wait_for_x11 "$xpid" "$DISPLAY_LOG"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi
        if ! wait_for_service "$xpid" "$WEB_PORT" "$DISPLAY_LOG" "KasmVNC Xvnc"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi
    else
        setsid "$XVFB_BIN" "$WEB_DISPLAY" -screen 0 "${WEB_GEOMETRY}x24" +extension GLX +iglx +render -noreset \
            </dev/null >>"$DISPLAY_LOG" 2>&1 &
        xpid=$!
        echo "$xpid" > "$DISPLAY_PID_FILE"
        if ! wait_for_x11 "$xpid" "$DISPLAY_LOG"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi

        local spid=""
        local stream_env=(env "DISPLAY=$WEB_DISPLAY" "QT_QPA_PLATFORM=xcb")
        if [ "$AUDIO_ACTIVE" -eq 1 ]; then
            stream_env+=("PULSE_SERVER=unix:$PA_SOCK" "PULSE_SINK=rgbmocap_out")
        fi
        if [ "$SELKIES_VARIANT" = "gstreamer" ]; then
            local g_pass=""
            g_pass="$(read_password_file || true)"
            export BASIC_AUTH_PASSWORD="$g_pass"
            setsid "${stream_env[@]}" "${stream_cmd[@]}" </dev/null >>"$STREAM_LOG" 2>&1 &
            spid=$!
            unset BASIC_AUTH_PASSWORD g_pass
        else
            setsid "${stream_env[@]}" "${stream_cmd[@]}" </dev/null >>"$STREAM_LOG" 2>&1 &
            spid=$!
        fi
        echo "$spid" > "$STREAM_PID_FILE"
        if ! wait_for_service "$spid" "$WEB_PORT" "$STREAM_LOG" "Selkies"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi
    fi

    if [ "$ENABLE_FILES" -eq 1 ]; then
        local files_cmd=()
        build_files_cmd files_cmd
        setsid "${files_cmd[@]}" </dev/null >>"$FILES_LOG" 2>&1 &
        local fpid=$!
        echo "$fpid" > "$FILES_PID_FILE"
        if ! wait_for_service "$fpid" "$FILES_PORT" "$FILES_LOG" "File Bridge"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi
    fi

    if [ "$WEB_SINGLE_PORT" -eq 1 ]; then
        local portal_cmd=()
        build_portal_cmd portal_cmd
        setsid "${portal_cmd[@]}" </dev/null >>"$PORTAL_LOG" 2>&1 &
        local ppid=$!
        echo "$ppid" > "$PORTAL_PID_FILE"
        if ! wait_for_service "$ppid" "$WEB_PORTAL_PORT" "$PORTAL_LOG" "Web Portal Proxy" \
            "${PORTAL_SCHEME}://127.0.0.1:${WEB_PORTAL_PORT}/_portal/healthz"; then
            cleanup_display_procs "$DISPLAY_NUM" || true
            exit 1
        fi
    fi

    # Launch session supervisor in its own process group (manages Openbox and RGB MoCap).
    local sup_env=(env "DISPLAY=$WEB_DISPLAY" "QT_QPA_PLATFORM=xcb" "RGB_MOCAP_DATA=$RGB_MOCAP_DATA")
    if [ "$AUDIO_ACTIVE" -eq 1 ]; then
        sup_env+=("PULSE_SERVER=unix:$PA_SOCK" "PULSE_SINK=rgbmocap_out")
    fi
    setsid "${sup_env[@]}" /bin/bash -c '
        set -u
        export LANG="${LANG:-C.UTF-8}"
        export LC_ALL="${LC_ALL:-C.UTF-8}"

        xsetroot -solid "#1b1e23" 2>/dev/null || true

        if [ -f "$1" ]; then
            openbox --sm-disable --config-file "$1" >>"$2" 2>&1 &
        else
            openbox --sm-disable >>"$2" 2>&1 &
        fi
        OB_PID=$!

        launch_app="$3"
        xpid="$4"
        root_dir="$5"
        app_log="$6"
        autorestart="$7"
        shift 7

        if [ "$launch_app" -eq 1 ]; then
            crashes=0
            while kill -0 "$xpid" 2>/dev/null; do
                echo "[$(date -Is)] Launching RGB MoCap on $DISPLAY..." >>"$app_log"
                (cd "$root_dir" && ./scripts/run/rgbmocap.sh "$@") >>"$app_log" 2>&1
                rc=$?
                echo "[$(date -Is)] RGB MoCap exited with code $rc" >>"$app_log"
                case "$autorestart" in
                    always)
                        sleep 1.5
                        ;;
                    on-crash)
                        if [ "$rc" -eq 0 ]; then
                            break
                        fi
                        crashes=$((crashes + 1))
                        if [ "$crashes" -ge 5 ]; then
                            echo "[$(date -Is)] Too many non-zero exits ($crashes); keeping desktop open." >>"$app_log"
                            break
                        fi
                        sleep 2
                        ;;
                    *)
                        break
                        ;;
                esac
            done &
        fi

        wait "$OB_PID" 2>/dev/null || true
    ' _ "$OB_RC" "$SESSION_LOG" "$LAUNCH_APP" "$xpid" "$ROOT" "$APP_LOG" "$WEB_AUTORESTART" \
        "${APP_ARGS[@]+"${APP_ARGS[@]}"}" </dev/null >>"$SESSION_LOG" 2>&1 &
    echo "$!" > "$SUP_PID_FILE"

    if [ "$FOREGROUND" -eq 1 ]; then
        _FG_SLEEP_PID=""
        _foreground_stop() {
            trap - INT TERM
            if [ -n "${_FG_SLEEP_PID:-}" ]; then
                kill "$_FG_SLEEP_PID" 2>/dev/null || true
            fi
            WEB_DISPLAY=":$DISPLAY_NUM" DISPLAY_SET=1 stop_web
            exit 0
        }
        trap '_foreground_stop' INT TERM
    fi

    write_session_env
    sleep 0.5
    print_connection_info "$BACKEND" "$SELKIES_VARIANT" "$WEB_DISPLAY" "$BIND_ADDR" \
        "$WEB_PORT" "$FILES_PORT" "$ENABLE_FILES" "$WEB_SSL" "$WEB_USER" "$RGB_MOCAP_DATA" "$AUDIO_ACTIVE" \
        "$WEB_SINGLE_PORT" "$WEB_PORTAL_PORT" "$PORTAL_URL"

    if [ "$FOREGROUND" -eq 1 ]; then
        echo "[rgbmocap-web] Running in foreground (PID $$, SIGTERM/SIGINT to stop)."
        local monitor_rc=0
        while true; do
            if ! pid_alive "$DISPLAY_PID_FILE" >/dev/null 2>&1; then
                echo "[rgbmocap-web] Error: Display server exited unexpectedly." >&2
                monitor_rc=1
                break
            fi
            if [ "$BACKEND" = "selkies" ] && ! pid_alive "$STREAM_PID_FILE" >/dev/null 2>&1; then
                echo "[rgbmocap-web] Error: Selkies stream backend exited unexpectedly." >&2
                monitor_rc=1
                break
            fi
            if [ "$WEB_SINGLE_PORT" -eq 1 ] && ! pid_alive "$PORTAL_PID_FILE" >/dev/null 2>&1; then
                echo "[rgbmocap-web] Error: Web Portal Proxy exited unexpectedly." >&2
                monitor_rc=1
                break
            fi
            sleep 1 &
            _FG_SLEEP_PID=$!
            wait "$_FG_SLEEP_PID" 2>/dev/null || true
            _FG_SLEEP_PID=""
        done
        trap - INT TERM
        WEB_DISPLAY=":$DISPLAY_NUM" DISPLAY_SET=1 stop_web
        exit "$monitor_rc"
    fi
}

show_component_state() {
    local label="$1"
    local pid_file="$2"
    local pid=""
    if pid="$(pid_alive "$pid_file")"; then
        echo "  Component      : ${label} RUNNING (PID ${pid})"
        return 0
    fi
    echo "  Component      : ${label} stopped"
    return 1
}

status_web() {
    local dnum
    dnum="$(select_existing_display_num)"
    local S_BACKEND="" S_SELKIES_VARIANT="" S_DISPLAY=":$dnum" S_DISPLAY_NUM="$dnum"
    local S_BIND_ADDR="127.0.0.1" S_WEB_PORT="" S_FILES_PORT="" S_WEB_SSL="$WEB_SSL"
    local S_WEB_USER="$WEB_USER" S_ENABLE_FILES="$ENABLE_FILES" S_ENABLE_AUDIO=0 S_DATA_ROOT="$RGB_MOCAP_DATA"
    local S_SINGLE_PORT="0" S_PORTAL_PORT="" S_PORTAL_URL=""

    load_session_env "$WEB_DIR/session-${dnum}.env" || true
    if [ -n "$S_DISPLAY_NUM" ]; then
        dnum="$S_DISPLAY_NUM"
    fi
    set_display_paths "$dnum"

    local dpid=""
    if ! dpid="$(pid_alive "$DISPLAY_PID_FILE")"; then
        echo "[rgbmocap-web] Status: STOPPED (no active session on ${S_DISPLAY})"
        return 1
    fi

    if [ -z "$S_BACKEND" ]; then
        if detect_kasmvnc 2>/dev/null; then
            S_BACKEND="kasmvnc"
        elif detect_selkies 2>/dev/null; then
            S_BACKEND="selkies"
            S_SELKIES_VARIANT="$SELKIES_VARIANT"
        else
            S_BACKEND="unknown"
        fi
    fi
    if [ -z "$S_WEB_PORT" ]; then
        [ "$S_BACKEND" = "kasmvnc" ] && S_WEB_PORT="6901" || S_WEB_PORT="8080"
    fi
    if [ -z "$S_FILES_PORT" ]; then
        S_FILES_PORT="$((S_WEB_PORT + 1))"
    fi
    if [ "$S_SINGLE_PORT" = "1" ] && [ -z "$S_PORTAL_PORT" ]; then
        [ "$S_BACKEND" = "kasmvnc" ] && S_PORTAL_PORT="6900" || S_PORTAL_PORT="8079"
    fi

    echo "[rgbmocap-web] Status: RUNNING (${S_BACKEND}${S_SELKIES_VARIANT:+ ($S_SELKIES_VARIANT)} on ${S_DISPLAY}, PID ${dpid})"
    show_component_state "Display" "$DISPLAY_PID_FILE" || true
    if [ "$S_BACKEND" = "selkies" ]; then
        show_component_state "Selkies" "$STREAM_PID_FILE" || true
    fi
    show_component_state "Supervisor" "$SUP_PID_FILE" || true
    show_component_state "Audio" "$AUDIO_PID_FILE" || true
    show_component_state "File Bridge" "$FILES_PID_FILE" || true
    if [ "$S_SINGLE_PORT" = "1" ]; then
        show_component_state "Portal Proxy" "$PORTAL_PID_FILE" || true
    fi

    local port_pat="$S_WEB_PORT"
    if [ "$S_ENABLE_FILES" = "1" ]; then
        port_pat="${port_pat}|${S_FILES_PORT}"
    fi
    if [ "$S_SINGLE_PORT" = "1" ] && [ -n "$S_PORTAL_PORT" ]; then
        port_pat="${port_pat}|${S_PORTAL_PORT}"
    fi
    if command -v ss >/dev/null 2>&1; then
        ss -tlnp 2>/dev/null | grep -E ":(${port_pat})\b" | sed 's/^/  Socket         : /' || true
    fi

    prepare_gl_env
    if command -v glxinfo >/dev/null 2>&1; then
        DISPLAY="$S_DISPLAY" glxinfo -B 2>/dev/null | grep -E "OpenGL renderer string|OpenGL core profile version string|Max core profile version|Accelerated" | sed 's/^/  GLX            : /' || true
    fi
    if command -v xwininfo >/dev/null 2>&1; then
        DISPLAY="$S_DISPLAY" xwininfo -root -tree 2>/dev/null | grep -E "RGB MoCap|Openbox" | sed 's/^/  Window         : /' || true
    fi

    print_connection_info "$S_BACKEND" "$S_SELKIES_VARIANT" "$S_DISPLAY" "$S_BIND_ADDR" \
        "$S_WEB_PORT" "$S_FILES_PORT" "$S_ENABLE_FILES" "$S_WEB_SSL" "$S_WEB_USER" "$S_DATA_ROOT" "$S_ENABLE_AUDIO" \
        "$S_SINGLE_PORT" "$S_PORTAL_PORT" "$S_PORTAL_URL"
}

check_tool() {
    local label="$1"
    local cmd="$2"
    if command -v "$cmd" >/dev/null 2>&1; then
        printf '  [OK]   %-22s %s\n' "$label" "$(command -v "$cmd")"
        return 0
    fi
    printf '  [MISS] %-22s not found\n' "$label"
    return 1
}

print_disk_headroom() {
    local label="$1"
    local target="$2"
    local probe="$target"
    while [ ! -e "$probe" ] && [ "$probe" != "/" ] && [ -n "$probe" ]; do
        probe="$(dirname "$probe")"
    done
    [ -e "$probe" ] || probe="/"
    if command -v df >/dev/null 2>&1; then
        local df_line=""
        df_line="$(df -h "$probe" 2>/dev/null | tail -n 1 || true)"
        if [ -n "$df_line" ]; then
            if [ "$probe" != "$target" ]; then
                printf '  %-12s %s -> %s (nearest existing: %s)\n' "$label" "$target" "$df_line" "$probe"
            else
                printf '  %-12s %s -> %s\n' "$label" "$target" "$df_line"
            fi
            return 0
        fi
    fi
    printf '  %-12s %s (df unavailable)\n' "$label" "$target"
}

doctor_web() {
    echo "RGB MoCap Web Desktop Doctor"
    echo "======================================================================"

    echo "Core tools:"
    local missing_apt=()
    check_tool "python3" python3 || missing_apt+=(python3)
    check_tool "openssl" openssl || missing_apt+=(openssl)
    check_tool "openbox" openbox || missing_apt+=(openbox)
    check_tool "Xvfb" Xvfb || missing_apt+=(xvfb)
    check_tool "xdpyinfo" xdpyinfo || missing_apt+=(x11-utils)
    check_tool "glxinfo" glxinfo || missing_apt+=(mesa-utils)
    check_tool "xwininfo" xwininfo || missing_apt+=(x11-utils)
    check_tool "xterm" xterm || missing_apt+=(xterm)
    check_tool "ss" ss || missing_apt+=(iproute2)
    check_tool "ip" ip || missing_apt+=(iproute2)

    echo ""
    echo "Audio tools (optional, for isolated PulseAudio null sink):"
    check_tool "pulseaudio" pulseaudio || missing_apt+=(pulseaudio)
    check_tool "pactl" pactl || missing_apt+=(pulseaudio-utils)

    echo ""
    echo "Backends:"
    local has_kasm=0 has_selkies=0
    if detect_kasmvnc 2>/dev/null; then
        printf '  [OK]   %-22s %s\n' "KasmVNC Xvnc" "$BACKEND_BIN"
        has_kasm=1
    else
        local raw_xvnc=""
        raw_xvnc="$(command -v Xvnc 2>/dev/null || true)"
        if [ -n "$raw_xvnc" ]; then
            printf '  [WARN] %-22s %s (does not report KasmVNC in -version)\n' "Xvnc" "$raw_xvnc"
        else
            printf '  [MISS] %-22s not found\n' "KasmVNC Xvnc"
        fi
    fi

    local www_dir="${KASMVNC_WWW_DIR:-/usr/share/kasmvnc/www}"
    if [ -d "$www_dir" ]; then
        printf '  [OK]   %-22s %s\n' "KasmVNC www" "$www_dir"
    else
        printf '  [MISS] %-22s %s\n' "KasmVNC www" "$www_dir"
    fi

    local kp_bin=""
    if kp_bin="$(detect_kasmvnc_passwd_bin 2>/dev/null)"; then
        printf '  [OK]   %-22s %s\n' "kasmvncpasswd" "$kp_bin"
    else
        printf '  [MISS] %-22s not found\n' "kasmvncpasswd"
    fi

    local s_modern="" s_gst=""
    s_modern="${SELKIES_BIN:-$(command -v selkies 2>/dev/null || true)}"
    if [ -n "$s_modern" ] && resolve_exec_bin "$s_modern" >/dev/null 2>&1; then
        printf '  [OK]   %-22s %s\n' "selkies (modern)" "$(resolve_exec_bin "$s_modern")"
        has_selkies=1
    else
        printf '  [MISS] %-22s not found\n' "selkies (modern)"
    fi

    s_gst="${SELKIES_GSTREAMER_BIN:-$(command -v selkies-gstreamer 2>/dev/null || true)}"
    if [ -n "$s_gst" ] && resolve_exec_bin "$s_gst" >/dev/null 2>&1; then
        printf '  [OK]   %-22s %s\n' "selkies-gstreamer" "$(resolve_exec_bin "$s_gst")"
        has_selkies=1
    else
        printf '  [MISS] %-22s not found\n' "selkies-gstreamer"
    fi

    echo ""
    echo "GPU / rendering:"
    if [ -e /dev/dxg ]; then
        printf '  [OK]   %-22s present\n' "WSL2 /dev/dxg"
    else
        printf '  [INFO] %-22s not present (normal on native Linux)\n' "WSL2 /dev/dxg"
    fi
    if [ -d /usr/lib/wsl/lib ]; then
        printf '  [OK]   %-22s present (libd3d12.so: %s)\n' "/usr/lib/wsl/lib" "$([ -f /usr/lib/wsl/lib/libd3d12.so ] && echo yes || echo no)"
    else
        printf '  [INFO] %-22s not present\n' "/usr/lib/wsl/lib"
    fi
    local dri_list=""
    dri_list="$(ls /dev/dri/renderD* 2>/dev/null | tr '\n' ' ' || true)"
    if [ -n "$dri_list" ]; then
        printf '  [OK]   %-22s %s\n' "/dev/dri/renderD*" "${dri_list% }"
    else
        printf '  [INFO] %-22s none found (KasmVNC --hw3d unavailable)\n' "/dev/dri/renderD*"
    fi
    if command -v python3 >/dev/null 2>&1 && [ -f "$ROOT/tools/web_kiosk_config.py" ]; then
        echo ""
        echo "GPU Rendering Recommendation:"
        python3 -B "$ROOT/tools/web_kiosk_config.py" diagnose-gpu 2>/dev/null | sed 's/^/  /' || \
            echo "  [WARN] tools/web_kiosk_config.py diagnose-gpu failed."
    fi

    echo ""
    echo "Disk headroom:"
    local data_path="${RGB_MOCAP_DATA:-$ROOT}"
    print_disk_headroom "Repo root:" "$ROOT"
    if [ "$data_path" != "$ROOT" ]; then
        print_disk_headroom "Data root:" "$data_path"
    fi

    echo ""
    echo "Repository helpers:"
    local helper
    for helper in tools/web_kiosk_config.py tools/web_file_bridge.py tools/web_portal_proxy.py scripts/run/rgbmocap.sh; do
        if [ -f "$ROOT/$helper" ]; then
            printf '  [OK]   %-22s %s\n' "$helper" "$ROOT/$helper"
        else
            printf '  [MISS] %-22s %s\n' "$helper" "$ROOT/$helper"
        fi
    done

    echo ""
    echo "Install hints (Ubuntu/Debian):"
    if [ "${#missing_apt[@]}" -gt 0 ]; then
        local unique_pkgs=""
        unique_pkgs="$(printf '%s\n' "${missing_apt[@]}" | sort -u | tr '\n' ' ')"
        echo "  sudo apt-get update && sudo apt-get install -y ${unique_pkgs% }"
    else
        echo "  All core and audio apt packages are installed."
    fi
    if [ "$has_kasm" -eq 0 ]; then
        echo "  KasmVNC: ./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc"
    fi
    if [ "$has_selkies" -eq 0 ]; then
        echo "  Selkies: ./scripts/web/rgbmocap-web.sh install-deps --backend selkies"
    fi
    echo "======================================================================"
    return 0
}

detect_os_codename() {
    local codename=""
    if [ -r /etc/os-release ]; then
        codename="$(awk -F= '/^VERSION_CODENAME=/{gsub(/["'\'']/,"",$2); print $2; exit}' /etc/os-release 2>/dev/null || true)"
        if [ -z "$codename" ]; then
            codename="$(awk -F= '/^UBUNTU_CODENAME=/{gsub(/["'\'']/,"",$2); print $2; exit}' /etc/os-release 2>/dev/null || true)"
        fi
    fi
    printf '%s' "${codename:-noble}"
}

detect_deb_arch() {
    if command -v dpkg >/dev/null 2>&1; then
        local arch=""
        arch="$(dpkg --print-architecture 2>/dev/null || true)"
        if [ -n "$arch" ]; then
            printf '%s' "$arch"
            return 0
        fi
    fi
    case "$(uname -m 2>/dev/null || echo x86_64)" in
        x86_64|amd64) printf 'amd64' ;;
        aarch64|arm64) printf 'arm64' ;;
        *) uname -m 2>/dev/null || printf 'amd64' ;;
    esac
}

resolve_kasmvnc_deb_url() {
    local ver="$1"
    local codename="$2"
    local arch="$3"
    local fallback="https://github.com/kasmtech/KasmVNC/releases/download/v${ver}/kasmvncserver_${codename}_${ver}_${arch}.deb"
    if ! command -v python3 >/dev/null 2>&1; then
        printf '%s' "$fallback"
        return 0
    fi
    python3 -B - "$ver" "$codename" "$arch" "$fallback" <<'PYEOF'
import json
import sys
import urllib.request

ver, codename, arch, fallback = sys.argv[1:5]
api_url = f"https://api.github.com/repos/kasmtech/KasmVNC/releases/tags/v{ver}"
try:
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "RGBMocap4linux-install-deps",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        assets = json.load(resp).get("assets", [])
    matches = [
        a["browser_download_url"]
        for a in assets
        if a.get("name", "").startswith("kasmvncserver_")
        and a.get("name", "").endswith(f"_{arch}.deb")
        and codename in a.get("name", "")
        and "dbgsym" not in a.get("name", "")
    ]
    exact = [u for u in matches if f"kasmvncserver_{codename}_{ver}_{arch}.deb" in u]
    print(exact[0] if exact else (matches[0] if matches else fallback))
except Exception:
    print(fallback)
PYEOF
}

install_deps_web() {
    local all_apt_pkgs=(
        openbox xvfb x11-utils x11-xserver-utils mesa-utils
        fonts-noto-cjk fonts-wqy-microhei xterm openssl iproute2
        pulseaudio pulseaudio-utils curl ca-certificates python3
    )
    local missing_apt=()
    local pkg
    if command -v dpkg-query >/dev/null 2>&1; then
        for pkg in "${all_apt_pkgs[@]}"; do
            if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed"; then
                missing_apt+=("$pkg")
            fi
        done
    else
        missing_apt=("${all_apt_pkgs[@]}")
    fi

    local codename arch
    codename="$(detect_os_codename)"
    arch="$(detect_deb_arch)"
    local kasm_api_url="https://api.github.com/repos/kasmtech/KasmVNC/releases/tags/v${KASMVNC_VERSION}"
    local kasm_fallback_url="https://github.com/kasmtech/KasmVNC/releases/download/v${KASMVNC_VERSION}/kasmvncserver_${codename}_${KASMVNC_VERSION}_${arch}.deb"
    local kasm_deb_tmp="/tmp/kasmvncserver_${codename}_${KASMVNC_VERSION}_${arch}.deb"

    local sudo_cmd=()
    local sudo_label=""
    if [ "$(id -u)" -ne 0 ]; then
        sudo_cmd=(sudo)
        sudo_label="sudo "
    fi

    local selkies_cmd=()
    if command -v uv >/dev/null 2>&1; then
        selkies_cmd=(uv pip install selkies)
    else
        selkies_cmd=(python3 -m pip install selkies)
    fi

    local do_kasm=0 do_selkies=0
    case "$WEB_BACKEND" in
        kasmvnc) do_kasm=1 ;;
        selkies) do_selkies=1 ;;
        both)    do_kasm=1; do_selkies=1 ;;
    esac

    echo "RGB MoCap Web Desktop Dependency Installer"
    echo "======================================================================"
    echo "  Backend target   : ${WEB_BACKEND}"
    echo "  OS codename/arch : ${codename} / ${arch}"
    echo "  KasmVNC version  : ${KASMVNC_VERSION}"
    echo "  Missing apt pkgs : $([ "${#missing_apt[@]}" -gt 0 ] && echo "${missing_apt[*]}" || echo "none")"
    echo "  Mode             : $([ "$DRY_RUN" -eq 1 ] && echo "DRY RUN (no changes)" || echo "INSTALL")"
    echo ""
    echo "Planned steps:"
    if [ "${#missing_apt[@]}" -gt 0 ]; then
        echo "  1. ${sudo_label}apt-get update && ${sudo_label}apt-get install -y --no-install-recommends ${missing_apt[*]}"
    else
        echo "  1. All required Ubuntu/Debian apt packages are already installed."
    fi
    if [ "$do_kasm" -eq 1 ]; then
        echo "  2. Lookup KasmVNC v${KASMVNC_VERSION} .deb asset for ${codename}/${arch} via:"
        echo "       ${kasm_api_url}"
        echo "     (fallback: ${kasm_fallback_url})"
        echo "     curl -fL --retry 3 -o ${kasm_deb_tmp} <resolved-kasmvnc-deb-url>"
        echo "     ${sudo_label}apt-get update && ${sudo_label}apt-get install -y --no-install-recommends ${kasm_deb_tmp}"
    fi
    if [ "$do_selkies" -eq 1 ]; then
        echo "  3. $(format_cmd "${selkies_cmd[@]}")"
    fi
    echo "======================================================================"

    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[rgbmocap-web] DRY RUN complete; no packages were installed."
        return 0
    fi

    if [ "$(id -u)" -ne 0 ] && ! command -v sudo >/dev/null 2>&1; then
        echo "[rgbmocap-web] Error: Root privileges or 'sudo' are required to install system packages." >&2
        exit 1
    fi

    if [ "$INSTALL_YES" -ne 1 ]; then
        if [ -t 0 ]; then
            local reply=""
            read -r -p "Proceed with installation? [y/N]: " reply
            case "${reply,,}" in
                y|yes) ;;
                *)
                    echo "[rgbmocap-web] Installation aborted."
                    exit 1
                    ;;
            esac
        else
            echo "[rgbmocap-web] Non-interactive shell: pass --yes to proceed or --dry-run to inspect planned commands." >&2
            exit 1
        fi
    fi

    if [ "${#missing_apt[@]}" -gt 0 ]; then
        if ! command -v apt-get >/dev/null 2>&1; then
            echo "[rgbmocap-web] Error: 'apt-get' not found. Install the listed packages using your distro package manager." >&2
            exit 1
        fi
        "${sudo_cmd[@]}" apt-get update
        "${sudo_cmd[@]}" apt-get install -y --no-install-recommends "${missing_apt[@]}"
    fi

    if [ "$do_kasm" -eq 1 ]; then
        if ! command -v apt-get >/dev/null 2>&1; then
            echo "[rgbmocap-web] Error: 'apt-get' not found; cannot install KasmVNC .deb." >&2
            exit 1
        fi
        local deb_url="" deb_file=""
        deb_url="$(resolve_kasmvnc_deb_url "$KASMVNC_VERSION" "$codename" "$arch")"
        deb_file="$(mktemp /tmp/kasmvncserver.XXXXXX.deb)"
        _INSTALL_DEB_TMP="$deb_file"
        trap 'rm -f "${_INSTALL_DEB_TMP:-}"' EXIT
        echo "[rgbmocap-web] Downloading KasmVNC from: ${deb_url}"
        curl -fL --retry 3 -o "$deb_file" "$deb_url"
        "${sudo_cmd[@]}" apt-get update
        "${sudo_cmd[@]}" apt-get install -y --no-install-recommends "$deb_file"
        rm -f "$deb_file"
        _INSTALL_DEB_TMP=""
        trap - EXIT
    fi

    if [ "$do_selkies" -eq 1 ]; then
        echo "[rgbmocap-web] Installing Selkies via: $(format_cmd "${selkies_cmd[@]}")"
        "${selkies_cmd[@]}"
    fi

    echo "[rgbmocap-web] Dependency installation complete. Verify with: ./scripts/web/rgbmocap-web.sh doctor"
    return 0
}

case "$SUBCOMMAND" in
    start)
        start_web
        ;;
    stop)
        stop_web
        ;;
    restart)
        stop_web
        start_web
        ;;
    status)
        status_web
        ;;
    passwd)
        if [ "$DRY_RUN" -eq 1 ]; then
            echo "[rgbmocap-web] DRY RUN: would update password in $PASSWD_FILE (and sync $KASMVNC_PASSWD_FILE if available)."
            exit 0
        fi
        ensure_password 1 0
        ;;
    doctor)
        doctor_web
        ;;
    install-deps)
        install_deps_web
        ;;
esac
