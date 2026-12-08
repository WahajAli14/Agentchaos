#!/usr/bin/env bash
# Serve the API on a throwaway copy of the real results database, so the
# Providers page shows the stored live runs. The original database is only read
# (SQLite online backup). No provider key is passed in, so no key, not even a
# masked one, can appear in a screenshot.
set -euo pipefail
cd "$(dirname "$0")/../.."
export PYTHONPATH=src
source_db="$(uv run python -c 'from agentchaos.config import get_settings; print(get_settings().results_db_path)')"
test -f "$source_db" || { echo "no results database at $source_db" >&2; exit 1; }
export AGENTCHAOS_DATA_DIR="$(mktemp -d)"
mkdir -p "$AGENTCHAOS_DATA_DIR/results"
uv run python - "$source_db" "$AGENTCHAOS_DATA_DIR/results/results.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
PY
export GROQ_API_KEY= MISTRAL_API_KEY= OPENROUTER_API_KEY= GEMINI_API_KEY= OLLAMA_BASE_URL=
export AGENTCHAOS_LIVE_MODE_ENABLED=false
exec uv run uvicorn agentchaos.api:app --factory --port 8124 --log-level warning
