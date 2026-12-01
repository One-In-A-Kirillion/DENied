#!/bin/sh
# builds the project's python environment (.venv) from requirements.txt
#   ./setup.sh          make .venv if it isn't there, then install/update everything
#   ./setup.sh --fresh  delete .venv first and rebuild it from scratch
# afterwards ./run.sh uses it automatically

cd "$(dirname "$0")" || exit 1

if [ "$1" = "--fresh" ]; then
    echo "setup.sh: removing the old .venv"
    rm -rf .venv
fi

# the code needs python 3.10+ (match statements, "X | None" types)
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    echo "setup.sh: python 3.10 or newer is needed, but python3 is $(python3 --version 2>&1)" >&2
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "setup.sh: making .venv"
    python3 -m venv .venv || exit 1
fi

.venv/bin/python -m pip install --upgrade pip || exit 1
.venv/bin/python -m pip install -r requirements.txt || exit 1

# the camera's model file isn't in git (it's big and ultralytics publishes it), so fetch it once
MODEL=camera_detection/yolo11n-pose.pt
if [ ! -f "$MODEL" ]; then
    echo "setup.sh: downloading the camera model"
    mkdir -p camera_detection
    curl -fL -o "$MODEL" https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo11n-pose.pt || exit 1
fi

echo
echo "setup.sh: done. run the alarm with ./run.sh"
