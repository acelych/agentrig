#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

if [[ -n "${PYTHON:-}" ]]; then
    exec "$PYTHON" "$SCRIPT_DIR/config.py" "$@"
elif command -v python >/dev/null 2>&1; then
    exec python "$SCRIPT_DIR/config.py" "$@"
elif command -v python3 >/dev/null 2>&1; then
    exec python3 "$SCRIPT_DIR/config.py" "$@"
else
    printf '[agentrig] error: no Python interpreter found on PATH\n' >&2
    exit 1
fi
