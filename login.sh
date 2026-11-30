#!/usr/bin/env bash
# One-time Rivian login. Re-run whenever the session expires.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
source "$ROOT_DIR/_env.sh"

exec "$ROOT_DIR/.venv/bin/python" login.py
