# DolphinBench with Hermes on the ChatGPT subscription

Reproduces DolphinBench's Hermes runs in the `lobu-prod` cluster, with the
agent and the judge on a ChatGPT subscription instead of Azure. Use it to
check the setup against upstream's published per-test results and to find
problems before an official, API-priced submission. These scores are not
official:

| | Official | This setup |
| --- | --- | --- |
| Agent | Hermes, Azure `gpt-5.6-luna`, 1.05M context | Hermes, ChatGPT `gpt-5.6-luna`, 272K context |
| Judge | Azure `gpt-5.6-sol`, medium | ChatGPT `gpt-5.6-sol` through Codex, medium |
| Cost | API charges | Recorded as $0 (subscription) |

Everything else is upstream's: the pinned Hermes source and patch, profiles,
per-turn agent containers, app server and graders. The Lobu configuration adds
`integrations/upstream-patches/dolphinbench-lobu-hermes.patch`, which is what
the upstream pull request contains.

## 1. Create the runner

```bash
kubectl --context lobu-prod apply -f deploy/dolphinbench-hermes/runner.yaml
kubectl --context lobu-prod -n memory-benchmark wait pod/dolphinbench-runner --for=condition=Ready --timeout=10m
```

The pod is privileged because it runs its own Docker daemon. Agent turns run in
containers inside it, so they cannot read the controller's files.

## 2. Copy the benchmark repository and prepare the pod

```bash
git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf /tmp/amb.tgz -T -
kubectl --context lobu-prod -n memory-benchmark cp /tmp/amb.tgz dolphinbench-runner:/data/amb.tgz
kubectl --context lobu-prod -n memory-benchmark exec dolphinbench-runner -- bash -c \
  'rm -rf /data/agent-memory-benchmark && mkdir -p /data/agent-memory-benchmark && tar -xzf /data/amb.tgz -C /data/agent-memory-benchmark'
kubectl --context lobu-prod -n memory-benchmark exec dolphinbench-runner -- /data/agent-memory-benchmark/deploy/dolphinbench-hermes/bootstrap.sh
```

`bootstrap.sh` is safe to run again. It writes `/data/env.sh`.

## 3. Sign in twice

Two separate ChatGPT logins, so the agent and the judge never share a
single-use refresh token. Each prints a code to enter at
https://auth.openai.com/codex/device. The agent login runs a Codex CLI device
login in a temporary folder and hands the tokens to Hermes: codes from Hermes's
own device flow at the pinned revision were refused.

```bash
EXEC='kubectl --context lobu-prod -n memory-benchmark exec -it dolphinbench-runner -- bash -lc'
# Agent (Hermes)
$EXEC 'source /data/env.sh && cd /data/agent-memory-benchmark && /data/controller/bin/python -m integrations.hermes_chatgpt login --hermes-python "$DOLPHINBENCH_HERMES_PYTHON"'
# Judge (Codex CLI)
$EXEC 'source /data/env.sh && codex login --device-auth'
```

## 4. Run the built-in memory control and Lobu

Morgan's first 600 history messages cover 77 tests. Run upstream's built-in
memory as the control and compare it with upstream's published results; the
Lobu run uses the same slice.

```bash
$EXEC 'source /data/env.sh && /data/agent-memory-benchmark/deploy/dolphinbench-hermes/lobu.sh'
$EXEC 'cd /data/agent-memory-benchmark && \
  OUT=/data/runs/builtin-morgan-600 deploy/dolphinbench-hermes/run.sh builtin --pilot-personas morgan --pilot-prefix 600 && \
  OUT=/data/runs/lobu-morgan-600 deploy/dolphinbench-hermes/run.sh lobu --pilot-personas morgan --pilot-prefix 600'
$EXEC 'cd /data/agent-memory-benchmark && python3 scripts/compare-dolphin-published.py \
  --run /data/runs/builtin-morgan-600/run --upstream /data/dolphinbench --published hermes/gpt-5.6-luna/builtin'
```

`lobu.sh` starts a disposable Lobu 26 server with local embeddings and no model
provider keys, so its memory cost is $0. Lobu keeps its loopback bind; a small
forwarder exposes it only on the pod's Docker bridge (`172.17.0.1`), which only
agent containers can reach. It writes `/data/lobu-env.sh` (mode 600).

`run.sh` writes the run configuration, then runs `prepare`, `ingest` and
`evaluate` through `scripts/run-dolphin-full.py` with the ChatGPT judge. Logs go
to `$OUT/*.log`; it runs detached, so the exec can return. Re-running
`bootstrap.sh` re-applies a changed patch, so do it only when no run is active.

## Speed

A persona's history must be ingested in order, one message per agent turn, so
a 600-message slice takes about 28 s × 600 ≈ 4.7 hours. Run personas as
separate runs to use that time in parallel; within a run, tests and personas
use separate worker processes (upstream's Hermes adapter keeps per-turn
settings in process-wide state, so threads cannot share it).

`bootstrap.sh` builds the agent image from upstream's, then pre-installs the
packages Hermes installs on demand at the start of every session
(`provider.bedrock`, `tts.edge`, versions from the pinned Hermes registry).
Every turn runs in a fresh container, so without this each turn reinstalled
them, about 6 s per turn.
