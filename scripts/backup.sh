#!/usr/bin/env bash
set -euo pipefail
umask 077
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# Avoid bytecode writes, including during a read-only dry run.
exec python3 -B "$SCRIPT_DIR/backup_scheduler.py" "$@"

