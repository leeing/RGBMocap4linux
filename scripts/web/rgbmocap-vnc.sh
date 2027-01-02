#!/usr/bin/env bash
# RGB MoCap VNC Desktop Launcher (macOS Screen Sharing RFB 3.3 / 3.889 + noVNC compatible)
# Provides an isolated Xtigervnc + Openbox + Clipboard + OpenGL >= 4.3 Core session.
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
ROOT="$(cd "$(dirname "$SCRIPT_PATH")/../.." && pwd)"

VNC_DIR="${VNC_DIR:-$HOME/.vnc}"
VNC_PASSWD_FILE="${VNC_PASSWD_FILE:-$VNC_DIR/passwd}"
VNC_DISPLAY="${VNC_DISPLAY:-:1}"
VNC_GEOMETRY="${VNC_GEOMETRY:-1920x1080}"
VNC_DEPTH="${VNC_DEPTH:-24}"
VNC_PIXELFORMAT="${VNC_PIXELFORMAT:-rgb888}"
VNC_ACCEPT_RESIZE="${VNC_ACCEPT_RESIZE:-0}"
VNC_LOCALHOST="${VNC_LOCALHOST:-1}"
VNC_GL_DRIVER="${VNC_GL_DRIVER:-auto}"
VNC_AUTORESTART="${VNC_AUTORESTART:-on-crash}"
VNC_WEB="${VNC_WEB:-auto}"
LAUNCH_APP=1

usage() {
    cat <<'EOF'
Usage: ./scripts/web/rgbmocap-vnc.sh [start|stop|restart|status|passwd] [options] [-- <rgbmocap.sh args>]

Subcommands:
  start      Start Xtigervnc, Openbox, clipboard sync, noVNC web bridge, and RGB MoCap (default)
  stop       Stop the VNC desktop session, web bridge, and child processes cleanly
  restart    Stop and start the VNC desktop session
  status     Show live VNC/noVNC servers, OpenGL renderer, window state, and macOS URLs
  passwd     Set or update the VNC password (uses VNC_PASSWORD env or prompts)

Options:
  --localhost          Bind VNC and noVNC strictly to 127.0.0.1 (SSH tunnel only)
  --listen-all         Bind VNC and noVNC to 0.0.0.0 (direct LAN / Tailscale + localhost, protected by VncAuth)
  --display :N         X11 display number (default: :1)
  --port PORT          TCP RFB port (default: 5900 + display number, e.g. 5901)
  --web-port PORT      noVNC HTTP/WebSocket port (default: 6079 + display number, e.g. 6080)
  --no-web             Disable the optional noVNC / websockify browser endpoint
  --geometry WxH       Desktop resolution (default: 1920x1080)
  --no-app             Start VNC + Openbox desktop without auto-launching RGB MoCap
  -h, --help           Show this help message

Environment overrides:
  VNC_PASSWORD         8-char classic VNC password (generated randomly on first setup if unset)
  VNC_LOCALHOST        1 (default: bind 127.0.0.1 for SSH tunnel) | 0 (0.0.0.0) | auto (0.0.0.0 only on private/Tailscale hosts)
  VNC_GEOMETRY         Default: 1920x1080
  VNC_DEPTH            Default: 24 (required by macOS Screen Sharing.app)
  VNC_PIXELFORMAT      Default: rgb888 (32bpp true-color matching Apple Screen Sharing)
  VNC_ACCEPT_RESIZE    Default: 0 (locks 1920x1080 against ExtendedDesktopSize quirks on macOS)
  VNC_WEB              auto (default: start websockify+noVNC if installed) | 1 | 0
  VNC_WEB_PORT         Default: 6080 (for :1)
  VNC_GL_DRIVER        auto (default: d3d12 GPU GL 4.6 on WSL2, Mesa GL 4.5+ elsewhere) | d3d12 | llvmpipe
  VNC_AUTORESTART      on-crash (default) | always | never
EOF
}

