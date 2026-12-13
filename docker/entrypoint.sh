#!/bin/sh
# Fix volume permissions (Railway mounts volumes as root), then run as appuser.
set -e

if [ "$(id -u)" = "0" ]; then
    if [ -n "${STORAGE_DIR:-}" ]; then
        mkdir -p "$STORAGE_DIR" 2>/dev/null || true
        chown -R appuser:appuser "$STORAGE_DIR" 2>/dev/null || true
    fi
    exec gosu appuser "$@"
fi

exec "$@"
