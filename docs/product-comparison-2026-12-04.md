# LongMemEval product comparison with DeepSeek

On December 4, 2026, DeepSeek V4.1 Flash answered the same 15 LongMemEval oracle questions using saved retrievals from Lobu, Hindsight, Letta, and Supermemory. The reader ran through OpenCode Go at temperature 0 with a limit of 8,000 completion tokens. The harness graded each answer against the public benchmark gold with normalized exact match.

| System | Correct answers | Source recall |
| --- | ---: | ---: |
| Lobu | 11 / 15 (73.3%) | 100.0% |
| Letta | 11 / 15 (73.3%) | 100.0% |
| Supermemory | 11 / 15 (73.3%) | 100.0% |
| Hindsight | 9 / 15 (60.0%) | 98.7% |

All four systems produced 15 scored model responses. The responses used 351,294 prompt tokens and 28,770 completion tokens.

## Scope

- The saved captures include 50 questions each for Lobu, Letta, and Supermemory and 15 for Hindsight. The intersection contains 15 temporal-reasoning questions. Each product contributes its saved results from the top-eight retrieval setting.
- The replay retains item IDs, text, order, scores, and session dates. The reader receives IDs, text, and dates. It has no tools or other history, and the scorer keeps the gold answers and evidence labels separate.
- Source recall is the mean fraction of gold source IDs present in the supplied retrievals. The oracle histories and small slice limit what the scores say about a full workload. Exact-match grading can miss equally valid phrasings.
- The replay reruns the reader and grader. It uses archived product retrievals and does not measure current ingestion, retrieval latency, or product versions. [DolphinBench results](pilot-2026-12-03.md) use a separate dataset and set of systems.

The [evidence summary](product-comparison-2026-12-04.json) records matched-question verdicts, token usage for the scored responses, and input checksums. The published artifact omits retrieved passages, raw API responses, and credentials.

## Replay

With the four original `longmemeval-oracle-50__*__t0__k8.json` captures and `OPENCODE_GO_API_KEY` in your environment, generate the comparison config and run it from the repository root.

```sh
python3 scripts/prepare-longmemeval-replay.py /path/to/retrieval-cache /tmp/longmemeval-replay
ANSWERER_MAX_CONCURRENCY=3 bun run scripts/run.ts --config /tmp/longmemeval-replay/replay-config.json
```

Compare the preparation script's checksums with the evidence summary to identify the exact inputs. The archived captures are required to reproduce the original reader inputs and are not bundled with this report. A fresh end-to-end run would regenerate retrievals through each product's adapter with the same source, question set, and retrieval limit.