SUBCOMMAND="start"
if [ $# -gt 0 ]; then
    case "$1" in
        start|stop|restart|status|passwd)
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
        --localhost)
            VNC_LOCALHOST="1"
            shift
            ;;
        --listen-all)
            VNC_LOCALHOST="0"
            shift
            ;;
        --display)
            VNC_DISPLAY="${2:?--display requires a value like :1}"
            shift 2
            ;;
        --port)
            VNC_PORT="${2:?--port requires a TCP port like 5901}"
            shift 2
            ;;
        --web-port)
            VNC_WEB_PORT="${2:?--web-port requires a TCP port like 6080}"
            shift 2
            ;;
        --no-web)
            VNC_WEB="0"
            shift
            ;;
        --geometry)
            VNC_GEOMETRY="${2:?--geometry requires WxH like 1920x1080}"
            shift 2
            ;;
        --no-app)
            LAUNCH_APP=0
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
            echo "[rgbmocap-vnc] Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "$VNC_DISPLAY" in
    :[0-9]*) DISPLAY_NUM="${VNC_DISPLAY#:}" ;;
    [0-9]*)  DISPLAY_NUM="$VNC_DISPLAY"; VNC_DISPLAY=":$DISPLAY_NUM" ;;
    *)       echo "[rgbmocap-vnc] Invalid VNC_DISPLAY '$VNC_DISPLAY' (expected e.g. :1)" >&2; exit 2 ;;
esac

VNC_PORT="${VNC_PORT:-$((5900 + DISPLAY_NUM))}"
VNC_WEB_PORT="${VNC_WEB_PORT:-$((6079 + DISPLAY_NUM))}"
XVNC_PID_FILE="$VNC_DIR/rgbmocap-xvnc-${DISPLAY_NUM}.pid"
SUP_PID_FILE="$VNC_DIR/rgbmocap-supervisor-${DISPLAY_NUM}.pid"
NOVNC_PID_FILE="$VNC_DIR/rgbmocap-novnc-${DISPLAY_NUM}.pid"
XVNC_LOG="$VNC_DIR/rgbmocap-xvnc-${DISPLAY_NUM}.log"
SESSION_LOG="$VNC_DIR/rgbmocap-session-${DISPLAY_NUM}.log"
APP_LOG="$VNC_DIR/rgbmocap-app-${DISPLAY_NUM}.log"
NOVNC_LOG="$VNC_DIR/rgbmocap-novnc-${DISPLAY_NUM}.log"
OB_RC="$VNC_DIR/rgbmocap-openbox-rc.xml"
OB_MENU="$VNC_DIR/rgbmocap-openbox-menu.xml"

ensure_vnc_dir() {
    mkdir -p "$VNC_DIR"
    chmod 700 "$VNC_DIR"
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
    done < <(ip -4 -o addr show up scope global 2>/dev/null | awk '{print $4}')
    return 1
}

resolve_localhost_flag() {
    case "${VNC_LOCALHOST,,}" in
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
            echo "[rgbmocap-vnc] Invalid VNC_LOCALHOST='$VNC_LOCALHOST' (use auto, 1, or 0)" >&2
            exit 2
            ;;
    esac
}

