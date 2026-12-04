# Lobu 25 benchmark verification — 2026-12-03

Lobu provides ranked semantic/text retrieval. A live disposable-install check
verified query-dependent top results, scope isolation, and full-payload reads.
Both `read_knowledge(query=...)` and `search_memory` rank matches. The earlier
intermediate diagnosis that query reads ignored the query was **incorrect**.
The actual distinction is payload fidelity: a query read returned a flagged
4,013-character head of a 58,051-character event; exact-ID expansion returned
all 58,051 characters unchanged. [Live contract evidence](lobu-25.0.0-search-contract.json).

The fixture is pinned to `@lobu/cli@25.0.0`, verified against the live npm
registry's latest release, with matching server/Postgres/embedding packages.
[Version, integrity and conformance evidence](lobu-25.0.0-upgrade-verification.json).
A separate synthetic semantic probe ranked “The physician treated patients at
the hospital clinic” first for “doctor medicine”, with **zero shared query words**
and reported similarity **0.6241**. Immediately after save it had returned no
hits; the match appeared after normal backfill. This proves a nonlexical recall
path in this runtime, not readiness or quality for the whole benchmark corpus.
[Semantic probe evidence](lobu-25.0.0-semantic-probe.json).

Native platform conformance passed **20/20** after removing the retired
`execution_config.executor` field from the test's Automation creation request.
The original rejected request and prior 24.4.0 receipts remain retained. These
are platform checks, separate from retrieval or agent QA accuracy.

## Controlled V2 runs

