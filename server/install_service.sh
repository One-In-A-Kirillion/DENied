#!/bin/sh
# installs the dashboard server as a systemd user service (run it on pi-server, as the
# user the server should run as, no sudo). it starts at boot, even with nobody logged
# in, and comes back by itself if it dies.
#   server/install_service.sh            install (or update) it and (re)start it
#   server/install_service.sh --remove   stop it and take it out
#
# afterwards:
#   systemctl --user status denied-server
#   journalctl --user-unit=denied-server -f    what it prints
#   systemctl --user restart denied-server     after a git pull
# settings (SYNC_INTERVAL etc., see server/server.py) go in ~/.config/denied-server.env,
# one NAME=value per line, then restart it.

set -u
cd "$(dirname "$0")/.." || exit 1
ROOT=$(pwd)
UNIT=denied-server.service
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user

if [ "${1:-}" = "--remove" ]; then
    systemctl --user disable --now "$UNIT" 2>/dev/null
    rm -f "$UNIT_DIR/$UNIT"
    systemctl --user daemon-reload
    echo "install_service.sh: removed. lingering is still on (loginctl disable-linger to undo)"
    exit 0
fi

if [ ! -x .venv/bin/python ]; then
    echo "install_service.sh: no .venv yet, run ./setup.sh first" >&2
    exit 1
fi

# a user service can't wait for tailscale (that's a system service), so server.py
# keeps retrying the tailscale address on its own instead
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/$UNIT" <<EOF
[Unit]
Description=DENied dashboard server
# never stop restarting it
StartLimitIntervalSec=0

[Service]
ExecStart=$ROOT/run.sh server
EnvironmentFile=-%h/.config/denied-server.env
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload || exit 1
systemctl --user enable "$UNIT" || exit 1
systemctl --user restart "$UNIT" || exit 1
# lingering = this user's services start at boot instead of at the first login
if ! loginctl enable-linger "$(id -un)"; then
    echo "install_service.sh: couldn't turn on lingering, so it won't start until you log in." >&2
    echo "    fix: sudo loginctl enable-linger $(id -un)" >&2
fi
echo "install_service.sh: installed and started. check it with: systemctl --user status denied-server"