ensure_password() {
    local force_update="${1:-0}"
    ensure_vnc_dir
    if ! command -v vncpasswd >/dev/null 2>&1; then
        echo "[rgbmocap-vnc] Error: 'vncpasswd' not found. Install tigervnc-tools." >&2
        exit 1
    fi
    if [ -n "${VNC_PASSWORD:-}" ]; then
        printf '%s\n' "$VNC_PASSWORD" | vncpasswd -f > "$VNC_PASSWD_FILE"
        chmod 600 "$VNC_PASSWD_FILE"
        if [ "$force_update" -eq 1 ]; then
            echo "[rgbmocap-vnc] Updated VNC password in $VNC_PASSWD_FILE from VNC_PASSWORD."
        fi
        return 0
    fi
    if [ "$force_update" -eq 1 ]; then
        if [ -t 0 ]; then
            vncpasswd "$VNC_PASSWD_FILE"
            chmod 600 "$VNC_PASSWD_FILE"
            echo "[rgbmocap-vnc] Updated VNC password in $VNC_PASSWD_FILE."
            return 0
        else
            echo "[rgbmocap-vnc] Non-interactive shell: pass VNC_PASSWORD='<password>' ./scripts/web/rgbmocap-vnc.sh passwd" >&2
            exit 1
        fi
    fi
    if [ ! -s "$VNC_PASSWD_FILE" ]; then
        local gen_pass=""
        if command -v python3 >/dev/null 2>&1; then
            gen_pass="$(python3 -c 'import secrets, string; alpha = string.ascii_letters + string.digits; print("".join(secrets.choice(alpha) for _ in range(8)))')"
        else
            gen_pass="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 8)"
        fi
        printf '%s\n' "$gen_pass" | vncpasswd -f > "$VNC_PASSWD_FILE"
        chmod 600 "$VNC_PASSWD_FILE"
        echo "[rgbmocap-vnc] Initialized one-time VNC password ('$gen_pass') in $VNC_PASSWD_FILE"
        echo "[rgbmocap-vnc] Change it anytime with: ./scripts/web/rgbmocap-vnc.sh passwd"
    else
        chmod 600 "$VNC_PASSWD_FILE"
    fi
}

prepare_gl_env() {
    if [ -e /dev/dxg ] && [ -d /usr/lib/wsl/lib ]; then
        case ":${LD_LIBRARY_PATH:-}:" in
            *":/usr/lib/wsl/lib:"*) ;;
            *) export LD_LIBRARY_PATH="/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
        esac
    fi
    case "${VNC_GL_DRIVER,,}" in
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
            export GALLIUM_DRIVER="$VNC_GL_DRIVER"
            ;;
    esac
}

write_openbox_config() {
    ensure_vnc_dir
    cat > "$OB_MENU" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<openbox_menu xmlns="http://openbox.org/"
        xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
        xsi:schemaLocation="http://openbox.org/ file:///usr/share/openbox/menu.xsd">
<menu id="root-menu" label="RGB MoCap Desktop">
  <item label="Launch RGB MoCap">
    <action name="Execute">
      <command>/bin/bash -lc 'cd "$ROOT" &amp;&amp; exec ./scripts/run/rgbmocap.sh &gt;&gt;"$APP_LOG" 2&gt;&amp;1'</command>
    </action>
  </item>
  <item label="Terminal (RGBMocap4linux)">
    <action name="Execute">
      <command>xterm -fa "Noto Sans Mono CJK SC" -fs 11 -bg "#181a1f" -fg "#e6e6e6" -title "RGBMocap4linux Shell" -e /bin/bash -lc 'cd "$ROOT" &amp;&amp; exec /bin/bash'</command>
    </action>
  </item>
  <item label="Run System Doctor">
    <action name="Execute">
      <command>xterm -fa "Noto Sans Mono CJK SC" -fs 11 -bg "#181a1f" -fg "#e6e6e6" -title "RGB MoCap Doctor" -e /bin/bash -lc 'cd "$ROOT" &amp;&amp; ./scripts/run/rgbmocap-cli.sh doctor; echo; read -rp "Press Enter to close..."'</command>
    </action>
  </item>
  <separator />
  <item label="Reconfigure Openbox">
    <action name="Reconfigure" />
  </item>
  <item label="Restart Openbox">
    <action name="Restart" />
  </item>
</menu>
</openbox_menu>
EOF

    if [ -f /etc/xdg/openbox/rc.xml ]; then
        "$ROOT/runtime/bin/python" -I -X utf8 -c '
import sys
from pathlib import Path
src = Path("/etc/xdg/openbox/rc.xml").read_text(encoding="utf-8")
menu_path, dst_path = sys.argv[1], sys.argv[2]
src = src.replace("<file>/var/lib/openbox/debian-menu.xml</file>", "")
src = src.replace("<file>menu.xml</file>", f"<file>{menu_path}</file>")
rule = """
  <application title="RGB MoCap*" type="normal">
    <maximized>true</maximized>
    <focus>yes</focus>
  </application>
</applications>"""
if "</applications>" in src:
    src = src.replace("</applications>", rule, 1)
Path(dst_path).write_text(src, encoding="utf-8")
' "$OB_MENU" "$OB_RC"
    fi
}

