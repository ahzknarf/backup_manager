#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
launcher=$(curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 \
    https://raw.githubusercontent.com/ahzknarf/backup_manager/master/service.sh)
if [[ -z "$launcher" ]]; then
    echo "Empty backup launcher" >&2
    exit 1
fi
exec bash -s -- backup <<<"$launcher"
