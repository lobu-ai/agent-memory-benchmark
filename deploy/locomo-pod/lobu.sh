#!/usr/bin/env bash
# Start a disposable Lobu install for configs/locomo-1540.lobu.json and write
# /data/locomo/lobu-env.sh (LOBU_BASE_URL, LOBU_ORG_SLUG, LOBU_API_TOKEN,
# LOBU_VERSION; mode 600). Usage: lobu.sh <@lobu/cli version>. Each version gets
# its own runtime directory and database, so a rerun never reuses old memory.
set -euo pipefail
VERSION=${1:?usage: lobu.sh <@lobu/cli version>}
ROOT=${LOCOMO_ROOT:-/data/locomo}
RUNTIME="$ROOT/lobu-$VERSION"
PORT=19410
# The pod's other Lobu install holds the default worker proxy port 8118.
PROXY_PORT=19411
export PATH="$ROOT/bun/bin:/data/node/bin:$PATH"
mkdir -p "$RUNTIME" "$ROOT/logs"
cd "$RUNTIME"
[ -f package.json ] || echo '{"private": true}' > package.json
[ -x node_modules/.bin/lobu ] || bun add --exact "@lobu/cli@$VERSION" >/dev/null
INSTALLED=$(node_modules/.bin/lobu --version | tail -1)
[ "$INSTALLED" = "$VERSION" ] || { echo "Installed @lobu/cli $INSTALLED, expected $VERSION" >&2; exit 1; }
# Only the key file is private: under a restrictive umask, lobu run would
# unpack its runtime into directories the postgres user cannot enter.
(umask 077; touch .env)
grep -q '^ENCRYPTION_KEY=' .env || printf 'ENCRYPTION_KEY=%s\n' "$(openssl rand -base64 32)" >> .env

# The port owner file names the version this script last started, because
# /health does not report the installed version.
OWNER="$ROOT/lobu-port-owner"
if curl -fsS -m 3 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
  [ "$(cat "$OWNER" 2>/dev/null)" = "$VERSION" ] || {
    echo "Port $PORT serves Lobu $(cat "$OWNER" 2>/dev/null || echo unknown); stop it before starting $VERSION" >&2
    exit 1
  }
else
  echo "$VERSION" > "$OWNER"
  # The first start downloads the runtime and the local embedding model.
  setsid -f env LOBU_DATA_DIR="$RUNTIME/data" WORKER_PROXY_PORT="$PROXY_PORT" node_modules/.bin/lobu run --port "$PORT" \
    > "$ROOT/logs/lobu-$VERSION.log" 2>&1 < /dev/null
  for _ in $(seq 1 120); do
    curl -fsS -m 3 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
    # Fail fast when the server exits, so a later start cannot satisfy this wait.
    pgrep -f "[l]obu run --port $PORT" >/dev/null || { tail -5 "$ROOT/logs/lobu-$VERSION.log" >&2; exit 1; }
    sleep 5
  done
fi
curl -fsS -m 5 "http://127.0.0.1:$PORT/health" >/dev/null

# /health can turn green before migrations and org provisioning finish, so
# local-init may fail briefly.
python3 - "$PORT" "$VERSION" "$ROOT/lobu-env.sh" <<'PY'
import json, os, sys, time, urllib.request
port, version, target = sys.argv[1:]
reply = {}
for _ in range(30):
    request = urllib.request.Request(f'http://127.0.0.1:{port}/api/local-init', data=b'{}',
                                     headers={'Content-Type': 'application/json', 'X-Lobu-Client': 'lobu-cli'})
    try:
        reply = json.load(urllib.request.urlopen(request, timeout=30))
    except Exception:
        reply = {}
    if reply.get('device_token') and (reply.get('organization') or {}).get('slug'):
        break
    time.sleep(5)
else:
    raise SystemExit('Lobu local-init returned no token or workspace')
descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(descriptor, 'w') as stream:
    stream.write(f"export LOBU_BASE_URL=http://127.0.0.1:{port}\n"
                 f"export LOBU_ORG_SLUG={reply['organization']['slug']}\n"
                 f"export LOBU_API_TOKEN={reply['device_token']}\n"
                 f"export LOBU_VERSION={version}\n")
print(f"Lobu {version} ready at http://127.0.0.1:{port}; wrote {target}")
PY
