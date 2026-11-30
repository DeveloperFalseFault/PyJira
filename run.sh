#!/usr/bin/env bash
# Creates .venv and installs requirements if needed, then launches PyJira (Linux and macOS).
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    PYTHON="$(command -v python3 || command -v python || true)"
    if [ -z "$PYTHON" ]; then
        echo "Python 3.9 or later is required but was not found." >&2
        exit 1
    fi
    echo "Creating virtual environment in .venv ..."
    "$PYTHON" -m venv .venv
    rm -f .venv/.requirements-installed
fi

if [ ! -f .venv/.requirements-installed ] || [ requirements.txt -nt .venv/.requirements-installed ]; then
    echo "Installing requirements ..."
    .venv/bin/python -m pip install -r requirements.txt
    touch .venv/.requirements-installed
fi

exec .venv/bin/python main.py "$@"
