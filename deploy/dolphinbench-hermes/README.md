# DolphinBench with Hermes on the ChatGPT subscription

Reproduces DolphinBench's Hermes runs in a Kubernetes pod, with the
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

Any Kubernetes cluster that allows privileged pods and has an x86-64 node
works; the manifest schedules the pod only on such a node. Two shell functions keep the commands short; define them in each shell
you use (bash or zsh):

```bash
CONTEXT=<your kubectl context>
k() { kubectl --context "$CONTEXT" -n memory-benchmark "$@"; }
pod() { k exec -it dolphinbench-runner -- bash -lc "$1"; }

k apply -f deploy/dolphinbench-hermes/runner.yaml
k wait pod/dolphinbench-runner --for=condition=Ready --timeout=10m
```

The pod is privileged because it runs its own Docker daemon. Agent turns run in
containers inside it, so they cannot read the controller's files.

The volume holds everything the runner needs: tools, images, logins and run
data. Set `storageClassName` in `runner.yaml` to a class your cluster has
(k3s ships `local-path`). Ours has a `Retain` reclaim policy, so the data
survives even a deleted claim until you remove it on purpose (step 5).

## 2. Copy the benchmark repository and prepare the pod

```bash
git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf /tmp/amb.tgz -T -
k cp /tmp/amb.tgz dolphinbench-runner:/data/amb.tgz
pod 'rm -rf /data/agent-memory-benchmark && mkdir -p /data/agent-memory-benchmark && tar -xzf /data/amb.tgz -C /data/agent-memory-benchmark'
pod /data/agent-memory-benchmark/deploy/dolphinbench-hermes/bootstrap.sh
```

`bootstrap.sh` is safe to run again. It writes `/data/env.sh`.

## 3. Sign in twice

Two separate ChatGPT logins, so the agent and the judge never share a
single-use refresh token. Each prints a code to enter at
https://auth.openai.com/codex/device. The agent login runs a Codex CLI device
login in a temporary folder and hands the tokens to Hermes: codes from Hermes's
own device flow at the pinned revision were refused.

```bash
# Agent (Hermes)
pod 'source /data/env.sh && cd /data/agent-memory-benchmark && /data/controller/bin/python -m integrations.hermes_chatgpt login --hermes-python "$DOLPHINBENCH_HERMES_PYTHON"'
# Judge (Codex CLI)
pod 'source /data/env.sh && codex login --device-auth'
```

## 4. Run the built-in memory control and Lobu

Morgan's first 600 history messages cover 77 tests. Run upstream's built-in
memory as the control and compare it with upstream's published results; the
Lobu run uses the same slice.

```bash
pod 'source /data/env.sh && /data/agent-memory-benchmark/deploy/dolphinbench-hermes/lobu.sh'
pod 'cd /data/agent-memory-benchmark && \
  OUT=/data/runs/builtin-morgan-600 deploy/dolphinbench-hermes/run.sh builtin --pilot-personas morgan --pilot-prefix 600 && \
  OUT=/data/runs/lobu-morgan-600 deploy/dolphinbench-hermes/run.sh lobu --pilot-personas morgan --pilot-prefix 600'
pod 'cd /data/agent-memory-benchmark && python3 scripts/compare-dolphin-published.py \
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

## 5. Stop or remove the runner

Copy out what you want to keep first. A report that backs a published number
goes into `docs/` through a pull request; raw run directories stay local:

```bash
k cp dolphinbench-runner:/data/runs/<name> results/<name>
# LoCoMo and LongMemEval reports, if you ran deploy/locomo-pod
k cp dolphinbench-runner:/data/locomo/agent-memory-benchmark/results results/locomo-pod
```

Between rounds, delete only the pod. That frees the node's CPU and memory and
keeps the logins, images and runs on the volume. Stop the services inside first
so their databases shut down cleanly:

```bash
pod 'docker ps -q | xargs -r docker stop -t 60'
k delete pod dolphinbench-runner
```

`k apply -f deploy/dolphinbench-hermes/runner.yaml` brings the pod back on the
same volume without another bootstrap. Nothing inside restarts on its own, so
start `lobu.sh` again when you need it. If you set up the LoCoMo stack, put its
key back first and then run `deploy/locomo-pod/start.sh`.

To remove everything, including the volume and its data, switch the volume to
`Delete` first. With a `Retain` class, deleting the claim alone leaves the data
on the node's disk:

```bash
kubectl --context "$CONTEXT" patch pv "$(k get pvc dolphinbench-data -o jsonpath='{.spec.volumeName}')" \
  -p '{"spec":{"persistentVolumeReclaimPolicy":"Delete"}}'
kubectl --context "$CONTEXT" delete -f deploy/dolphinbench-hermes/runner.yaml
```

Starting again from nothing means steps 1 to 3: the bootstrap and both logins.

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
