#!/usr/bin/env bash
# Turn on email alerts. To turn them off: ./email_setup.sh off
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
source "$ROOT_DIR/_env.sh"

exec "$ROOT_DIR/.venv/bin/python" email_setup.py "$@"
