#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# server.py loads .env itself (handling quotes/comments/`$` correctly), so the
# fragile sed-prefix-source hack is gone. Anything exported here still wins,
# because the loader never overrides variables already in the environment.

echo "Wiki Brain MCP — starting (server.py applies .env and defaults)"
exec python3 "$ROOT/mcp-server/server.py"
