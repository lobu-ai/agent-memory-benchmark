#!/usr/bin/env bash
# Prepare /data inside the dolphinbench-runner pod. Safe to run again.
# Expects the benchmark repository at /data/agent-memory-benchmark (copied in
# with kubectl cp; see README.md). Makes no model calls.
set -euo pipefail

DATA=/data
BENCH=$DATA/agent-memory-benchmark
UPSTREAM=$DATA/dolphinbench
HERMES=$DATA/hermes
DOLPHIN_PIN=81cb6f8405b40a9e76089cef650806a80af06ea2
HERMES_BASE=935c1e8962d43de3ef0adde30e80dda55d0247db
PATCH=$BENCH/integrations/upstream-patches/dolphinbench-lobu-hermes.patch
NODE_VERSION=v26.4.0
CODEX_VERSION=0.160.0
export PATH=$DATA/bin:$DATA/node/bin:$PATH UV_CACHE_DIR=$DATA/uv-cache UV_PYTHON_INSTALL_DIR=$DATA/uv-python
mkdir -p "$DATA/bin" "$DATA/tmp" "$DATA/runs"

step() { printf '\n== %s\n' "$*"; }

step "uv"
[ -x "$DATA/bin/uv" ] || { python3 -m venv "$DATA/uv-venv" && "$DATA/uv-venv/bin/pip" -q install uv && ln -sf "$DATA/uv-venv/bin/uv" "$DATA/bin/uv"; }
uv --version

step "Node and Codex CLI (substitute judge)"
if [ ! -x "$DATA/node/bin/node" ]; then
  curl -fsSL "https://nodejs.org/dist/$NODE_VERSION/node-$NODE_VERSION-linux-x64.tar.xz" | tar -xJ -C "$DATA"
  mv "$DATA/node-$NODE_VERSION-linux-x64" "$DATA/node"
fi
[ "$(codex --version 2>/dev/null)" = "codex-cli $CODEX_VERSION" ] || npm install -g --silent "@openai/codex@$CODEX_VERSION"
node --version; codex --version

step "DolphinBench $DOLPHIN_PIN plus the recorded Lobu Hermes patch, committed on top"
[ -d "$UPSTREAM/.git" ] || git clone -q https://github.com/mem0ai/dolphinbench.git "$UPSTREAM"
cd "$UPSTREAM"
git config user.email runner@memory-benchmark.invalid; git config user.name "dolphinbench runner"
# Re-apply whenever the recorded patch changed. Do not run while a run is active.
if [ "$(git rev-parse HEAD^ 2>/dev/null)" != "$DOLPHIN_PIN" ] \
    || [ "$(git diff --numstat "$DOLPHIN_PIN" HEAD)" != "$(git apply --numstat "$PATCH")" ] \
    || ! git apply --check --reverse "$PATCH" 2>/dev/null; then
  git checkout -q --detach "$DOLPHIN_PIN"
  git reset -q --hard
  git apply --index "$PATCH"
  git commit -qm "Apply integrations/upstream-patches/dolphinbench-lobu-hermes.patch"
fi
git log --oneline -2

step "Benchmark controller environment"
[ -x "$DATA/controller/bin/python" ] || uv venv -q --python 3.11 "$DATA/controller"
uv pip install -q --python "$DATA/controller/bin/python" -r "$UPSTREAM/requirements.txt"

step "Hermes $HERMES_BASE with the DolphinBench evaluation patch"
[ -d "$HERMES/.git" ] || git clone -q https://github.com/NousResearch/hermes-agent.git "$HERMES"
cd "$HERMES"
if [ "$(git rev-parse HEAD)" != "$HERMES_BASE" ] || [ -z "$(git diff --cached --name-only)" ]; then
  git checkout -q "$HERMES_BASE"
  git apply --index "$UPSTREAM/examples/reference/hermes-evaluation.patch"
fi
uv sync -q --frozen --no-dev --extra mcp --extra honcho --python 3.11
"$HERMES/.venv/bin/hermes" --version 2>/dev/null | head -1 || true

step "App server environment"
[ -x "$DATA/apps/bin/python" ] || uv venv -q --python 3.11 "$DATA/apps"
uv pip install -q --python "$DATA/apps/bin/python" mcp==1.29.0 pyyaml==6.0.3

step "Agent container image"
for i in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
cd "$UPSTREAM"
"$DATA/controller/bin/python" -m reference.execution.build_agent_image --source "$HERMES" --memory builtin

step "Pre-install the packages Hermes would install on demand in every turn"
# Hermes installs these at the start of each session. Every turn runs in a fresh
# container, so upstream's image reinstalled them on every turn (~10 s each).
# Versions come from the pinned Hermes registry; the tool surface is unchanged.
docker build -q -t dolphinbench-hermes-agent:prewarmed - <<'DOCKERFILE'
FROM dolphinbench-hermes-agent:local
RUN cd /opt/hermes \
 && python -m pip install --no-cache-dir $(python -c "from tools.lazy_deps import feature_specs; print(' '.join(feature_specs('provider.bedrock') + feature_specs('tts.edge')))") \
 && python -c "from tools.lazy_deps import feature_missing; m = feature_missing('provider.bedrock') + feature_missing('tts.edge'); assert not m, m"
DOCKERFILE
IMAGE=$(docker image inspect --format '{{.Id}}' dolphinbench-hermes-agent:prewarmed)
cat > "$DATA/env.sh" <<ENV
export PATH=$DATA/bin:$DATA/node/bin:\$PATH TMPDIR=$DATA/tmp
export DOLPHINBENCH_AGENT_IMAGE=$IMAGE
export DOLPHINBENCH_HERMES_SOURCE=$HERMES
export DOLPHINBENCH_HERMES_PYTHON=$(head -1 "$HERMES/.venv/bin/hermes" | cut -c3-)
export DOLPHINBENCH_APP_PYTHON=$DATA/apps/bin/python
export AZURE_OPENAI_BASE_URL=https://chatgpt.com/backend-api/codex
export DOLPHIN_HERMES_AUTH_HOME=$DATA/auth/hermes
export CODEX_HOME=$DATA/auth/codex
export PYTHONPATH=$UPSTREAM:$BENCH
ENV
echo "Wrote $DATA/env.sh (agent image $IMAGE)"
