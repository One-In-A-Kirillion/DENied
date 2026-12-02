#!/bin/sh
# runs the alarm (src/main.py) with the project's venv
#   ./run.sh                              the alarm
#   ./run.sh test_card_reader.py --button-pin 26   any other runner in src/, with its args
#   ./run.sh server                       the dashboard server (server/server.py, for pi-server)
#   ./run.sh helper                       the inference helper (helper/helper.py, for the laptop)
# put NTFY_TOPIC etc. in your environment first (see README)

cd "$(dirname "$0")/src" || exit 1

# use the venv if it's there, otherwise whatever python3 is on the path
if [ -x ../.venv/bin/python ]; then
    PY=../.venv/bin/python
else
    PY=python3
fi

# on the pi, gpiozero should use lgpio (apt: python3-lgpio). RPi.GPIO's edge detection
# fails on the pi 4 with trixie, so only switch when lgpio is actually there
if "$PY" -c 'import lgpio' 2>/dev/null; then
    export GPIOZERO_PIN_FACTORY=lgpio
fi

# the server lives in server/ but shares code with the alarm (tailnet.py, later notif.py)
if [ "$1" = "server" ]; then
    shift
    cd ../server || exit 1
    export PYTHONPATH=../src
    exec "$PY" server.py "$@"
fi

# the helper has its own venv (gpu onnxruntime, see helper/setup.sh) and uses the server's clip check
if [ "$1" = "helper" ]; then
    shift
    cd ../helper || exit 1
    if [ ! -x .venv/bin/python ]; then
        echo "run.sh: no helper/.venv yet, run helper/setup.sh first" >&2
        exit 1
    fi
    export PYTHONPATH=../src:../server
    exec .venv/bin/python helper.py "$@"
fi

SCRIPT=${1:-main.py}
[ $# -gt 0 ] && shift

if [ ! -f "$SCRIPT" ]; then
    echo "run.sh: no such script in src/: $SCRIPT" >&2
    exit 1
fi

exec "$PY" "$SCRIPT" "$@"
