#!/usr/bin/env bash
# Start a disposable Lobu 26 server for the Lobu configuration, reachable by
# agent containers through the pod's Docker bridge, and write /data/lobu-env.sh
# (LOBU_BASE_URL, LOBU_WORKSPACE, LOBU_API_TOKEN; mode 600). Safe to run again.
set -euo pipefail
source /data/env.sh
RUNTIME=/data/lobu-runtime
PORT=8787
BRIDGE=172.17.0.1
mkdir -p "$RUNTIME"
cd "$RUNTIME"
[ -f package.json ] || echo '{"dependencies": {"@lobu/cli": "26.0.0"}}' > package.json
[ -x node_modules/.bin/lobu ] || npm install --silent --no-audit --no-fund
umask 077
touch .env
grep -q '^GATEWAY_PORT=' .env || echo "GATEWAY_PORT=$PORT" >> .env
grep -q '^ENCRYPTION_KEY=' .env || printf 'ENCRYPTION_KEY=%s\n' "$(openssl rand -base64 32)" >> .env

if ! curl -fsS -m 3 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
  # The first start downloads the runtime and the local embedding model.
  nohup setsid env LOBU_DATA_DIR="$RUNTIME/data" EMBED_BACKFILL_SCAN_TIMEOUT=120s EMBEDDINGS_TIMEOUT_MS=120000 \
    node_modules/.bin/lobu run --port "$PORT" --log-level info > "$RUNTIME/lobu.log" 2>&1 < /dev/null &
  for _ in $(seq 1 120); do curl -fsS -m 3 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break; sleep 5; done
fi
curl -fsS -m 5 "http://127.0.0.1:$PORT/health" >/dev/null

if ! curl -fsS -m 3 "http://$BRIDGE:$PORT/health" >/dev/null 2>&1; then
  nohup setsid python3 /data/agent-memory-benchmark/deploy/dolphinbench-hermes/lobu-bridge.py "$BRIDGE" "$PORT" \
    > "$RUNTIME/bridge.log" 2>&1 < /dev/null &
  sleep 2
fi
curl -fsS -m 5 "http://$BRIDGE:$PORT/health" >/dev/null

# The loopback bootstrap returns the install operator's session and workspace.
python3 - "$PORT" "$BRIDGE" <<'PY'
import json, os, sys, urllib.request
port, bridge = sys.argv[1], sys.argv[2]
request = urllib.request.Request(f'http://127.0.0.1:{port}/api/local-init', data=b'{}',
                                 headers={'Content-Type': 'application/json', 'X-Lobu-Client': 'lobu-cli'})
reply = json.load(urllib.request.urlopen(request, timeout=30))
token = reply.get('session_token') or reply.get('device_token')
workspace = (reply.get('organization') or {}).get('slug')
if not token or not workspace:
    raise SystemExit('Lobu local-init returned no session or workspace')
descriptor = os.open('/data/lobu-env.sh', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(descriptor, 'w') as stream:
    stream.write(f'export LOBU_BASE_URL=http://{bridge}:{port}\nexport LOBU_WORKSPACE={workspace}\nexport LOBU_API_TOKEN={token}\n')
print(f'Lobu ready at http://{bridge}:{port}, workspace {workspace}; wrote /data/lobu-env.sh')
PY