pid_alive() {
    local pid_file="$1"
    if [ -f "$pid_file" ]; then
        local pid
        pid="$(cat "$pid_file" 2>/dev/null || true)"
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
    fi
    return 1
}

find_xvnc_pid() {
    local pid
    if pid="$(pid_alive "$XVNC_PID_FILE")"; then
        echo "$pid"
        return 0
    fi
    pgrep -f "Xtigervnc ${VNC_DISPLAY}( |$)" | head -n 1 || true
}

find_novnc_pid() {
    local pid
    if pid="$(pid_alive "$NOVNC_PID_FILE")"; then
        echo "$pid"
        return 0
    fi
    pgrep -f "websockify.*:${VNC_WEB_PORT} 127\\.0\\.0\\.1:${VNC_PORT}" | head -n 1 || true
}

start_novnc_if_enabled() {
    local localhost_num="$1"
    case "${VNC_WEB,,}" in
        0|no|false|off)
            return 0
            ;;
        1|yes|true|on)
            if ! command -v websockify >/dev/null 2>&1 || [ ! -d /usr/share/novnc ]; then
                echo "[rgbmocap-vnc] Warning: VNC_WEB=1 requested, but websockify or /usr/share/novnc is not installed." >&2
                return 0
            fi
            ;;
        auto|"")
            if ! command -v websockify >/dev/null 2>&1 || [ ! -d /usr/share/novnc ]; then
                return 0
            fi
            ;;
        *)
            echo "[rgbmocap-vnc] Invalid VNC_WEB='$VNC_WEB' (use auto, 1, or 0)" >&2
            exit 2
            ;;
    esac

    local existing_wpid
    existing_wpid="$(find_novnc_pid)"
    if [ -n "$existing_wpid" ] && kill -0 "$existing_wpid" 2>/dev/null; then
        return 0
    fi

    local web_bind="0.0.0.0"
    if [ "$localhost_num" = "1" ]; then
        web_bind="127.0.0.1"
    fi

    : > "$NOVNC_LOG"
    setsid websockify \
        --web=/usr/share/novnc \
        --heartbeat=30 \
        "${web_bind}:${VNC_WEB_PORT}" \
        "127.0.0.1:${VNC_PORT}" \
        </dev/null >>"$NOVNC_LOG" 2>&1 &
    echo "$!" > "$NOVNC_PID_FILE"
    sleep 0.3
}

