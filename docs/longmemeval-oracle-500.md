# LongMemEval oracle 500: six self-hosted memories

[LongMemEval](https://github.com/xiaowu0162/LongMemEval) asks a chat assistant about things a user told it in earlier sessions. Its oracle variant gives each question only the sessions that hold the evidence, between 1 and 6 of them. This report runs all 500 oracle questions, every question type, on six memories that run on your own machine: Lobu 28.0.0, Mem0 OSS 2.2.1, Hindsight 1.3.1, Letta 0.16.8, Supermemory Local 0.0.9, and a SQLite FTS5 control. The setup is the one in the [LoCoMo 1,540 report](locomo-1540.md): same reader, same judge, top 8 items.

Self-run, not an official LongMemEval or vendor result. Each row is a single run.

## Setup

- Dataset: `longmemeval_oracle.json` from [xiaowu0162/longmemeval-cleaned](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) at revision `98d7416`, converted to [suites/longmemeval-oracle.500.json](../suites/longmemeval-oracle.500.json) (SHA-256 `ed7742fe…`). The 50-question suite used earlier, `longmemeval-oracle.50.json`, predates a loader fix and still marks the answer turns with `[evidence]`, so this run uses a fresh conversion of all 500.
- Memory: each session is one item: its date, then every turn with its role. The 500 questions hold 948 sessions, a median of 2 per question. Every question gets a store of its own with only its sessions.
- Recall, reader, judge and harness: as in the [LoCoMo report](locomo-1540.md#setup). The judge's rubric adds LongMemEval's own rules: a count of days, weeks or months may be off by one, an answer that mentions an older value but gives the updated one is right, a preference question is right when the answer meets the described preference, and an abstention question is right only when the answer says the information is missing.
- Systems: the same versions, models and settings as in the [LoCoMo table](locomo-1540.md#setup).

With a median of 2 sessions per question, a top-8 search returns every session for most questions in systems that store whole sessions. The oracle variant therefore measures how well each memory keeps and presents what it was told more than how well it finds it. Full LongMemEval-S hides the same evidence among about 115,000 tokens of unrelated sessions and is not covered here.

Hindsight took about 2.5 minutes a question in one process, most of it waiting on DeepSeek V4.1 Flash to extract and consolidate facts. After 182 questions we stopped that run and ran the suite as six shards, each holding every sixth question, as six processes against the same Hindsight server. Every question still gets a bank of its own, so the shards share the server but no memories. [scripts/suite_shards.py](../scripts/suite_shards.py) writes the shard suites, and the grader rebuilds them from the pinned suite, checks each shard report against its shard, and merges the six. Hindsight's searches ran beside five other shards' loads, so its latency is not a single-process figure: the median search took 3,063 ms across the shards, against 3,519 ms over the first 182 questions of the stopped run.

## Results

| System | Correct | Score | Source recall | Context tokens | Search p50 / p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| SQLite FTS5 control | 437 / 500 | 87.4% | 100.0% | 6,750 | 0 / 0 ms |
| Lobu 28.0.0 | 436 / 500 | 87.2% | 100.0% | 6,750 | 246 / 375 ms |
| Letta 0.16.8 | 405 / 500 | 81.0% | 99.2% | 5,719 | 246 / 650 ms |
| Supermemory Local 0.0.9 | 404 / 500 | 80.8% | 92.9% | 6,072 | 67 / 147 ms |
| Hindsight 1.3.1 | 352 / 500 | 70.4% | 96.2% | 1,865 | 3,063 / 7,490 ms |
| Mem0 OSS 2.2.1 | 227 / 500 | 45.4% | 80.5% | 120 | 27 / 664 ms |

The score is the share of the 500 answers the judge marked correct. Source recall is the mean share of a question's evidence sessions that appear among its returned items. Context tokens is the mean size of the returned items the reader saw.

Paired against Lobu question by question (exact McNemar test):

| System | Only Lobu right | Only the other right | p |
| --- | ---: | ---: | ---: |
| SQLite FTS5 control | 7 | 8 | 1 |
| Letta | 38 | 7 | 3e-06 |
| Supermemory | 40 | 8 | 3e-06 |
| Hindsight | 96 | 12 | 2e-17 |
| Mem0 | 217 | 8 | 6e-54 |

Lobu and the control returned the same sessions for all 500 questions: every evidence session, because a question has a median of 2 and top 8 covers them. The 15 questions on which they differ had identical retrieval, so that gap comes from the reader and the judge, not from memory. On this variant Lobu and plain keyword search are tied. Lobu is 6.2 to 41.8 points above the other four products.

| System | Abstention (30) | Knowledge update (72) | Multi-session (121) | Single-session assistant (56) | Single-session preference (30) | Single-session user (64) | Temporal (127) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite FTS5 control | 83.3% | 97.2% | 91.7% | 96.4% | 56.7% | 93.8% | 78.7% |
| Lobu | 80.0% | 95.8% | 90.9% | 100.0% | 56.7% | 96.9% | 77.2% |
| Letta | 76.7% | 95.8% | 74.4% | 98.2% | 43.3% | 95.3% | 74.0% |
| Supermemory | 66.7% | 86.1% | 83.5% | 96.4% | 53.3% | 92.2% | 72.4% |
| Hindsight | 70.0% | 79.2% | 77.7% | 62.5% | 43.3% | 92.2% | 57.5% |
| Mem0 | 86.7% | 62.5% | 31.4% | 39.3% | 26.7% | 71.9% | 33.1% |

## What the numbers measure

- Systems that store whole sessions hand the reader nearly the whole oracle history, so their scores mostly measure the reader. The extracting systems return much less: Hindsight 1,865 tokens and Mem0 120 tokens per question on average. Both score lowest on questions about what the assistant said, 62.5% and 39.3%.
- Supermemory Local 0.0.9 returned nothing for 35 questions, all with a time expression such as "last month" or "most recently", the same behaviour as in the [LoCoMo report](locomo-1540.md#what-the-numbers-measure). Without those 35 it scores 86.5%, and Lobu and the control 87.1%.
- Mem0 returned nothing for 39 questions across every type, with no error in its log. The 4 of them it got right are abstention questions, where saying the information is missing is the right answer.
- Answers that came back empty or malformed three times count as wrong: 4 for Hindsight and 1 for Supermemory.
- Search latency is measured by each adapter on its own hardware. The control ran on a laptop and the products in the pod. Hindsight's figure comes from the six shards, as described above.

## Reproduce

Run each `configs/longmemeval-oracle-500.<system>.json` as the [LoCoMo report](locomo-1540.md#reproduce) describes, then grade the six reports together.

```sh
python3 scripts/regrade-sol.py \
  /path/to/reports/{fts,hindsight,letta,lobu,mem0,supermemory}.json \
  --live-suite suites/longmemeval-oracle.500.json \
  --work-dir /path/to/sol-cache --output docs/longmemeval-sol-500.json --workers 6
```

To spread one system over several processes, split the suite with `python3 scripts/suite_shards.py suites/longmemeval-oracle.500.json 6 <dir>`, run one config per shard file, and pass all the shard reports to the grader in place of that system's report. The grader rebuilds the shards from the pinned suite, accepts only a complete set, and merges it.

[longmemeval-sol-500.json](longmemeval-sol-500.json) holds every verdict, the per-type totals, token counts, retrieval latency and the checksum of each source report.
