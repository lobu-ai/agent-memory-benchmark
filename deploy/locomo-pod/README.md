# LoCoMo competitors in the benchmark pod

Runs Mem0, Hindsight, Letta and Supermemory self-hosted inside the
`dolphinbench-runner` pod (`deploy/dolphinbench-hermes/runner.yaml`) for the
`configs/locomo-1540.<system>.json` runs. Everything lives under `/data/locomo`.

| Service | Version | How it runs | Address in the pod |
| --- | --- | --- | --- |
| OpenCode Go proxy | `opencode_proxy.py` | python3 process | `127.0.0.1:19400`, `172.17.0.1:19400` |
| Hindsight | 1.3.1 | container `locomo-hindsight` (`ghcr.io/vectorize-io/hindsight:1.3.1`) | `127.0.0.1:19401` |
| Letta | 0.16.8 | container `locomo-letta` (`letta/letta:0.16.8`) | `127.0.0.1:19402` |
| Supermemory Local | 0.0.9 | release binary `supermemory-server-linux-x64` | `127.0.0.1:19403` |
| Ollama (Letta's embedder) | 0.40.22 | container `locomo-ollama` | `127.0.0.1:19434` |
| Mem0 OSS | 2.2.1 | in-process library, venv `/data/locomo/venvs/mem0` | none |
| Lobu | the version under test | `lobu.sh <version>`: `lobu run`, embedded Postgres | `127.0.0.1:19410` (worker proxy 19411) |

## LLM and embeddings

Every system that calls an LLM uses `deepseek-v4.1-flash`, the shared reader's
model, through the proxy. The proxy forwards `/v1/*` to OpenCode Go's
OpenAI-compatible endpoint, substitutes the key read from
`/data/auth/opencode-go.key`, and adds the `x-opencode-session` and
`User-Agent` headers OpenCode Go and Cloudflare require. Clients send a
placeholder key. It streams responses, so SSE works.

Embeddings stay local, each system using its own default:

| System | Embedder |
| --- | --- |
| Mem0 | `BAAI/bge-small-en-v1.5` via sentence-transformers (adapter default) |
| Hindsight | `BAAI/bge-small-en-v1.5` (local default), reranker `hindsight-ai/hs-rerank-1` |
| Letta | `nomic-embed-text` served by the local Ollama container |
| Supermemory | `Xenova/bge-base-en-v1.5`, 768d (local default) |

Two adapters make no LLM calls: Letta's archive adapter, and Supermemory's,
which writes chunks through `/v4/memories`. The proxy log of the smoke run
shows no chat calls from either. Supermemory rerank stays off (see
`METHODOLOGY.md`).

Hindsight consolidates asynchronously after a synchronous retain. The adapter's
ingest waits until the bank has no pending or processing operations (up to
`HINDSIGHT_SETTLE_TIMEOUT`, default 3600 s), so questions see the consolidated
memory, as the Lobu arm waits for indexing. Each query reranks every candidate
with the local cross-encoder on CPU, which takes about 6-10 s per question.

## Start

The commands use the `k` and `pod` shell functions from
[deploy/dolphinbench-hermes/README.md](../dolphinbench-hermes/README.md#1-create-the-runner).
Put the reader's OpenCode Go key in place first. It is read from your local
file, so it never appears in a command line or the shell history:

```bash
k exec -i dolphinbench-runner -- sh -c 'umask 077; mkdir -p /data/auth; cat > /data/auth/opencode-go.key; chmod 600 /data/auth/opencode-go.key' < /path/to/opencode-go.key
pod 'git clone https://github.com/lobu-ai/agent-memory-benchmark /data/locomo/agent-memory-benchmark'
pod /data/locomo/agent-memory-benchmark/deploy/locomo-pod/start.sh
```

The proxy reads the key when it starts, so after replacing the key run
`start.sh --restart`.

`start.sh` installs what is missing (bun, the checksummed Supermemory binary,
the Mem0 venv, images) and starts whatever is not running; `--restart`
restarts this stack's services. It touches only `locomo-*` containers, the
`locomo*` network and volumes, ports 19400-19434 and `/data/locomo`. Logs are
in `/data/locomo/logs`. The pod's Docker daemon places containers outside the
pod's cgroup, so each container has its own memory and CPU cap.

## Run

```bash
pod 'cd /data/locomo/agent-memory-benchmark && source deploy/locomo-pod/env.sh && bun install &&
  bun run scripts/run.ts --config configs/locomo-1540.hindsight.json'
```

For Lobu, start a fresh install of the published version first; `lobu.sh`
writes its address, workspace and token to `/data/locomo/lobu-env.sh`:

```bash
pod 'cd /data/locomo/agent-memory-benchmark && deploy/locomo-pod/lobu.sh 28.0.0 &&
  source deploy/locomo-pod/env.sh && source /data/locomo/lobu-env.sh &&
  bun run scripts/run.ts --config configs/locomo-1540.lobu.json'
```

`env.sh` reads the Supermemory Local key and the reader's OpenCode Go key from
their files when sourced. Run one system per config; reports land in
`results/locomo-1540/`.

When you are done, remove the key with `pod 'rm -f /data/auth/opencode-go.key'`,
then copy out the reports and stop or remove the runner as
[step 5 of the runner guide](../dolphinbench-hermes/README.md#5-stop-or-remove-the-runner)
describes.