print_connection_info() {
    local bind_addr="0.0.0.0"
    if ss -tln 2>/dev/null | awk '{print $4}' | grep -qx "127.0.0.1:${VNC_PORT}"; then
        bind_addr="127.0.0.1"
    fi

    local ts_ip="" lan_ip="" host_name novnc_pid=""
    host_name="$(hostname 2>/dev/null || echo localhost)"
    novnc_pid="$(find_novnc_pid)"
    if command -v tailscale >/dev/null 2>&1; then
        ts_ip="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
    fi
    if [ -z "$ts_ip" ] && command -v ip >/dev/null 2>&1; then
        ts_ip="$(ip -4 -o addr show dev tailscale0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n 1 || true)"
    fi
    if command -v ip >/dev/null 2>&1; then
        lan_ip="$(ip -4 -o addr show dev eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n 1 || true)"
    fi

    echo "----------------------------------------------------------------------"
    echo "RGB MoCap VNC Desktop Ready (macOS Screen Sharing + noVNC Web Ready)"
    echo "  Display / Port : ${VNC_DISPLAY} -> TCP ${bind_addr}:${VNC_PORT} (${VNC_GEOMETRY}, ${VNC_DEPTH}-bit ${VNC_PIXELFORMAT})"
    if [ -n "$novnc_pid" ] && kill -0 "$novnc_pid" 2>/dev/null; then
        echo "  noVNC Web Port : TCP ${bind_addr}:${VNC_WEB_PORT} -> 127.0.0.1:${VNC_PORT}"
    fi
    echo "  VNC Password   : ${VNC_PASSWD_FILE} (VNC password — NOT SSH password; reset via ./scripts/web/rgbmocap-vnc.sh passwd)"
    echo ""
    echo "Connect from MacBook:"
    if [ "$bind_addr" = "0.0.0.0" ] && [ -n "$ts_ip" ]; then
        echo "  1) Native macOS (Finder -> Cmd+K) : vnc://${ts_ip}:${VNC_PORT}"
        if [ -n "$novnc_pid" ] && kill -0 "$novnc_pid" 2>/dev/null; then
            echo "  2) Browser Instant Access (noVNC) : http://${ts_ip}:${VNC_WEB_PORT}/vnc.html?autoconnect=true&resize=scale"
        fi
    fi
    if [ "$bind_addr" = "0.0.0.0" ] && [ -n "$lan_ip" ]; then
        echo "  *) Direct WSL2 / LAN IP           : vnc://${lan_ip}:${VNC_PORT}"
    fi
    local ssh_target="${ts_ip:-${lan_ip:-<server-ip>}}"
    echo "  *) Via SSH Tunnel (any network)   : ssh -L ${VNC_PORT}:127.0.0.1:${VNC_PORT} -L ${VNC_WEB_PORT}:127.0.0.1:${VNC_WEB_PORT} root@${ssh_target}"
    echo "                                      then Cmd+K -> vnc://127.0.0.1:${VNC_PORT}"
    echo "----------------------------------------------------------------------"
}

stop_vnc() {
    local stopped=0
    local wpid
    wpid="$(find_novnc_pid)"
    if [ -n "$wpid" ] && kill -0 "$wpid" 2>/dev/null; then
        kill -TERM "-$wpid" 2>/dev/null || kill -TERM "$wpid" 2>/dev/null || true
        stopped=1
    fi
    rm -f "$NOVNC_PID_FILE"

    if [ -f "$SUP_PID_FILE" ]; then
        local spid
        spid="$(cat "$SUP_PID_FILE" 2>/dev/null || true)"
        if [ -n "$spid" ] && kill -0 "$spid" 2>/dev/null; then
            kill -TERM "-$spid" 2>/dev/null || kill -TERM "$spid" 2>/dev/null || true
            stopped=1
        fi
        rm -f "$SUP_PID_FILE"
    fi

    local xpid
    xpid="$(find_xvnc_pid)"
    if [ -n "$xpid" ] && kill -0 "$xpid" 2>/dev/null; then
        kill -TERM "$xpid" 2>/dev/null || true
        for _ in $(seq 1 25); do
            kill -0 "$xpid" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 "$xpid" 2>/dev/null; then
            kill -KILL "$xpid" 2>/dev/null || true
        fi
        stopped=1
    fi
    rm -f "$XVNC_PID_FILE"

    if [ "$stopped" -eq 1 ]; then
        echo "[rgbmocap-vnc] Stopped VNC session on ${VNC_DISPLAY} (RFB ${VNC_PORT}, Web ${VNC_WEB_PORT})."
    else
        echo "[rgbmocap-vnc] No active VNC session on ${VNC_DISPLAY}."
    fi
}

