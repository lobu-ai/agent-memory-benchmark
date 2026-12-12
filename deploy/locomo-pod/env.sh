# Source before running the harness against the pod-local stack:
#   source deploy/locomo-pod/env.sh
# Holds no secrets: keys are read from their files when this is sourced.
ROOT=${LOCOMO_ROOT:-/data/locomo}
export PATH="$ROOT/bun/bin:/data/node/bin:$PATH"
export TMPDIR="$ROOT/tmp"
# Mem0's local BGE embedder downloads into this cache on first use.
export HF_HOME="$ROOT/hf"
# Supermemory Local 0.0.9 requires its generated key even on localhost.
SUPERMEMORY_API_KEY="$(cat "$ROOT/supermemory/data/api-key")"
export SUPERMEMORY_API_KEY
# The shared DeepSeek reader of the full run (not needed with the extractive smoke answerer).
if [ -r /data/auth/opencode-go.key ]; then
  OPENCODE_GO_API_KEY="$(cat /data/auth/opencode-go.key)"
  export OPENCODE_GO_API_KEY
fi
unset ROOT
