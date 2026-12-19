#!/usr/bin/env bash
# check-privacy.sh — обёртка: грузит .env и запускает проверки из корня репозитория.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
exec python3 scripts/check-privacy.py "$@"
