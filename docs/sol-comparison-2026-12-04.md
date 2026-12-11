# DeepSeek answers graded by ChatGPT Sol

DeepSeek V4.1 Flash answered through OpenCode Go. ChatGPT GPT-6.2 Sol graded the recorded answers through Codex with medium reasoning. The verdict exports contain matched case IDs, pass or fail values, and input checksums.

## DolphinBench

The pilot covers 40 of 600 tests, all from the Morgan persona. Each arm has the same 3,400 raw history events and the same tests. The evaluation combines upstream mechanical checks with the upstream LLM rubrics routed to ChatGPT Sol. This comparison uses raw-history ingestion and a substitute for the upstream Azure GPT-5.6 Sol judge. It falls outside the official submission protocol.

| System | Retrieval | Passed |
| --- | --- | ---: |
| SQLite FTS5 | One-shot top eight | 25 / 40 |
| Lobu | One-shot top eight | 21 / 40 |
| SQLite FTS5 | Local search tools | 33 / 40 |
| Lobu | Memory tools | 33 / 40 |

See the [per-test verdicts](dolphinbench-sol-pilot-2026-12-04.json) and [original pilot methods](pilot-2026-12-03.md).

### Full test set (600)

The full raw-history comparison uses all 13,539 history events across Morgan, Alex, and Riley and all 600 tests per arm. DeepSeek answers from the top eight results of one search; Sol grades with the upstream rubrics. No agent acts in the mock apps here, and Lobu's row predates its rarity-weighted keyword rank, which the [DolphinBench agent runs](dolphinbench-agent-runs.md) include.

| System | Retrieval | Passed | Alex | Morgan | Riley |
| --- | --- | ---: | ---: | ---: | ---: |
| SQLite FTS5 | One-shot top eight | 380 / 600 | 115 | 140 | 125 |
| Lobu 26 | One-shot top eight | 346 / 600 | 112 | 121 | 113 |

SQLite alone passed 95 tests and Lobu alone passed 61 (exact McNemar p = 0.008). Each arm answered 599 tests. In the remaining test the agent timed out on all three attempts (SQLite alex/035, Lobu alex/093); it counts as failed. See the [per-test verdicts](dolphinbench-sol-full.json).

See the [product and retrieval follow-up](dolphinbench-retrieval-followup.md) for the matched Letta, Supermemory, and Hindsight runs and the Postgres BM25 replay.

## LongMemEval

| System | Correct | Source recall |
| --- | ---: | ---: |
| Lobu | 15 / 15 | 100.0% |
| Supermemory | 15 / 15 | 100.0% |
| Letta | 14 / 15 | 100.0% |
| Hindsight | 12 / 15 | 98.7% |

This is a replay of 15 temporal questions using saved top-eight retrievals. Sol saw the public questions, gold answers, and model answers. Batches interleaved products and omitted product names. A fresh benchmark run would also rebuild the stores and measure ingestion and retrieval.

See the [per-question verdicts](longmemeval-sol-replay-2026-12-04.json) and [DeepSeek replay and exact-match scores](product-comparison-2026-12-04.md).

### LongMemEval oracle (50)

The live protocol rebuilds a scoped store per question in Lobu, Hindsight, Letta, and Supermemory. Each product ingests the source sessions selected by the oracle dataset and retrieves up to eight results. DeepSeek answers from the retrieved context. Sol grades the same 50 questions for all four products in batches that omit product names. This temporal subset measures retrieval and answering when the input includes the relevant history. It covers 50 of LongMemEval's original 500 questions.

## Reproduce

Use a Codex CLI that can run `gpt-6.2-sol` from an authenticated ChatGPT session. Set `BENCH_CODEX_BIN` if that CLI is outside your path.

For DolphinBench, use the pinned upstream checkout and the config of the captured answer run. Reuse the same sample flags if grading the 40-case pilot. Omit the sample flags to grade a run of all 600 cases. The grader writes a separate directory and can resume from saved verdicts.

```sh
python3 scripts/run-dolphin-full.py evaluate \
  --upstream /path/to/dolphinbench --config /path/to/capture-config.json \
  --pilot-personas morgan --pilot-tests 40 --raw-history \
  --confirm-paid-calls --judge-model codex/gpt-6.2-sol \
  --grade-existing /path/to/sol-grades

python3 scripts/summarize-dolphin-sol.py --case-count 40 \
  --arm fts /path/to/fts-capture /path/to/fts-sol-grades \
  --arm lobu /path/to/lobu-capture /path/to/lobu-sol-grades \
  --output /path/to/verdicts.json
```

For the full comparison, export with `--case-count 600` and the full arm paths. The site builder loads `docs/dolphinbench-sol-full.json` only when the artifact contains 600 matched grades per arm and all three history checkpoints.

For LongMemEval, first [reproduce the replay](product-comparison-2026-12-04.md#replay). The grading script binds verdicts to the exact archived DeepSeek report. A new independent replay requires a manifest generated from that replay.

```sh
python3 scripts/regrade-longmemeval-sol.py /path/to/archived-replay-report.json \
  --work-dir /path/to/sol-cache --output /path/to/verdicts.json
```

For the live protocol, run each self-hosted adapter from the same clean harness revision on `suites/longmemeval-oracle.50.json` with `configs/answerers/deepseek-v4.1-flash.json` as the shared answerer configuration, one trial, and top eight retrieval. Save the four complete reports and grade them together.

The DeepSeek config requests an answer even when retrieval is empty. For an earlier report that recorded `unknown` without a model call on those cases, run `bun scripts/complete-longmemeval-empty-answers.ts report.json report.empty-answers` before grading. The grader includes the sidecar checksum and checks that each extra answer belongs to an empty retrieval in the exact source report.

```sh
python3 scripts/regrade-longmemeval-sol.py /path/to/{lobu,hindsight,letta,supermemory}.json \
  --live-suite suites/longmemeval-oracle.50.json \
  --work-dir /path/to/sol-cache --output /path/to/longmemeval-sol-live-50.json
```
