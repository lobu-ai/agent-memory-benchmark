# Published memory benchmarks

This is the public [Lobu benchmark repository](https://github.com/lobu-ai/agent-memory-benchmark),
separate from the application monorepo. Existing published results:
https://lobu-ai.github.io/agent-memory-benchmark/. New local experiments are not
published to that leaderboard and do not establish a Lobu performance advantage.

| Published benchmark | Integration | What remains |
| --- | --- | --- |
| [LongMemEval V1](https://github.com/xiaowu0162/LongMemEval) | Existing converter, command adapters and QA runner; new isolated OpenCode reader and gold-leak regression checks | Existing oracle/subset suites and substring proxy are diagnostic, not official full-set accuracy |
| [LongMemEval V2](https://github.com/xiaowu0162/LongMemEval-V2) | Native Memory backends: SQLite FTS/no-memory, public Lobu event adapter, typed trajectory/state ontology, hybrid RRF; upstream prompting, context limiter and graders | Full vision and enterprise runs, repeated trials, general LLM fact/entity extraction, verified remote snapshots |
| [DolphinBench](https://github.com/mem0ai/dolphinbench) | Native participant adapter, frozen persona-specific raw SQLite memory, actual OpenCode HTTP recorder and supplied mock MCP action loop | Full 13,539-source / 600-test run with fixed Azure judge; Lobu-backed memory and remote freeze/accounting |

## Reproducible environment and contract checks

Tested with Python 3.14, Bun 1.4.0, Node.js 26, OpenCode 2.0.32, and the installed
`opencode-go/deepseek-v4.1-flash` model. V4.1 is the exact available model;
it is not V4. Reuse existing OpenCode authorization. No credentials are copied
into this repository or model prompts.

```sh
bun install --frozen-lockfile
bun run typecheck
bun test
python3 -m unittest scripts/test_ontology_benchmark.py
python3 -m venv .venv
.venv/bin/python -m pip install -r integrations/requirements-v2-context.txt

git clone https://github.com/mem0ai/dolphinbench.git /tmp/dolphinbench
git -C /tmp/dolphinbench checkout --detach 81cb6f8405b40a9e76089cef650806a80af06ea2
git clone https://github.com/xiaowu0162/LongMemEval-V2.git /tmp/LongMemEval-V2
git -C /tmp/LongMemEval-V2 checkout --detach 2cc8c540bdb87fe6761629b585e727e1c4704520
DOLPHINBENCH_ROOT=/tmp/dolphinbench \
LONGMEMEVAL_V2_ROOT=/tmp/LongMemEval-V2 \
.venv/bin/python -m unittest discover -s tests -v
```

CI installs the smaller `requirements-contracts.lock.txt` and runs native
contract tests without model calls. Missing upstream paths produce explicit
skips. The launchers check upstream revisions and tracked changes. Untracked
Python files are not authenticated, and this is not an OS sandbox for arbitrary
executables. Keep upstream checkouts dedicated and trusted.

The V2 processor counts/truncates real context using upstream's Qwen3.5-9B
processor. It downloads processor/tokenizer files; the custom reader does not
load Qwen model weights. Full canonical vision inference has additional upstream
requirements.

## Disposable local Lobu

The ontology fixture pins `@lobu/cli@25.0.0`, the npm stable release verified on
2026-12-03. The earlier 24.4.0 receipts remain unchanged for comparison. In one terminal:

```sh
bun install --cwd fixtures/ontology --frozen-lockfile
cd fixtures/ontology
env -u DATABASE_URL \
  LOBU_CONTEXT=memory-benchmark-disposable \
  LOBU_API_URL=http://localhost:8917 \
  LOBU_DATA_DIR=/tmp/lobu-memory-benchmark-data \
  LOBU_ALLOW_EPHEMERAL_ENCRYPTION_KEY=1 WORKER_PROXY_PORT=8137 \
  node_modules/.bin/lobu run --port 8917
```

This creates a separate embedded database and applies the synthetic fixture.
Do not reuse production data. The loopback helpers bootstrap their own local
credential into child environments only; they do not log it or select a cloud
workspace. Keep the runtime alive until the run finishes; an ephemeral encryption
key is only suitable for this disposable installation. Stop it afterward.

In another terminal at repository root, check actual ontology behavior:

```sh
python3 scripts/ontology-benchmark.py --base-url http://localhost:8917 \
  --runtime-ref @lobu/cli@25.0.0 --output results/local-ontology-conformance.json
```

The 24.4.0 run passed 19/20 cases: `automation-event-schema` failed because the
declared event metadata decision enum was absent from the extraction contract.
The 25.0.0 run passed **20/20** after removing the retired
`execution_config.executor` setting from the fixture. The live SDK documents
unassigned analysis as external-client execution by default. The first attempt
with the legacy setting is retained separately (13 passed, 1 failed, 6 blocked).
These are scripted conformance results, not natural-language retrieval scores.

## V2: matched bounded comparison

Download official data with an explicit dataset revision. Trajectories alone
are about 1.2 GB; this text-only experiment needs no screenshot archives:

The pinned release has 451 questions: 240 web and 211 enterprise; 29 include
query images and 156 use LLM grading. The bounded run below selects only five
web/text questions with deterministic grading.

```sh
HF_HOME=/tmp/lme-hf-cache HF_HUB_DISABLE_XET=1 .venv/bin/python - <<'DATA'
from huggingface_hub import hf_hub_download
for name in ('questions.jsonl', 'haystacks/lme_v2_small.json', 'trajectories.jsonl'):
    hf_hub_download('xiaowu0162/longmemeval-v2', name, repo_type='dataset',
        revision='f152293e235517d504809563c833d7190b8c713b', local_dir='/tmp/lme-v2-public')
DATA
.venv/bin/python scripts/prepare-v2-subset.py \
  --data /tmp/lme-v2-public --output /tmp/lme-v2-five --count 5 --domain web
HF_HOME=/tmp/lme-hf-cache .venv/bin/python scripts/run-v2-local.py \
  --base-url http://localhost:8917 --upstream /tmp/LongMemEval-V2 \
  --runtime-ref @lobu/cli@25.0.0 \
  --inputs /tmp/lme-v2-five --output results/custom-opencode-v2-matched \
  --model opencode-go/deepseek-v4.1-flash --context-tokens 16000
```

Use a new output directory for another run. Question selection is the first
five lexicographic web questions with text inputs and deterministic graders;
selection does not inspect answers. **All 100 published trajectories (1,737
states) in their shared small haystack are retained.** Input hashes and the
Hugging Face revision are written to a manifest. Gold answers stay with the
native grader and never enter the memory backend.

All arms use top-k 8 and the same text-only reader: temperature 0, maximum
8,000 output tokens **per response**, upstream 16,000 memory-context token limit. OpenCode
can insert its fixed continuation instruction after a response hits that limit.
The custom V2 recorder allows only that exact instruction immediately after a
captured `length` response, retains every response and includes all its usage.
This is an additional difference from the canonical single-response reader.
Arbitrary added user input fails validation. Dolphin's trace validator does not
permit these continuations. The recorder
captures actual request/response bodies and reconciles per-response usage to
session totals, including reasoning. Title model calls are disabled. Request
headers are never recorded. Each reader session uses an empty working/config
directory with tools denied. `custom_reader.json` explicitly marks this as a
custom text-only experiment; upstream sampling flags do not override these
settings. Any question images cause an error rather than silent removal.

The native `post_query_hook` now records a label-free inventory of source IDs,
lengths and hashes before context truncation. It is evaluation metadata and is
never added to reader input. The verification report compares that inventory
with source prefixes still visible after budgeting. These counts are **not
retrieval recall**: the integration does not use relevance labels. Answer
correctness alone cannot distinguish a missed source, discarded evidence and
a reader reasoning error.

Interrupted calls leave `.inflight` markers. Do not remove them or repeat paid
calls blindly. Stop the runner, then reconcile a specific arm using its complete
HTTP capture and exported session (this command makes no model calls):

```sh
python3 scripts/reconcile-opencode-captures.py \
  --output results/custom-opencode-v2-matched/fts \
  --model opencode-go/deepseek-v4.1-flash --recover
```

It rejects missing or inconsistent evidence. Completed calls are reused by
prompt SHA-256 and actual model. Rerun the original `run-v2-local.py` command
with `--resume` only after reconciliation. Failed development attempts remain
separate: the matched run's cost is not the total cost of all debugging work.

Verify all five completed arms without inference or service calls. This checks
input hashes, reconciles HTTP/session usage, matches graded text to actual model
output, and recomputes the native deterministic grades and aggregate totals:

```sh
.venv/bin/python scripts/verify-v2-run.py \
  --run results/custom-opencode-v2-matched --inputs /tmp/lme-v2-five \
  --upstream /tmp/LongMemEval-V2 --output /tmp/v2-verified.json
```

| Arm | Storage and retrieval |
| --- | --- |
| none | Empty memory, with the same ingestion inputs |
| fts | Durable raw-state SQLite FTS5 BM25 |
| lobu | Append-only events, ranked public `search_memory` then full `read_knowledge(content_ids)`, with scope verification |
| ontology | Typed trajectory/state-fragment entities and native source edges; PostgreSQL lexical ranking through public SQL; complete sources fetched and SHA-256 verified |
| hybrid | The same entities plus linked raw events; reciprocal-rank fusion, constant 60, with the same final top-k |

The ontology arm deterministically models the published workflow schema. It
preserves full state text, URLs, actions, outcomes and screenshot references;
it does **not** perform LLM entity extraction, infer business relationships, or
use the saved edges for answer retrieval. It measures structured storage and
lexical ranking, not a knowledge-graph reasoner. Entity metadata has size limits,
so text is stored in 8,000-character fragments, grouped by source state for
ranking, then reassembled and hash checked. SQL JSON-cell truncation markers
are never treated as evidence. A single full-haystack ranking query exceeded
the public five-second SQL timeout. Ranking now covers every state in bounded
source batches, using absolute `ts_rank_cd` scores and merging their top-k;
each state stays in one batch. This preserves the global ordering without
truncating the haystack, at the cost of more public API requests. This also measures retrieval/chunking choices,
so a score difference cannot be attributed solely to structured storage.

The existing `lobu_agentic_adapter.py` remains available through
`benchmark_command`; its Gemini-extracted subject/attribute facts are stored in
event metadata and are not an entity graph. Extraction cost/coverage needs its
own accounting before using it in a competitive result. Incremental trajectory
inserts now retain prior supersession candidates in the same scope.

Local FTS supports verified snapshots, including screenshots in vision mode.
External command and ontology snapshots fail explicitly; a local label or replay
is not proof of a remote service checkpoint. Full canonical vision runs still
use the native endpoint/model flow in upstream documentation, with
`--model Qwen/Qwen3.5-9B` and the operator's reader endpoint. Web/enterprise,
images, full question sets and repeated trials are separate coverage requirements.

## DolphinBench: actual action trace

The concrete runtime is `integrations/opencode_dolphin_runtime.py`. Its local
OpenCode plugin records actual native HTTP bodies, exact settings, tool schemas,
responses and usage. A controller-owned connection opens exactly the supplied
mock MCP and registers its tools directly. Coding tools, Code Mode, web,
subagents and real service connections are disabled. The dated user message is
preserved exactly. Context rewrites, compaction, auxiliary model calls, incomplete
usage and unsupported transports fail closed. No system prompt or token counts
are guessed from session exports. Bridge capability tokens stay outside model
inputs and traces.

Run the disclosed two-interaction smoke:

```sh
.venv/bin/python scripts/run-dolphin-smoke.py --upstream /tmp/dolphinbench \
  --output results/custom-opencode-dolphin-native \
  --model opencode-go/deepseek-v4.1-flash --confirm-paid-calls
```

It ingests the first chronological Morgan message, freezes its real SQLite
state, executes the first published test with a fresh session and real supplied
mock app, validates the native trace and checks the checkpoint again. The native
deterministic action assertion passed in the observed run. The fixed Azure
judge criterion is explicitly **ungraded**; `score` is null. This truncated-history
smoke is not a full DolphinBench score or a Lobu-memory result.

For the full native lifecycle, copy
`configs/dolphinbench.participant.example.json` to `/tmp/dolphin-run.json`, replace
absolute paths, and use a new output directory. Set `DOLPHIN_MODEL` to the same
model pinned in `runtime_identity`, and `DOLPHIN_CAPTURE_DIR` to a durable absolute
capture directory. Use the upstream-required Azure authorization for
`gpt-5.6-sol`, medium reasoning (`AZURE_OPENAI_ENDPOINT` and
`AZURE_OPENAI_API_KEY`); no new login or judge credentials were provisioned here.

```sh
export DOLPHIN_MODEL=opencode-go/deepseek-v4.1-flash
export DOLPHIN_CAPTURE_DIR=/tmp/dolphin-full-captures
.venv/bin/python -m integrations.run_upstream dolphinbench --upstream /tmp/dolphinbench -- \
  prepare --config /tmp/dolphin-run.json
.venv/bin/python -m integrations.run_upstream dolphinbench --upstream /tmp/dolphinbench -- \
  ingest --config /tmp/dolphin-run.json --confirm-paid-calls
.venv/bin/python -m integrations.run_upstream dolphinbench --upstream /tmp/dolphinbench -- \
  evaluate --config /tmp/dolphin-run.json --confirm-paid-calls
.venv/bin/python -m integrations.run_upstream dolphinbench --upstream /tmp/dolphinbench -- \
  package --config /tmp/dolphin-run.json
```

The runner has no `--limit`. Ingestion includes 13,539 source interactions across
three isolated personas, then 600 action tests and fixed-judge grading. Do not
present a partial run as a submission. The participant adapter currently uses
raw SQLite memory; adapting Lobu requires provider-verified frozen state and
complete memory-processing costs. Failed/uncertain attempts cannot be silently
repeated or omitted from phase accounting. The model-free fixture is only a
contract-test fixture.

## Full runs (all text-only V2 questions; full DolphinBench)

Full runs execute on a dedicated host, not a development laptop: one disposable
Lobu install, many concurrent OpenCode sessions and CPU embeddings for hours.
Copy the exact OpenCode build used here (v2.0.32, SHA-256
`140fe54b11cc6e11b6cb19c74ee0780cd0798c3d015f3c343df3484db21988b5`) into a
private `bin/` and put it first on `PATH`; do not replace the host's own install.

**Concurrent OpenCode sessions need isolation.** OpenCode keeps sessions (and,
for console logins, credentials) in one local SQLite database. More than a few
concurrent `opencode run` processes sharing it fail with `Failed to execute
statement` or `UnexpectedStatus: 500`. Set `BENCH_OPENCODE_ISOLATED=1`: each
session then gets a private data directory, and the host's existing OpenCode Go
API key is passed through the child environment only
([opencode_env.py](../integrations/opencode_env.py)). It is never written to
config, traces or model input. A console login stored only in the database
cannot be used this way.

Both runtimes retry transient failures and keep every failed attempt's capture
and actual exported cost: V2 under `failed-captures/` with
`opencode-reader-failed.jsonl`; DolphinBench in the adapter's attempt record
(`max_attempts`), with the mock app state restored before each retry.

**Substitute judges (noncanonical).** The canonical LLM judges (V2: gpt-5.2,
medium reasoning; DolphinBench: Azure gpt-5.6-sol, medium) were unavailable.
`--judge-model opencode-go/deepseek-v4.1-flash` routes the upstream judge prompts
through OpenCode, keeping upstream prompt construction and verdict parsing
([opencode_judge.py](../integrations/opencode_judge.py)). Every judgement is
captured and ledgered; such grades are never an official score or submission.

V2, every text-only question of a domain (web 225, enterprise 197; the 29 image
questions are excluded, never stripped), staged so the host is not overloaded:

```sh
python scripts/prepare-v2-subset.py --data "$V2_DATA" --domain web --all-text \
  --output results/custom-opencode-v2-full-inputs/web
COMMON="--base-url http://localhost:8917 --upstream ../LongMemEval-V2 --runtime-ref @lobu/cli@25.0.0 \
  --model opencode-go/deepseek-v4.1-flash --context-tokens 16000 --reader-concurrency 3 \
  --judge-model opencode-go/deepseek-v4.1-flash --require-indexed --index-wait-seconds 21600"
BENCH_OPENCODE_ISOLATED=1 python scripts/run-v2-local.py $COMMON --parallel-arms \
  --inputs results/custom-opencode-v2-full-inputs/web --output ../results/v2-full-web --arms lobu hybrid ontology
BENCH_OPENCODE_ISOLATED=1 python scripts/run-v2-local.py $COMMON --parallel-arms --resume \
  --inputs results/custom-opencode-v2-full-inputs/web --output ../results/v2-full-web --arms none fts
```

DolphinBench, both memory arms over the full history. Personas run in
parallel; each persona's history stays strictly chronological
([run-dolphin-full.py](../scripts/run-dolphin-full.py)). The Lobu arm
([dolphin_lobu.py](../integrations/dolphin_lobu.py)) keeps the same runtime,
prompt, top-k and context item shape as the SQLite control; only storage and
ranking differ. Its freeze waits for completed public indexing receipts, then
records a provider-side SQL digest that every test re-checks.

```sh
export BENCH_OPENCODE_ISOLATED=1 DOLPHIN_MODEL=opencode-go/deepseek-v4.1-flash
for arm in fts lobu; do
  DOLPHIN_CAPTURE_DIR=$PWD/../captures/dolphin-$arm python scripts/run-dolphin-full.py ingest \
    --upstream ../dolphinbench --config configs/runs/dolphin-full-$arm.example.json --confirm-paid-calls
  DOLPHIN_CAPTURE_DIR=$PWD/../captures/dolphin-$arm python scripts/run-dolphin-full.py evaluate \
    --upstream ../dolphinbench --config configs/runs/dolphin-full-$arm.example.json --confirm-paid-calls \
    --judge-model opencode-go/deepseek-v4.1-flash
done
```

Stored ingestion memories contain the conversation only (user, assistant text,
tool calls and results). An earlier version also stored each call's request
settings, i.e. the full tool schemas, which made eight retrieved memories about
190k prompt tokens and matched every query lexically; that run was discarded.

## Budget-bounded pilot (run this before any full run)

A full DolphinBench run costs roughly $300 of OpenCode Go allowance (13,539
agent sessions per arm) and about two days of sequential ingestion; the Go
plan caps usage at $60/month. Run the pilot first and only fund full runs the
pilot justifies. Pilot results: [pilot report](pilot-2026-12-03.md).

- **Agent/reader:** `opencode-go/deepseek-v4.1-flash`. The free
  `opencode/deepseek-v4.1-flash-free` tier returns `FreeUsageLimitError` (429)
  after a handful of calls and cannot carry benchmark runs.
- **Judge:** the same Flash model through OpenCode. DeepSeek V4 Pro on Go is
  charged ~$0.024 per verdict (about 80x Flash); Flash agreed with Pro on all
  13 overlapping verdicts. `scripts/judge-agreement.py` re-asks recorded judge
  prompts with a second model (free `opencode-go/beam-contributor`) and reports
  agreement; `muse-*` models are not compatible with the HTTP recorder.
- **Hard cap:** a watchdog on the run host sums the actual allowance reported in
  every captured response and SIGSTOPs all pilot jobs at the cap.

DolphinBench pilot (one persona, deliberately not the official protocol):

```sh
P="--raw-history --pilot-personas morgan --pilot-tests 40"
python scripts/run-dolphin-full.py ingest   $P --upstream ../dolphinbench --config configs/runs/dolphin-pilot2-fts.example.json --confirm-paid-calls
python scripts/run-dolphin-full.py evaluate $P --upstream ../dolphinbench --config configs/runs/dolphin-pilot2-fts.example.json \
  --confirm-paid-calls --judge-model opencode-go/deepseek-v4.1-flash --test-workers 2
```

- `--raw-history` writes each dated history message verbatim to memory with no
  agent processing ($0 ingestion). It isolates retrieval over raw append-only
  events; the official protocol processes every message through the agent.
- `--pilot-tests 40` is a seeded sample; `--pilot-prefix N` instead keeps only
  tests whose load-bearing facts lie in the first N messages. Labels select
  tests only; they never reach the agent.
- One-shot arms inject the top 8 memories for the raw request (as before).
  **Tool arms** (`integrations/dolphin_tools.py`) inject nothing and give the
  agent read-only `memory_search` / `memory_read` tools over the same store
  (`integrations/memory_bridge.py`, `opencode_dolphin_tools_runtime.py`).
  `memory_from` reuses another run's frozen memory: the ingest stage copies the
  store (or the Lobu scope tag and write ledger) and re-verifies its checkpoint.
- Grading aligns each mock-app log entry with the agent's actual tool call
  before upstream validation (`align_app_calls`): the mock app logs
  server-filled defaults the model never sent, which upstream's exact-match
  check otherwise rejects.
- `scripts/summarize-full-runs.py --dolphin-release ../dolphinbench` adds a
  reader-independent retrieval score: whether the memories that reached the
  agent (injected or returned by its own tool calls) contain every history
  message behind the test's load-bearing facts. Paired arms get exact McNemar
  tests.

### Query the SQLite control file through a paired device

This DolphinBench arm uses the original frozen FTS5 file on the run host. Its
agent sees the same `memory_search` and `memory_read` tools as the FTS control.
The bridge calls the benchmark connector's two actions through Lobu. The
connector runs read-only SQLite on the device and neither creates a copy of the
file nor ingests its rows into Lobu.

1. Start the disposable ontology fixture on the run host and pair a device
   worker to that installation using the operator's local login. The fixture
   includes `bench-local-sqlite-memory`.
2. Create a connection to that connector in the disposable workspace. Set
   `shell_connection_id` to the device's authorized `os.shell` connection and
   `db_path` to the absolute path of the original FTS run's
   `benchmark-raw-fts/morgan/events.sqlite` file on that device.
3. Copy `configs/runs/dolphin-pilot2-device-sqlite.example.json` to a local
   `*.mini.json` file in the same directory. Set `memory_from` to the FTS run
   directory and fill in `device_targets.morgan` with the connection ID and the
   two exact operation keys discovered through `operations.listAvailable`.
4. Run `ingest` for the same persona and test sample. This stage confirms the
   source checkpoint and reads a witness row through the paired device.
   Then run `evaluate` with the same model, sample, and judge as the FTS arm.
5. Run `scripts/summarize-full-runs.py` with `--dolphin-prefix dolphin-pilot2`
   and `--dolphin-release <dolphinbench>` to compare outcomes and source recall
   against the direct FTS5 tool arm on the same questions.

In the example configs, release and output paths resolve from the config
directory. `./` paths in `runtime_argv` and `memory_from` resolve from this
repository. Keep machine-specific config and raw captures local.

Lobu runtime settings for bulk loads (all supported env overrides):
`EMBEDDINGS_TIMEOUT_MS=600000`, `EMBED_BACKFILL_SCAN_TIMEOUT=120s`,
`NODE_OPTIONS=--max-old-space-size=3072`. The backfill batch (100 events) and
its 5-minute schedule are hard-coded, which caps embedding at about 1,200
events/hour. Readiness checks must use `adapters/lobu_ready.py` (each event
confirmed once); replaying every pending receipt in a tight loop preceded a
Lobu heap exhaustion. After a Lobu crash, stop the orphaned embedded Postgres
(`postmaster.pid` in the data dir) before restarting.

## Results and effort

Local evidence is under `results/custom-opencode-*`; it is ignored by Git.
The checked-in verification report records scores, limitations, hashes and
artifact paths without publishing new leaderboard claims. Earlier oracle V1
and empty-haystack V2 smoke results are superseded as comparison evidence by
the matched real-history run; they remain diagnostic artifacts only.

The five-question run is a reproducible integration proof, one trial, text-only,
web-only. It is too small to establish superiority. OpenCode reports nominal
session/list costs, not invoice receipts; paid judge and infrastructure costs
are separate. The ontology conformance failure remains visible.

A complete V2 study with vision and repeated trials needs a configured canonical
reader and substantially more ingestion/model time. Allow roughly 1–2 further
engineering days for image support in the ontology arm, reader/judge setup and
run validation, plus execution time; existing GPU/endpoint readiness changes
that estimate. A Lobu-backed Dolphin
participant still needs remote freeze and cost reconciliation, realistically
another 1–3 engineering days plus validation. A full Dolphin run takes many
hours at this interaction count; parallelism/rate limits and judge availability
determine actual duration. These are estimates, not completed results.

### Explicit ranked search and payload expansion

Both `read_knowledge(query=...)` and `search_memory` support ranked search.
The live Lobu 25 contract test confirms query-dependent matches through both
paths. Query/list reads return bounded payloads, whereas
`read_knowledge(content_ids)` provides full-fidelity text. The new raw Lobu and
V2 hybrid arms use `search_memory` with scoped `content_limit`, then expand
ranked event IDs and verify scope/completeness. Search order is preserved.
Earlier bounded-read results remain distinct from complete-state and explicitly
truncated source representations. An intermediate claim that query reads did
not search was incorrect. See the [Lobu 25 verification](lobu-25.0.0-benchmark-verification-2026-12-03.md).

### Diagnosing whole-state budget rejection

The pinned native V2 harness retains a prefix of whole context items. If its
first retrieved state exceeds 16,000 tokens, it drops every item. Report both
pre-budget source IDs and reader-visible source IDs; a zero-context answer
cannot measure the usefulness of the retrieved text.

A separate, explicitly noncanonical diagnostic uses `--source-head-chars 8000`
on `scripts/run-v2-local.py`, with a new output directory. Every retrieval arm
then presents the first 8,000 characters of each ranked state, before the same
native tokenizer/budget. All full source histories remain indexed. This is a
generic prefix policy, not query-aware passage selection; it can omit relevant
text later in a state. Never combine its scores with complete-state scores.
The verifier hashes each returned representation against the published source
using the declared policy.

Check the actual public retrieval contract before paid runs:

```sh
.venv/bin/python scripts/check-lobu-search.py \
  --base-url http://localhost:8918 --runtime-ref @lobu/cli@25.0.0 \
  --output /tmp/lobu-search-contract.json
```

This writes synthetic events in fresh isolated scopes on the disposable
loopback install, verifies query-dependent top matches and a 58,051-character
full payload, and checks that a foreign-scope match is excluded. It makes no
model calls and does not remove retained history.

### Semantic indexing readiness gate

Full-text visibility is not vector readiness. `save_memory` returns live
`indexing_status` and `searchable`; an idempotent replay returns the same ID
with `created: false` and refreshed readiness. The raw and hybrid adapters now
retain original idempotency keys and can verify every event through those public
receipts. For a warmed semantic comparison add `--require-indexed` (with a finite wait, default
`--index-wait-seconds 300`) to a **new** run. Pending/unknown states, changed IDs
or a replay that creates an event stop the affected arm before its reader calls.
Configure sufficient adapter timeout if raising the wait beyond the runner's
default. The verifier requires a complete receipt count on raw/hybrid questions
when this gate is declared.

The retained Lobu 25 diagnostic runs did **not** certify all embeddings and
therefore do not establish warmed semantic retrieval performance. The local
backfill was active with a queue; no private database access, internal worker
endpoint or caller-supplied vectors were used to accelerate it. A fresh pending
receipt was rejected in the live gate check. No warmed semantic comparison is
claimed.
