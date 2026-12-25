#!/bin/sh
# Frontend tests in a throwaway container (no Node needed on the machine).
# The source is mounted read-only and copied; nothing is written back.
#   sh frontend/tests/run.sh            all
#   sh frontend/tests/run.sh auth       files whose name contains "auth"
cd "$(dirname "$0")/.." || exit 1
exec docker run --rm -v "$PWD":/src:ro node:20-alpine sh -c '
  mkdir /app && cp -R /src/. /app && cd /app && rm -rf node_modules &&
  npm ci --no-audit --no-fund &&
  npm install --no-save --no-audit --no-fund vitest@3 jsdom@25 @testing-library/react@16 @testing-library/dom@10 &&
  npx vitest run --config tests/vitest.config.js "$@"
' sh "$@"
