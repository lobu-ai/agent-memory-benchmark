#!/usr/bin/env bash
# (Re)start the self-hosted LoCoMo competitor stack inside the
# dolphinbench-runner pod: the OpenCode Go proxy, Hindsight, Letta (+ Ollama
# for its embeddings), Supermemory Local, and the Mem0 OSS venv.
#
#   deploy/locomo-pod/start.sh            start whatever is not running
#   deploy/locomo-pod/start.sh --restart  restart this stack's services
#
# Idempotent. It only touches what it owns: containers named locomo-*, the
# docker network/volumes named locomo*, ports 19400-19434 and $LOCOMO_ROOT.
# The OpenCode Go key is read from its file by the proxy at runtime; this
# script never copies or prints it. Every system reaches the LLM only through
# the proxy, so the key is never handed to a system under test.
set -euo pipefail
umask 077

ROOT=${LOCOMO_ROOT:-/data/locomo}
HERE=$(cd "$(dirname "$0")" && pwd)
KEY_FILE=${OPENCODE_GO_KEY_FILE:-/data/auth/opencode-go.key}
MODEL=deepseek-v4.1-flash
PLACEHOLDER_KEY=proxy-injects-the-real-key

PROXY_PORT=19400
HINDSIGHT_PORT=19401
LETTA_PORT=19402
SUPERMEMORY_PORT=19403
OLLAMA_PORT=19434

HINDSIGHT_IMAGE=ghcr.io/vectorize-io/hindsight:1.3.1
LETTA_IMAGE=letta/letta:0.16.8
OLLAMA_IMAGE=ollama/ollama:0.40.22
LETTA_EMBEDDING=nomic-embed-text
SUPERMEMORY_VERSION=0.0.9
SUPERMEMORY_SHA256=d7987ecbf2b024c6de9d167becbcfcaabce447169b41d6f56db86f87d5187984
MEM0_VERSION=2.2.1

RESTART=0
[ "${1:-}" = "--restart" ] && RESTART=1

