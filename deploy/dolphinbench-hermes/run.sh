#!/usr/bin/env bash
# Usage: OUT=/data/runs/<name> run.sh builtin|lobu [run-dolphin-full.py pilot flags...]
# Runs prepare, ingest and evaluate in the background and returns. Not an
# official submission: ChatGPT agent and ChatGPT judge (see README.md).
set -euo pipefail
source /data/env.sh
MEMORY=${1:?builtin or lobu}; shift
: "${OUT:?set OUT to a new run directory}"
# The benchmark copy this script lives in; set UPSTREAM to use another DolphinBench checkout.
BENCH=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
UPSTREAM=${UPSTREAM:-/data/dolphinbench}
PATCH=$BENCH/integrations/upstream-patches/dolphinbench-lobu-hermes.patch
PYTHON=/data/controller/bin/python
case $MEMORY in
  builtin) ADAPTER=integrations.hermes_chatgpt:HermesChatGPTAdapter; REFERENCE=hermes-builtin-luna; EXTRA= ;;
  lobu) [ -f /data/lobu-env.sh ] || { echo "run deploy/dolphinbench-hermes/lobu.sh first" >&2; exit 2; }
        source /data/lobu-env.sh
        ADAPTER=integrations.hermes_chatgpt:HermesLobuChatGPTAdapter; REFERENCE=hermes-lobu-luna
        EXTRA=$'\n  lobu_url_env: LOBU_BASE_URL\n  lobu_workspace_env: LOBU_WORKSPACE' ;;
  *) echo "unknown memory: $MEMORY" >&2; exit 2 ;;
esac
if [ -e "$OUT" ]; then echo "$OUT exists; use a new directory" >&2; exit 2; fi
mkdir -p "$OUT"
cat > "$OUT/config.yaml" <<YAML
release: $UPSTREAM
output: $OUT/run
adapter: $ADAPTER
options:
  reference: $REFERENCE
  source_env: DOLPHINBENCH_HERMES_SOURCE
  python_env: DOLPHINBENCH_HERMES_PYTHON
  app_python_env: DOLPHINBENCH_APP_PYTHON
  base_url_env: AZURE_OPENAI_BASE_URL$EXTRA
YAML
printf '%s\n' "$@" > "$OUT/pilot-flags.txt"
cd "$BENCH"
launch() {
  local stage=$1; shift
  "$PYTHON" scripts/run-dolphin-full.py "$stage" --upstream "$UPSTREAM" --upstream-patch "$PATCH" \
    --config "$OUT/config.yaml" "$@"
}
export -f launch; export PYTHON BENCH UPSTREAM PATCH OUT MEMORY
nohup setsid bash -c '
  set -e
  launch prepare "$@" > "$OUT/prepare.log" 2>&1
  # The in-pod Lobu (lobu.sh) embeds locally and has no model provider keys, so
  # its memory processing makes no paid calls. Written after prepare, which
  # requires an empty run directory.
  if [ "$MEMORY" = lobu ]; then echo "{\"ingestion\": 0, \"tests\": 0}" > "$OUT/run/hermes/lobu-costs.json"; fi
  launch ingest --confirm-paid-calls "$@" > "$OUT/ingest.log" 2>&1
  launch evaluate --confirm-paid-calls --judge-model codex/gpt-5.6-sol --test-workers 3 "$@" > "$OUT/evaluate.log" 2>&1
  echo done > "$OUT/finished"
' run "$@" > "$OUT/driver.log" 2>&1 < /dev/null &
echo "Started $MEMORY run in $OUT (driver pid $!). Follow: tail -f $OUT/*.log"
