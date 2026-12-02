#!/bin/sh
# sets up this machine (the laptop) to run the inference helper. no sudo needed.
#   helper/setup.sh
# afterwards: ./run.sh helper
#
# what it does (and downloads), skipping whatever is already there:
#   1. helper/.venv: python with onnxruntime-gpu and the nvidia cuda libraries (about 2 GB, pip)
#   2. helper/models/yolo11x.onnx: ultralytics' yolo11x exported for onnxruntime (230 MB). it's too
#      big for git, so it's made here, in a throwaway venv with ultralytics (about 1 GB, deleted after)
#   3. ollama in ~/.local (1.7 GB), unless it's installed already, and the vision model it runs
#      (HELPER_VLM, default qwen3-vl:4b-instruct, 3.3 GB, kept in ~/.ollama)
# the gpu needs a working nvidia driver: nvidia-smi should print the card. without one the helper
# still works, on the cpu, slower and with fewer frames.
#
# to undo: rm -rf helper/.venv helper/models ~/.local/bin/ollama ~/.local/lib/ollama ~/.ollama

cd "$(dirname "$0")" || exit 1
HELPER=$(pwd)
VLM=${HELPER_VLM-qwen3-vl:4b-instruct}

# same python rule as ../setup.sh: 3.10 to 3.14
PYTHON=""
for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if "$candidate" -c 'import sys; sys.exit(not (3, 10) <= sys.version_info[:2] <= (3, 14))' 2>/dev/null; then
        PYTHON=$candidate
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "helper/setup.sh: python 3.10 to 3.14 is needed" >&2
    exit 1
fi

echo "helper/setup.sh: 1/3 helper/.venv"
if [ ! -x .venv/bin/python ]; then
    "$PYTHON" -m venv .venv || exit 1
fi
.venv/bin/python -m pip install --upgrade pip || exit 1
.venv/bin/python -m pip install -r requirements.txt || exit 1

echo "helper/setup.sh: 2/3 helper/models/yolo11x.onnx"
mkdir -p models
if [ ! -f models/yolo11x.onnx ]; then
    TMP=$(mktemp -d) || exit 1
    # cpu torch is plenty for exporting, and a tenth of the size of the gpu one
    "$PYTHON" -m venv "$TMP/venv" &&
        "$TMP/venv/bin/pip" install -q --index-url https://download.pytorch.org/whl/cpu torch torchvision &&
        "$TMP/venv/bin/pip" install -q ultralytics onnx onnxslim onnxruntime &&
        (cd "$TMP" && "$TMP/venv/bin/yolo" export model=yolo11x.pt format=onnx imgsz=640 opset=17 simplify=True) &&
        mv "$TMP/yolo11x.onnx" models/yolo11x.onnx
    status=$?
    rm -rf "$TMP"
    [ $status -eq 0 ] || { echo "helper/setup.sh: couldn't export yolo11x" >&2; exit 1; }
fi

echo "helper/setup.sh: 3/3 ollama and $VLM"
OLLAMA=$(command -v ollama || echo "$HOME/.local/bin/ollama")
if [ ! -x "$OLLAMA" ]; then
    if [ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]; then
        echo "helper/setup.sh: install ollama yourself (https://ollama.com/download), then run this again" >&2
        exit 1
    fi
    command -v zstd > /dev/null || { echo "helper/setup.sh: needs zstd to unpack ollama (dnf/apt install zstd)" >&2; exit 1; }
    mkdir -p "$HOME/.local"
    curl -fL https://github.com/ollama/ollama/releases/latest/download/ollama-linux-amd64.tar.zst |
        zstd -d | tar -x -C "$HOME/.local" || { echo "helper/setup.sh: couldn't install ollama" >&2; exit 1; }
    OLLAMA=$HOME/.local/bin/ollama
fi
if [ -n "$VLM" ]; then
    export OLLAMA_HOST=127.0.0.1:11434
    STARTED=""
    if ! "$OLLAMA" list > /dev/null 2>&1; then
        "$OLLAMA" serve > /dev/null 2>&1 &
        STARTED=$!
        sleep 3
    fi
    "$OLLAMA" pull "$VLM"
    status=$?
    [ -n "$STARTED" ] && kill "$STARTED"
    [ $status -eq 0 ] || exit 1
fi

echo
echo "helper/setup.sh: done. start it with ./run.sh helper (and tell pi-server about it, see README)"
