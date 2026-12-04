# Benchmark verification — 2026-12-03

> **Interpretation update:** These Lobu event/hybrid runs used bounded payloads from query reads, rather than explicit full-payload ID expansion. `read_knowledge(query=...)` does support ranked search, as confirmed on Lobu 25; an intermediate diagnosis claiming it ignored queries was incorrect. These receipts remain historical bounded-read results, and cannot establish whether Lobu retrieval is generally useful. See [the Lobu 25 report](lobu-25.0.0-benchmark-verification-2026-12-03.md) for separate complete-state and declared-prefix comparisons. Earlier V1 results likewise need their payload and context-budget policy audited before broader claims.

Added integrations in the public [agent-memory-benchmark repository](https://github.com/lobu-ai/agent-memory-benchmark), retaining LongMemEval V1. **No accuracy advantage demonstrated.** These are bounded integration results, not full benchmark submissions or published leaderboard results.

## Completed V2 comparison

Used OpenCode 2.0.32, `opencode-go/deepseek-v4.1-flash`, and disposable `@lobu/cli@24.4.0` at localhost:8917. Five questions out of the pinned release's 451: `00aa905a`, `05cce9b3`, `06a5a25f`, `06e965cf`, `0738c1ac`. Selection was lexicographic web/text questions with deterministic graders, without inspecting answers. **All 100 published histories / 1,737 states in their shared small haystack were retained.**

| Arm | Correct | Reader nominal USD | Mean retrieval seconds |
| --- | --- | --- | --- |
| No memory | 0/5 | 0.008597 | 0.000 |
| SQLite FTS5 | 2/5 | 0.013754 | 0.013 |
| Lobu events | 1/5 | 0.010487 | 0.436 |
| Typed trajectory/state entities | 1/5 | 0.013163 | 23.351 |
| Entities + events (RRF) | 2/5 | 0.009154 | 31.082 |

Same inputs, top-k 8, temperature 0, 8,000 output tokens per response and native 16,000 memory-context token budget. OpenCode's fixed continuation after an output-limit response is captured and counted; this custom text-only reader differs from the canonical reader. One trial, three static and two dynamic questions; no procedure, gotchas, abstention, enterprise or vision coverage.

The verifier recomputed all 25 native deterministic grades, checked the exact graded responses against HTTP captures, reconciled token usage with session exports and aggregates, and checked dataset/artifact hashes. It found 25 reader sessions / 26 model requests. The nominal reader total is **$0.055155642**, limited to this completed comparison. It excludes infrastructure, embedding processing, fixed judges and earlier development attempts; it is not an invoice or total study cost. Embedding-index completion was not independently certified through the public API.

Hybrid matched FTS on these five questions with bounded query-read payloads. This sample cannot establish general performance or latency differences. Ontology here is deterministic workflow structure: typed trajectory/state fragments and native source edges, with SQL lexical ranking. The retrieval does not traverse those edges, extract domain facts with an LLM, or measure knowledge-graph reasoning.

Full machine-readable predictions, grades, costs, input hashes and final source hashes: [V2 verification](benchmark-verification-2026-12-03.json). Native local receipts: `results/custom-opencode-v2-matched-final/`.

## Completed DolphinBench smoke

Native ingestion → frozen SQLite memory → fresh test session → supplied mock app action → checkpoint verification all ran. Raw memory preserves the complete ingestion transcript, including observations/actions, and excludes previously retrieved system context. The first chronological Morgan interaction and first published test were used; this is **one source and one test**, against a full release of 13,539 sources / 600 tests.

The native deterministic action assertion passed **1/1**. The required Azure `gpt-5.6-sol` medium judge criterion was **not graded**; overall `score` is **null**. Azure endpoint/key were not configured. This smoke uses the SQLite memory control and is **not a Lobu-memory DolphinBench result**.

Nominal ingestion cost: $0.001857900; test cost: $0.001960326. Current adapter identity, frozen memory, two complete captures and both phase ledgers were subsequently reverified without additional inference. [Dolphin evidence](dolphin-smoke-verification-2026-12-03.json). Native local receipts: `results/custom-opencode-dolphin-native-final/`.

## Checks, failures and recovery

- Passed: TypeScript typecheck, 11 Bun tests, 13 Python integration/upstream contract tests, four ontology helper tests, fixture typecheck and `lobu validate`. CI now checks both pinned native upstream contracts without model calls.
- Live Lobu ontology conformance: **19/20**. `automation-event-schema` failed because the declared event metadata decision enum was absent from the extraction contract in `@lobu/cli@24.4.0`. This product behavior remains a reported failure.
- Full-haystack entity SQL initially exceeded the public five-second statement timeout. The final implementation covers every source in bounded batches, merges absolute `ts_rank_cd` scores, fetches complete fragments through the public API, and verifies source SHA-256. Tests protect coverage and global ranking. No history was removed to avoid the timeout.
- Completed calls affected by output-limit continuations and nullable streaming tool fields were recovered from durable HTTP/session captures, reconciled, and reused. Unknown old development attempts remain separate; their complete cost is not known. Logs/earlier results are retained locally and are excluded from this comparison, not presented as successful runs.
- The disposable runtime was stopped after verification. The shared local context was not selected or changed by the benchmark launcher. Public data, receipts and downloaded sources remain available locally for review.

## Code evidence and reproduction

- [Pinned native entrypoints](../integrations/run_upstream.py#L7).
- [Native state/FTS and command backends](../integrations/longmemeval_v2.py#L19).
- [Public ontology writes, SQL ranking, source verification and RRF](../integrations/v2_lobu_ontology.py#L18).
- [Native Dolphin participant and frozen memory](../integrations/dolphinbench.py#L22).
- [Gold-label filtering at the subprocess boundary](../harness/src/adapters/command.ts#L197).
- [Real native lifecycle and tamper/ranking contract tests](../tests/test_upstream_contracts.py#L15).

Exact setup, download, run, recovery and verification commands are in [the run guide](upstream-benchmarks.md). Upstream pins: DolphinBench `81cb6f8405b40a9e76089cef650806a80af06ea2`; V2 `2cc8c540bdb87fe6761629b585e727e1c4704520`; dataset `f152293e235517d504809563c833d7190b8c713b`.

Remaining work: canonical V2 vision/enterprise/full-set and repeated trials, richer entity extraction/graph retrieval, and Lobu-backed Dolphin memory with verified remote freeze and full processing-cost accounting. Estimate another 1–2 engineering days for the broader V2 setup/validation and 1–3 for Lobu-backed Dolphin, plus execution time and configured reader/judge access. Full Dolphin execution is many hours at this interaction count. No full-run or production-performance claim is made.
