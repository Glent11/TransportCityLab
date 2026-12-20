#!/usr/bin/env bash
# check-harden.sh — обёртка: запускает проверки из корня репозитория.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 scripts/check-harden.py "$@"
