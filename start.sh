#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

echo "Running Kotel!"
if [ "$(id -u)" -ne 0 ]; then
    exec sudo --preserve-env=KASA_CONFIG_PATH,KOTEL_PORT "$PYTHON_BIN" -u "$SCRIPT_DIR/Main.py"
else
    exec "$PYTHON_BIN" -u "$SCRIPT_DIR/Main.py"
fi