mkdir -p "$ROOT"/{logs,tmp,venvs,mem0,hf,letta/state,supermemory/bin,supermemory/data}
export TMPDIR="$ROOT/tmp"
# docker0's address (the default bridge records no IPAM gateway here), which is
# also what host.docker.internal resolves to inside the containers.
BRIDGE_IP=$(python3 -c 'import fcntl, socket, struct
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
print(socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", b"docker0"))[20:24]))')
[ -n "$BRIDGE_IP" ] || { echo "could not read docker0's address" >&2; exit 1; }
LLM_FOR_CONTAINERS="http://host.docker.internal:$PROXY_PORT/v1"
LLM_FOR_POD="http://127.0.0.1:$PROXY_PORT/v1"

log() { printf '[locomo %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

wait_http() {
  local url=$1 seconds=$2
  for _ in $(seq 1 "$seconds"); do
    curl -fsS -o /dev/null --max-time 3 "$url" 2>/dev/null && return 0
    sleep 1
  done
  return 1
}

# --- installs (skipped when present) -----------------------------------------

if [ ! -x "$ROOT/bun/bin/bun" ]; then
  log "installing bun"
  # The installer appends PATH lines to $HOME/.bashrc; give it a scratch HOME
  # so the pod's shared shell profile stays untouched.
  mkdir -p "$ROOT/tmp/bun-home"
  curl -fsSL https://bun.sh/install |
    HOME="$ROOT/tmp/bun-home" BUN_INSTALL="$ROOT/bun" bash >"$ROOT/logs/bun-install.log" 2>&1
fi

SM_BIN="$ROOT/supermemory/bin/supermemory-server"
if [ ! -x "$SM_BIN" ] || ! echo "$SUPERMEMORY_SHA256  $SM_BIN" | sha256sum -c --status; then
  log "downloading supermemory-server $SUPERMEMORY_VERSION"
  curl -fsSL -o "$SM_BIN.download" \
    "https://github.com/supermemoryai/supermemory/releases/download/server-v$SUPERMEMORY_VERSION/supermemory-server-linux-x64"
  echo "$SUPERMEMORY_SHA256  $SM_BIN.download" | sha256sum -c --status
  chmod 755 "$SM_BIN.download"
  mv "$SM_BIN.download" "$SM_BIN"
fi

MEM0_VENV="$ROOT/venvs/mem0"
if [ ! -f "$MEM0_VENV/.ok" ]; then
  log "building the Mem0 $MEM0_VERSION venv"
  python3 -m venv "$MEM0_VENV"
  "$MEM0_VENV/bin/pip" install -q --disable-pip-version-check torch --index-url https://download.pytorch.org/whl/cpu
  "$MEM0_VENV/bin/pip" install -q --disable-pip-version-check "mem0ai==$MEM0_VERSION" chromadb sentence-transformers
  touch "$MEM0_VENV/.ok"
fi

# --- LLM proxy -----------------------------------------------------------------

proxy_up() { curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:$PROXY_PORT/healthz" 2>/dev/null; }
if [ "$RESTART" = 1 ]; then
  pkill -f "opencode_proxy.py --key-file" || true
  for _ in $(seq 1 20); do proxy_up || break; sleep 0.5; done
fi
if proxy_up; then
  log "proxy already up on :$PROXY_PORT"
else
  test -s "$KEY_FILE" || { echo "missing key file $KEY_FILE" >&2; exit 1; }
  setsid -f python3 "$HERE/opencode_proxy.py" --key-file "$KEY_FILE" \
    --listen "127.0.0.1:$PROXY_PORT" --listen "$BRIDGE_IP:$PROXY_PORT" \
    >>"$ROOT/logs/proxy.log" 2>&1 </dev/null
  wait_http "http://127.0.0.1:$PROXY_PORT/healthz" 15 || { tail -5 "$ROOT/logs/proxy.log"; exit 1; }
  log "proxy started on 127.0.0.1:$PROXY_PORT and $BRIDGE_IP:$PROXY_PORT"
fi

# --- containers ----------------------------------------------------------------
# The pod's dockerd puts containers in their own cgroups outside the pod limit,
# so each container gets an explicit memory/CPU cap.

docker network inspect locomo >/dev/null 2>&1 || docker network create locomo >/dev/null

run_container() {
  local name=$1 image=$2
  shift 2
  [ "$RESTART" = 1 ] && docker rm -f "$name" >/dev/null 2>&1 || true
  if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" = true ]; then
    log "$name already running"
    return
  fi
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image" >/dev/null
  docker run -d --name "$name" --restart unless-stopped --network locomo \
    --add-host host.docker.internal:host-gateway "$@" "$image" >/dev/null
  log "$name started ($image)"
}

run_container locomo-ollama "$OLLAMA_IMAGE" \
  --memory 3g --cpus 2 -p "127.0.0.1:$OLLAMA_PORT:11434" \
  -v locomo-ollama:/root/.ollama -e OLLAMA_KEEP_ALIVE=-1
wait_http "http://127.0.0.1:$OLLAMA_PORT/api/version" 60
if ! docker exec locomo-ollama ollama list | grep -q "^$LETTA_EMBEDDING"; then
  log "pulling $LETTA_EMBEDDING into Ollama"
  docker exec locomo-ollama ollama pull "$LETTA_EMBEDDING" >/dev/null 2>&1
fi

run_container locomo-hindsight "$HINDSIGHT_IMAGE" \
  --memory 8g --cpus 3 -p "127.0.0.1:$HINDSIGHT_PORT:8888" \
  -v locomo-hindsight-pg0:/home/hindsight/.pg0 \
  -e HINDSIGHT_ENABLE_CP=false \
  -e HINDSIGHT_API_LLM_PROVIDER=openai \
  -e HINDSIGHT_API_LLM_BASE_URL="$LLM_FOR_CONTAINERS" \
  -e HINDSIGHT_API_LLM_API_KEY="$PLACEHOLDER_KEY" \
  -e HINDSIGHT_API_LLM_MODEL="$MODEL"

# Letta embeds through Ollama's OpenAI-compatible API, at OLLAMA_BASE_URL plus
# /embeddings, and strips a trailing /v1 for its native /api calls. Without the
# /v1, each embedding request gets a 404.
run_container locomo-letta "$LETTA_IMAGE" \
  --memory 4g --cpus 2 -p "127.0.0.1:$LETTA_PORT:8283" \
  -v locomo-letta-pgdata:/var/lib/postgresql/data \
  -e OLLAMA_BASE_URL=http://locomo-ollama:11434/v1 \
  -e OPENAI_API_KEY="$PLACEHOLDER_KEY" \
  -e OPENAI_BASE_URL="$LLM_FOR_CONTAINERS"

# --- Supermemory Local (release binary) -----------------------------------------

if [ "$RESTART" = 1 ]; then
  pkill -f "$SM_BIN" || true
  sleep 3
  # Its workflow engine is a child process; make sure it is gone too.
  pkill -f "$ROOT/supermemory/data/runtime/rivet/rivet-engine" || true
fi
if curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:$SUPERMEMORY_PORT/v3/health" 2>/dev/null; then
  log "supermemory already up on :$SUPERMEMORY_PORT"
else
  (
    cd "$ROOT/supermemory"
    setsid -f env \
      SUPERMEMORY_DATA_DIR="$ROOT/supermemory/data" \
      SUPERMEMORY_HOST=127.0.0.1 SUPERMEMORY_PORT="$SUPERMEMORY_PORT" \
      OPENAI_API_KEY="$PLACEHOLDER_KEY" OPENAI_BASE_URL="$LLM_FOR_POD" OPENAI_MODEL="$MODEL" \
      XDG_CACHE_HOME="$ROOT/supermemory/cache" \
      SUPERMEMORY_DISABLE_TELEMETRY=1 SUPERMEMORY_NO_UPDATE_CHECK=1 SUPERMEMORY_NO_OPEN=1 \
      SUPERMEMORY_NO_STARTUP_ANIMATION=1 SUPERMEMORY_NO_COLOR=1 SUPERMEMORY_HIDE_API_KEY_IN_LOGS=1 \
      "$SM_BIN" >>"$ROOT/logs/supermemory.log" 2>&1 </dev/null
  )
  log "supermemory started"
fi

# --- readiness -------------------------------------------------------------------

wait_http "http://127.0.0.1:$SUPERMEMORY_PORT/v3/health" 120 || { echo "supermemory not ready" >&2; exit 1; }
wait_http "http://127.0.0.1:$LETTA_PORT/v1/health/" 300 || { echo "letta not ready" >&2; exit 1; }
wait_http "http://127.0.0.1:$HINDSIGHT_PORT/health" 600 || { echo "hindsight not ready" >&2; exit 1; }
log "ready: proxy :$PROXY_PORT  hindsight :$HINDSIGHT_PORT  letta :$LETTA_PORT  supermemory :$SUPERMEMORY_PORT  ollama :$OLLAMA_PORT  mem0 venv $MEM0_VENV"
