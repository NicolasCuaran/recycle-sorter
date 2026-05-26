#!/usr/bin/env bash
# Lanza el sorter en foreground (apto para systemd Type=simple o a mano).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$HOME/.local/bin:/usr/local/cuda/bin:/usr/bin:/bin"
export PYTHONUNBUFFERED=1
exec python3 "$ROOT/sorter.py" --config "$ROOT/config.yaml" "$@"