start_vnc() {
    if ! command -v Xtigervnc >/dev/null 2>&1; then
        echo "[rgbmocap-vnc] Error: 'Xtigervnc' not found. Install tigervnc-standalone-server." >&2
        exit 1
    fi
    if ! command -v openbox >/dev/null 2>&1; then
        echo "[rgbmocap-vnc] Error: 'openbox' not found. Install openbox." >&2
        exit 1
    fi

    ensure_password 0
    prepare_gl_env
    write_openbox_config

    local localhost_num
    localhost_num="$(resolve_localhost_flag)"

    local existing_pid
    existing_pid="$(find_xvnc_pid)"
    if [ -n "$existing_pid" ] && kill -0 "$existing_pid" 2>/dev/null; then
        start_novnc_if_enabled "$localhost_num"
        echo "[rgbmocap-vnc] VNC session already running on ${VNC_DISPLAY} (PID ${existing_pid})."
        print_connection_info
        return 0
    fi

    # Ensure sticky bit on /tmp/.X11-unix when writable (WSL2 mounts it ro from /mnt/wslg;
    # Xtigervnc automatically serves @/tmp/.X11-unix/X<N> abstract socket in that case).
    if [ -d /tmp/.X11-unix ] && [ -w /tmp/.X11-unix ]; then
        chmod 1777 /tmp/.X11-unix 2>/dev/null || true
    fi

    local host_label
    host_label="$(hostname 2>/dev/null || echo linux)"

    : > "$XVNC_LOG"
    : > "$SESSION_LOG"

    # macOS Screen Sharing.app compatibility notes:
    # - macOS Screen Sharing client uses a 2-socket RFB 003.003 probe-then-auth handshake;
    #   default TigerVNC UseBlacklist=1 (BlacklistThreshold=5) counts unauthenticated probe
    #   closes toward blacklisting and then replies with sec_type=0 ("Too many security failures"),
    #   which macOS displays as "incompatible with this version of Screen Sharing".
    # - -UseBlacklist=0 prevents false blacklisting on macOS probe sockets.
    # - -AcceptSetDesktopSize=0 avoids ExtendedDesktopSize resize glitches on Retina Macs.
    # - -depth 24 -pixelformat rgb888 matches Apple's native 32bpp/24-depth BGRX pixel format.
    setsid Xtigervnc "$VNC_DISPLAY" \
        -geometry "$VNC_GEOMETRY" \
        -depth "$VNC_DEPTH" \
        -pixelformat "$VNC_PIXELFORMAT" \
        -rfbport "$VNC_PORT" \
        -rfbauth "$VNC_PASSWD_FILE" \
        -SecurityTypes VncAuth \
        -UseBlacklist=0 \
        -AlwaysShared \
        -DisconnectClients=0 \
        -AcceptSetDesktopSize="$VNC_ACCEPT_RESIZE" \
        -localhost="$localhost_num" \
        +iglx \
        -desktop "RGB MoCap (${host_label}${VNC_DISPLAY})" \
        </dev/null >>"$XVNC_LOG" 2>&1 &
    local xpid=$!
    echo "$xpid" > "$XVNC_PID_FILE"

    local ready=0
    for _ in $(seq 1 50); do
        if ! kill -0 "$xpid" 2>/dev/null; then
            echo "[rgbmocap-vnc] Error: Xtigervnc exited early. Log output:" >&2
            cat "$XVNC_LOG" >&2
            exit 1
        fi
        if DISPLAY="$VNC_DISPLAY" xdpyinfo >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 0.1
    done
    if [ "$ready" -ne 1 ]; then
        echo "[rgbmocap-vnc] Error: Timed out waiting for X11 display ${VNC_DISPLAY}." >&2
        cat "$XVNC_LOG" >&2
        exit 1
    fi

    start_novnc_if_enabled "$localhost_num"

    # Launch session supervisor in its own process group (manages Openbox, clipboard, and RGBMoCap)
    setsid /bin/bash -c '
        set -u
        export DISPLAY="'"$VNC_DISPLAY"'"
        export QT_QPA_PLATFORM=xcb
        export LANG="${LANG:-C.UTF-8}"
        export LC_ALL="${LC_ALL:-C.UTF-8}"

        xsetroot -solid "#1b1e23" 2>/dev/null || true

        if command -v vncconfig >/dev/null 2>&1; then
            vncconfig -display "$DISPLAY" -nowin >/dev/null 2>&1 &
        fi
        if command -v autocutsel >/dev/null 2>&1; then
            autocutsel -fork >/dev/null 2>&1 || true
            autocutsel -selection PRIMARY -fork >/dev/null 2>&1 || true
        fi

        if [ -f "'"$OB_RC"'" ]; then
            openbox --sm-disable --config-file "'"$OB_RC"'" >>"'"$SESSION_LOG"'" 2>&1 &
        else
            openbox --sm-disable >>"'"$SESSION_LOG"'" 2>&1 &
        fi
        OB_PID=$!

        if [ "'"$LAUNCH_APP"'" -eq 1 ]; then
            crashes=0
            while kill -0 '"$xpid"' 2>/dev/null; do
                echo "[$(date -Is)] Launching RGB MoCap on $DISPLAY..." >>"'"$APP_LOG"'"
                (cd "'"$ROOT"'" && ./scripts/run/rgbmocap.sh "$@") >>"'"$APP_LOG"'" 2>&1
                rc=$?
                echo "[$(date -Is)] RGB MoCap exited with code $rc" >>"'"$APP_LOG"'"
                case "'"$VNC_AUTORESTART"'" in
                    always)
                        sleep 1.5
                        ;;
                    on-crash)
                        if [ "$rc" -eq 0 ]; then
                            break
                        fi
                        crashes=$((crashes + 1))
                        if [ "$crashes" -ge 5 ]; then
                            echo "[$(date -Is)] Too many non-zero exits ($crashes); keeping desktop open." >>"'"$APP_LOG"'"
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
    ' _ "${APP_ARGS[@]}" </dev/null >>"$SESSION_LOG" 2>&1 &
    echo "$!" > "$SUP_PID_FILE"

    # Wait briefly so Openbox and RGB MoCap initialize cleanly
    sleep 1.5
    print_connection_info
}

