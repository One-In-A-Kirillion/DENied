#!/bin/sh
# removes what setup.sh and the alarm created on this machine.
# it never touches the source code, the git history, or the files git tracks.
#
#   ./uninstall.sh            ask before removing each thing
#   ./uninstall.sh --dry-run  only show what would be removed
#   ./uninstall.sh --yes      remove everything without asking
#
# things it asks about (they're your data, so you decide):
#   .venv/                 the python environment (about 6 GB, rebuild with ./setup.sh)
#   src/cards.json         the allowed rfid cards (deleting it locks everyone out)
#   src/schedule.json      the arming schedule
#   src/detection.jpg      the last photo from test_camera.py
#   server/server.json     the dashboard server's last alarm state and commands
#   clips/, server/clips/  recorded clips (the alarm's and the server's)
#   helper/.venv, helper/models   the laptop helper's python environment and its yolo11x model
#
# always removed (regenerated automatically):
#   __pycache__/ folders, and leftover *.tmp files from saving cards/schedule
#
# not removed: this script, the other .sh files, requirements.txt, the git repo,
# and anything system-wide (apt packages like mpg123, raspi-config settings, env vars
# like NTFY_TOPIC), the dashboard server's service (server/install_service.sh --remove), or
# ollama and its models (see helper/setup.sh). those are yours to undo by hand.

set -u

ROOT=$(cd "$(dirname "$0")" && pwd)
if [ -z "$ROOT" ] || [ "$ROOT" = "/" ]; then
    echo "uninstall.sh: refusing to run from '$ROOT'" >&2
    exit 1
fi

DRY=0
YES=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY=1 ;;
        --yes) YES=1 ;;
        -h|--help)
            sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "uninstall.sh: unknown option '$arg' (try --help)" >&2; exit 1 ;;
    esac
done

# asks yes/no. --yes says yes to everything.
ask() {
    [ "$YES" = 1 ] && return 0
    printf "%s [y/N] " "$1"
    read -r answer
    case "$answer" in
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

# removes one path (file or folder), or just reports it in dry-run mode
remove() {
    if [ "$DRY" = 1 ]; then
        echo "would remove: $1"
        return
    fi
    rm -rf -- "$1" && echo "removed: $1"
}

# one item the user decides on
ask_remove() {
    [ -e "$1" ] || return 0
    if [ "$DRY" = 1 ]; then
        echo "would ask about: $1 ($2)"
        return
    fi
    if ask "remove $1? ($2)"; then
        remove "$1"
    else
        echo "kept: $1"
    fi
}

# things that are always safe to delete
find "$ROOT" \( -path "$ROOT/.venv" -o -path "$ROOT/.git" \) -prune -o \
    \( -name __pycache__ -type d -print \) 2>/dev/null | while IFS= read -r dir; do
    remove "$dir"
done
find "$ROOT/src" "$ROOT/server" -maxdepth 1 -name '*.tmp' -type f 2>/dev/null | while IFS= read -r tmp; do
    remove "$tmp"
done

ask_remove "$ROOT/.venv" "python environment, rebuild with ./setup.sh"
ask_remove "$ROOT/src/cards.json" "allowed cards, deleting locks everyone out"
ask_remove "$ROOT/src/schedule.json" "arming schedule"
ask_remove "$ROOT/src/detection.jpg" "last photo from test_camera.py"
ask_remove "$ROOT/server/server.json" "dashboard server's last alarm state and commands"
ask_remove "$ROOT/clips" "the alarm's recorded clips"
ask_remove "$ROOT/server/clips" "the server's copies of the clips, and the check results"
ask_remove "$ROOT/helper/.venv" "the helper's python environment, rebuild with helper/setup.sh"
ask_remove "$ROOT/helper/models" "the helper's yolo11x model, made again by helper/setup.sh"

if [ "$DRY" = 1 ]; then
    echo "(dry run: nothing was removed)"
else
    echo "done. system-wide things (apt packages, raspi-config, NTFY_* env vars) were not touched."
fi
