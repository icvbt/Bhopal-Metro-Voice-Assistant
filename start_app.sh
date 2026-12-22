#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Create the generated metro database only if it is missing; never silently update it.
(
  cd "$REPO_ROOT/backend"
  uv run python scripts/import_bhopal_metro.py --startup
)

# Start all services in background
if command -v livekit-server >/dev/null 2>&1; then
  livekit-server --dev &
else
  echo "Warning: livekit-server not found. Skipping local LiveKit startup and using your configured LIVEKIT_URL instead."
fi

(cd "$REPO_ROOT/backend" && uv run python src/agent.py dev) &
(cd "$REPO_ROOT/frontend" && pnpm dev) &

# Wait for all background jobs
wait
