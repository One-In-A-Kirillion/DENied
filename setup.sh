#!/bin/sh
# builds the project's python environment (.venv) from requirements.txt
#   ./setup.sh          make .venv if it isn't there, then install/update everything
#   ./setup.sh --fresh  delete .venv first and rebuild it from scratch
# afterwards ./run.sh uses it automatically. same script on the laptop and the pi.

cd "$(dirname "$0")" || exit 1

if [ "$1" = "--fresh" ]; then
    echo "setup.sh: removing the old .venv"
    rm -rf .venv
fi

# the code needs python 3.10+ (match statements, "X | None" types), and onnxruntime has no
# build for 3.15 yet. use python3 if it fits, otherwise any other version that's installed
PYTHON=""
for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if "$candidate" -c 'import sys; sys.exit(not (3, 10) <= sys.version_info[:2] <= (3, 14))' 2>/dev/null; then
        PYTHON=$candidate
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "setup.sh: python 3.10 to 3.14 is needed, but python3 is $(python3 --version 2>&1)" >&2
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "setup.sh: making .venv"
    # on the pi, lgpio and picamera2 come from apt (python3-lgpio, python3-picamera2), so the
    # venv has to see system packages. elsewhere a normal venv is cleaner
    VENV_FLAGS=""
    if "$PYTHON" -c 'import lgpio' 2>/dev/null || "$PYTHON" -c 'import picamera2' 2>/dev/null; then
        VENV_FLAGS="--system-site-packages"
    fi
    if ! "$PYTHON" -m venv $VENV_FLAGS .venv; then
        echo "setup.sh: couldn't make .venv. on the pi run: sudo apt install python3-venv python3-dev build-essential python3-lgpio python3-picamera2" >&2
        rm -rf .venv
        exit 1
    fi
fi

.venv/bin/python -m pip install --upgrade pip || exit 1
.venv/bin/python -m pip install -r requirements.txt || exit 1

echo
echo "setup.sh: done. run the alarm with ./run.sh"
