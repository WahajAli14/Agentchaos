#!/usr/bin/env bash
# Start the API on a throwaway data directory pre-filled by a real benchmark run.
set -euo pipefail
cd "$(dirname "$0")/../.."
export AGENTCHAOS_DATA_DIR="$(mktemp -d)"
export PYTHONPATH=src
# Hermetic: never use provider keys from a developer's .env (blank means unset).
export GROQ_API_KEY= MISTRAL_API_KEY= OPENROUTER_API_KEY= GEMINI_API_KEY= OLLAMA_BASE_URL=
export AGENTCHAOS_LIVE_MODE_ENABLED=false
uv run python -m agentchaos.bench --seeds 20 --data-dir "$AGENTCHAOS_DATA_DIR" > /dev/null
exec uv run uvicorn agentchaos.api:app --factory --port 8123 --log-level warning
