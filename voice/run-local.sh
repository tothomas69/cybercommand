#!/usr/bin/env bash
# Run the voice service on this machine (CPU, small Whisper model) against a local
# orchestrator on :8800. Reads the voice token from the orchestrator's own
# database so it never has to be pasted or printed.
set -euo pipefail
cd "$(dirname "$0")"

READ_TOKEN="
from cybernet.settings import get_settings
from cybernet.store import Store
from cybernet.config import Vault
s = get_settings()
print(Vault(Store(s.db_path), s.secret_key, s.data_dir).get('voice_token') or '')
"
# When the orchestrator runs in Docker, read the token inside its container. Opening
# data/cybernet.db from the host while the container has it open can lose its newest
# writes (Docker Desktop does not share SQLite's -shm index between the host and the VM).
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx cybernet; then
	TOKEN=$(docker exec cybernet python -c "$READ_TOKEN")
else
	TOKEN=$(cd .. && uv run --quiet python -c "$READ_TOKEN")
fi
if [ -z "$TOKEN" ]; then
	echo "No voice token found: start the orchestrator once (make demo) first." >&2
	exit 1
fi

export MODEL_DIR=.models STT_DEVICE=cpu STT_CPU_MODEL=tiny.en
export ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://127.0.0.1:8800}"
export VOICE_SERVICE_TOKEN="$TOKEN"
# A trained "hey friday" model (docs/wake-word-training.md) joins the built-in hey_jarvis.
if [ -z "${WAKE_WORD_MODEL:-}" ] && [ -f .models/wake/hey_friday.onnx ]; then
	export WAKE_WORD_MODEL="hey_jarvis,$PWD/.models/wake/hey_friday.onnx"
fi
exec uv run cybernet-voice