status_vnc() {
    local xpid wpid
    xpid="$(find_xvnc_pid)"
    if [ -z "$xpid" ] || ! kill -0 "$xpid" 2>/dev/null; then
        echo "[rgbmocap-vnc] Status: STOPPED (no Xtigervnc on ${VNC_DISPLAY} / port ${VNC_PORT})"
        return 1
    fi

    wpid="$(find_novnc_pid)"
    if [ -n "$wpid" ] && kill -0 "$wpid" 2>/dev/null; then
        echo "[rgbmocap-vnc] Status: RUNNING (Xtigervnc PID ${xpid} on ${VNC_DISPLAY}, noVNC/websockify PID ${wpid} on :${VNC_WEB_PORT})"
    else
        echo "[rgbmocap-vnc] Status: RUNNING (Xtigervnc PID ${xpid} on ${VNC_DISPLAY})"
    fi
    ss -tlnp 2>/dev/null | grep -E ":(${VNC_PORT}|${VNC_WEB_PORT})\b" | sed 's/^/  Socket : /' || true

    prepare_gl_env
    if command -v glxinfo >/dev/null 2>&1; then
        DISPLAY="$VNC_DISPLAY" glxinfo -B 2>/dev/null | grep -E "OpenGL renderer string|OpenGL core profile version string|Max core profile version|Accelerated" | sed 's/^/  GLX    : /' || true
    fi
    if command -v xwininfo >/dev/null 2>&1; then
        DISPLAY="$VNC_DISPLAY" xwininfo -root -tree 2>/dev/null | grep -E "RGB MoCap|Openbox" | sed 's/^/  Window : /' || true
    fi
    print_connection_info
}

case "$SUBCOMMAND" in
    start)
        start_vnc
        ;;
    stop)
        stop_vnc
        ;;
    restart)
        stop_vnc
        start_vnc
        ;;
    status)
        status_vnc
        ;;
    passwd)
        ensure_password 1
        ;;
esac