Published upstream: [LongMemEval V2](https://github.com/xiaowu0162/LongMemEval-V2),
commit `2cc8c540bdb87fe6761629b585e727e1c4704520`; [dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-v2),
revision `f152293e235517d504809563c833d7190b8c713b`.
Five lexicographically selected web/text questions with deterministic native
graders: `00aa905a`, `05cce9b3`, `06a5a25f`, `06e965cf`, `0738c1ac`.
All **100 histories / 1,737 states** in their shared small haystack remain
indexed. No answers or relevance labels enter retrieval.

Reader: OpenCode 2.0.32, `opencode-go/deepseek-v4.1-flash`, temperature 0,
8,000 output tokens per response, 16,000 native memory-context tokens, top-k 8.
Actual HTTP requests/responses, fixed output-limit continuations, exported
usage, paid-call ledgers and deterministic grades are retained and reconciled.
This custom text-only reader is not the canonical reader.

Two reader representations are kept separate:

- **Complete states:** public search → exact-ID expansion for raw Lobu events;
  complete source reconstruction for ontology. The native budget retains a
  prefix of whole items. In the raw arm every first item exceeded the budget,
  so all five questions reached the reader with **zero memory items**. Its
  answer score cannot measure usefulness of the retrieved text.
- **Uniform source heads:** a separate declared diagnostic presents at most the
  first **8,000 characters per ranked state in every retrieval arm**, followed
  by the same native 16,000-token budget. Indexing and ranking remain unchanged.
  This can omit relevant material deeper in a page. It is not query-aware
  passage extraction or a canonical benchmark submission.

| Arm | Complete states | Uniform 8,000-character heads |
| --- | --- | --- |
| No memory | 1/5 | 0/5 |
| SQLite FTS5 | 2/5 | 2/5 |
| Raw Lobu events | 2/5 | 2/5 |
| Typed trajectory/state entities | 1/5 | 1/5 |
| Entities + events (RRF) | 2/5 | 1/5 |

No accuracy advantage is established by these diagnostics. Complete-state raw
Lobu had zero reader memory on 5/5 questions; complete-state hybrid on 2/5.
Every retrieval arm in the prefix run delivered nonempty memory on all five
questions. These answer scores are separate from retrieval correctness.

The actual initial HTTP message arrays were identical for all five questions
across complete-state no-memory, complete-state raw Lobu after budget rejection,
and prefix-run no-memory. Those empty-memory runs scored **1/5, 2/5 and 0/5**.
This observed variability prevents treating a one-question difference as
evidence of a retrieval gain.

Complete states: **$0.038362350** nominal reader cost, 25 reader sessions / 25 model requests. [Verified grades, captures, usage and source hashes](lobu-25.0.0-complete-states-verification-2026-12-03.json).
Uniform heads: **$0.071041314** nominal reader cost, 25 reader sessions / 26 model requests. [Verified grades, captures, usage and source hashes](lobu-25.0.0-source-heads-verification-2026-12-03.json).

All **320 returned-source representations** across the two diagnostics were
hashed against the published trajectories before native context budgeting.
This checks fidelity, not source relevance. [Compact rollup](lobu-25.0.0-benchmark-verification-2026-12-03.json).

Passed: **16 Python integration/contract tests, four ontology helper tests,
11 Bun tests, TypeScript typecheck**, fixture validation and the separate
**20/20 live platform conformance checks**. The disposable runtime was stopped;
its gateway/proxy ports were confirmed closed and generated cache moved
outside the checkout. Local data and receipts are retained.

These historical diagnostics have final working-tree source hashes but lack
per-arm code snapshots from before execution. Future launcher runs now retain
those snapshots; these receipts are not official submissions.

The ontology arm models typed trajectory/state fragments and source edges,
then ranks lexical SQL matches. It performs no LLM domain-fact extraction,
edge traversal during retrieval, or knowledge-graph inference. Hybrid uses
RRF (constant 60) over this ranking and public event search, with the same
final top-k. These labels describe the implemented ablations, not every Lobu
memory feature.

One five-question trial per representation cannot establish general superiority,
a version-caused improvement, or statistical significance. Temperature 0 did
not make repeated no-memory runs identical. Source relevance labels are not
available/used here, so source inventories are **not retrieval recall**.
**These runs did not certify embedding completion for every event and are not
warmed semantic retrieval benchmarks.** The local async backfill had a queue.
A new `--require-indexed` gate polls public idempotent save receipts for every
raw/hybrid event and refuses reader calls while any status remains pending or
unknown. Its pending-state rejection was tested live. A warmed comparison with
that gate has not been completed. Reader costs exclude infrastructure, embedding work and earlier
development attempts; they are nominal provider accounting, not invoices or a
total study cost.

## DolphinBench and remaining coverage

[DolphinBench](https://github.com/mem0ai/dolphinbench), commit
`81cb6f8405b40a9e76089cef650806a80af06ea2`, is integrated through its native
participant lifecycle. The retained one-source/one-test **SQLite-control** smoke
passed its deterministic app-action assertion. Its required Azure judge was
not configured; overall score remains **null**. It is not a Lobu-memory result.
[Smoke evidence](dolphin-smoke-verification-2026-12-03.json).

LongMemEval V1 remains supported. Existing bounded query-read V1/V2 receipts
are distinct from complete-source and explicit-prefix runs; they do not prove
Lobu retrieval provides no benefit. Full V2 vision/enterprise coverage,
repeated trials, richer extraction/graph retrieval, and Lobu-backed Dolphin
with a verified remote freeze remain unrun. Estimate 1–2 engineering days for
broader V2 validation and 1–3 for the Lobu-backed Dolphin lifecycle, plus paid
execution and configured canonical reader/judge access.

## Reproduction

Start the disposable fixture following [the exact setup guide](upstream-benchmarks.md).
The checked-in lock pins the runtime; no production workspace is selected.

```sh
.venv/bin/python scripts/check-lobu-search.py \
  --base-url http://localhost:8918 --runtime-ref @lobu/cli@25.0.0 \
  --output /tmp/lobu-search-contract.json

HF_HOME=/private/tmp/lobu-benchmark-hf-cache .venv/bin/python scripts/run-v2-local.py \
  --base-url http://localhost:8918 --runtime-ref @lobu/cli@25.0.0 \
  --upstream /private/tmp/lobu-longmemeval-v2-upstream \
  --inputs /private/tmp/lobu-v2-matched-inputs \
  --output results/custom-opencode-v25-reproduction \
  --model opencode-go/deepseek-v4.1-flash --context-tokens 16000
```

For the separate prefix diagnostic add `--source-head-chars 8000` and use a new
output directory. To reuse a fully reconciled interrupted run, use `--resume`;
unknown/inflight paid calls fail closed. `--arms` explicitly selects a subset
without claiming omitted arms completed. After execution, verify without
model or service calls:

```sh
.venv/bin/python scripts/verify-v2-run.py \
  --run results/custom-opencode-v25-reproduction \
  --inputs /private/tmp/lobu-v2-matched-inputs \
  --upstream /private/tmp/lobu-longmemeval-v2-upstream \
  --output /tmp/lobu-v25-verified.json
```

The verifier checks exact source representations against the published
trajectories, graded output against actual model captures, all five question
IDs, native grades and usage aggregates. It cannot turn this sample into a
full benchmark result. Changes and results are local, unpublished.
