#!/usr/bin/env bash
# Shared setup for macOS/Linux: ensure Python 3.11+ venv and dependencies.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ ! -x ".venv/bin/python" ]; then
    echo "Creating virtual environment..."
    if command -v uv >/dev/null 2>&1; then
        uv venv --python 3.12 --seed .venv
    else
        python3 -m venv .venv
    fi
fi

.venv/bin/python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" || {
    echo "Python 3.11+ is required in .venv. Delete .venv and re-run."
    exit 1
}

.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
