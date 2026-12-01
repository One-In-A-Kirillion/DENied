#!/bin/sh
# runs the alarm (src/main.py) with the project's venv
#   ./run.sh                              the alarm
#   ./run.sh test_card_reader.py --button-pin 26   any other runner in src/, with its args
# put NTFY_TOPIC etc. in your environment first (see README)

cd "$(dirname "$0")/src" || exit 1

# use the venv if it's there, otherwise whatever python3 is on the path
if [ -x ../.venv/bin/python ]; then
    PY=../.venv/bin/python
else
    PY=python3
fi

SCRIPT=${1:-main.py}
[ $# -gt 0 ] && shift

if [ ! -f "$SCRIPT" ]; then
    echo "run.sh: no such script in src/: $SCRIPT" >&2
    exit 1
fi

exec "$PY" "$SCRIPT" "$@"
