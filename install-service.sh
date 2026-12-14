#!/usr/bin/env bash
# Install (or remove) Pilot Curiosity as a systemd service so it starts at boot
# and restarts if it crashes.
#
#   sudo ./install-service.sh              install and start
#   sudo ./install-service.sh --uninstall  stop and remove
#   ./install-service.sh --dry-run         print the unit file without installing
#
# Options:
#   --user NAME   account the service runs as (default: whoever ran sudo)
#
# The service runs from the directory this script lives in, so move the project
# to its permanent home before installing.
set -eu

NAME=pilotcuriosity
UNIT="/etc/systemd/system/$NAME.service"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
ACTION=install

while [ $# -gt 0 ]; do
    case "$1" in
        --uninstall) ACTION=uninstall ;;
        --dry-run)   ACTION=dry-run ;;
        --user)      shift; RUN_USER="${1:?--user needs a name}" ;;
        -h|--help)   sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)           echo "Unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
    shift
done

PYTHON="$(command -v python3 || true)"

unit_file() {
    cat <<EOF
[Unit]
Description=Pilot Curiosity (nearest aircraft display)
# time-sync matters on a Pi with no clock: the active_start/active_end window uses local time
After=network-online.target time-sync.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$DIR
ExecStart=${PYTHON:-/usr/bin/python3} -u $DIR/server.py
Restart=on-failure
RestartSec=10

# The server only reads its own files and talks to the network, so lock the rest down.
# (If you set "port" below 1024, add: AmbientCapabilities=CAP_NET_BIND_SERVICE)
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
EOF
}

if [ "$ACTION" = dry-run ]; then
    unit_file
    exit 0
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo (it writes to /etc/systemd/system)." >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found: this script needs a systemd-based Linux." >&2
    exit 1
fi

if [ "$ACTION" = uninstall ]; then
    systemctl disable --now "$NAME" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    echo "Removed $NAME service."
    exit 0
fi

# --- install
[ -n "$PYTHON" ] || { echo "python3 not found." >&2; exit 1; }
id "$RUN_USER" >/dev/null 2>&1 || { echo "No such user: $RUN_USER" >&2; exit 1; }
if [ ! -f "$DIR/config.json" ]; then
    echo "No $DIR/config.json yet. Copy config.example.json to config.json and set lat/lon first." >&2
    exit 1
fi

unit_file > "$UNIT"
systemctl daemon-reload
systemctl enable --now "$NAME"

echo "Installed and started $NAME (runs as $RUN_USER from $DIR)."
echo "  status:  systemctl status $NAME"
echo "  logs:    journalctl -u $NAME -f"
echo "  restart: sudo systemctl restart $NAME   (after editing config.json)"
