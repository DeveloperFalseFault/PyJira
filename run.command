#!/usr/bin/env bash
# Double-click launcher for macOS (Finder runs .command files in Terminal).
exec "$(dirname "$0")/run.sh" "$@"
