# LoCoMo 1,540: six self-hosted memories

[LoCoMo](https://github.com/snap-research/locomo) is ten long conversations between two people, each held over 19 to 32 sessions, with questions about what was said. This report runs all 1,540 questions in its four answerable categories on six memories that run on your own machine: Lobu 28.0.0, Mem0 OSS 2.2.1, Hindsight 1.3.1, Letta 0.16.8, Supermemory Local 0.0.9, and a SQLite FTS5 control. Every system gets the same sessions, the same question, the same reader and the same judge. Only the memory changes.

Self-run, not an official LoCoMo or vendor result. Each row is a single run.

## Setup

- Dataset: `data/locomo10.json` from [snap-research/locomo](https://github.com/snap-research/locomo) at commit `cbfbc1d`, converted to [suites/locomo.1540.json](../suites/locomo.1540.json) (SHA-256 `829ee60f…`). Category 5 (adversarial, 446 questions) is left out because it has no gold answer.
- Memory: each session is one item, written in order: its date, then every turn with its speaker and dialogue id. The 10 conversations hold 272 sessions. A system ingests one conversation into a store of its own, then answers that conversation's questions.
- Recall: the question is the query, and the system returns its top 8 items. Each system decides what an item is. Lobu and the control return whole sessions, Letta passages of up to 5,500 characters, Supermemory chunks, and Mem0 and Hindsight facts they extracted.
- Reader: DeepSeek V4.1 Flash through OpenCode Go, temperature 0, at most 8,000 completion tokens. It sees each item's id, text and date, and answers even when nothing was retrieved. A reply that is empty or not valid JSON is retried twice, then recorded as `unknown`.
- Judge: ChatGPT GPT-6.2 Sol through Codex with medium reasoning, given the question, the gold answers and the model answer. An unknown answer or a refusal is wrong. Batches of 15 answers mix all six systems and omit their names.
- Harness: every report comes from commit `d40c4cb` with no local changes. [scripts/regrade-sol.py](../scripts/regrade-sol.py) refuses reports whose run-time harness code differs.

| System | Version | How it ran | LLM calls in the memory | Embeddings |
| --- | --- | --- | --- | --- |
| Lobu | 28.0.0 | `lobu run`, embedded Postgres; questions wait until every write is indexed | none | `Xenova/bge-base-en-v1.5` (local default) |
| Mem0 OSS | 2.2.1 | in-process library, Chroma store | fact extraction, DeepSeek V4.1 Flash | `BAAI/bge-small-en-v1.5` |
| Hindsight | 1.3.1 | `ghcr.io/vectorize-io/hindsight:1.3.1`; questions wait until consolidation finishes | extraction and consolidation, DeepSeek V4.1 Flash | `BAAI/bge-small-en-v1.5`, reranker `hindsight-ai/hs-rerank-1` |
| Letta | 0.16.8 | `letta/letta:0.16.8`, archival memory | none | `nomic-embed-text` (Ollama) |
| Supermemory Local | 0.0.9 | release binary, `/v4/memories` chunks, rerank off | none | `Xenova/bge-base-en-v1.5` |
| SQLite FTS5 | control | one FTS5 table per conversation, BM25 over the question's words | none | none |

The competitors ran in one Kubernetes pod with the stack in [deploy/locomo-pod](../deploy/locomo-pod/README.md). The control ran on a laptop. Retrieval latency therefore compares each system on its own hardware, not on equal hardware.

## Results

| System | Correct | Score | Source recall | Context tokens | Search p50 / p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Lobu 28.0.0 | 1,186 / 1,540 | 77.0% | 90.2% | 7,348 | 281 / 354 ms |
| SQLite FTS5 control | 1,158 / 1,540 | 75.2% | 88.0% | 7,404 | 1 / 1 ms |
| Hindsight 1.3.1 | 987 / 1,540 | 64.1% | 78.4% | 860 | 11,213 / 15,633 ms |
| Letta 0.16.8 | 938 / 1,540 | 60.9% | 71.8% | 5,801 | 175 / 790 ms |
| Mem0 OSS 2.2.1 | 818 / 1,540 | 53.1% | 76.9% | 614 | 31 / 478 ms |
| Supermemory Local 0.0.9 | 503 / 1,540 | 32.7% | 35.4% | 7,060 | 76 / 107 ms |

The score is the share of the 1,540 answers the judge marked correct. Source recall is the mean share of a question's evidence sessions that appear among its returned items, over the 1,531 questions whose evidence names a session. Context tokens is the mean size of the returned items the reader saw.

Paired against Lobu question by question (exact McNemar test):

| System | Only Lobu right | Only the other right | p |
| --- | ---: | ---: | ---: |
| SQLite FTS5 control | 99 | 71 | 0.038 |
| Hindsight | 282 | 83 | 2e-26 |
| Letta | 312 | 64 | 3e-40 |
| Mem0 | 442 | 74 | 8e-65 |
| Supermemory | 719 | 36 | 5e-166 |

Lobu is 1.8 points above the keyword control. The difference is significant in this run, but it is small, and one run per system cannot show how far it moves between runs. Lobu is 12.9 to 44.3 points above the other four products.

| System | Single-hop (841) | Temporal (321) | Multi-hop (282) | Open-domain (96) |
| --- | ---: | ---: | ---: | ---: |
| Lobu | 88.1% | 80.4% | 44.7% | 63.5% |
| SQLite FTS5 control | 88.3% | 76.6% | 38.7% | 62.5% |
| Hindsight | 71.5% | 69.8% | 39.7% | 52.1% |
| Letta | 69.8% | 61.1% | 37.6% | 51.0% |
| Mem0 | 58.3% | 61.7% | 33.0% | 38.5% |
| Supermemory | 33.8% | 35.2% | 22.7% | 43.8% |

Lobu's lead over the control comes from temporal (3.8 points) and multi-hop (6.0 points) questions. On single-hop questions the two are even.

## What the numbers measure

- Top 8 is not the same amount of text for every system. Lobu, the control, Letta and Supermemory return stored conversation text, 5,800 to 7,400 tokens per question. Mem0 and Hindsight return facts they extracted, 600 to 900 tokens. A conversation has 19 to 32 sessions, so 8 whole sessions are a large part of it. The extracting systems give the reader far less to work with, which is their design, and this setup does not separate that choice from their retrieval quality.
- Hindsight's source recall is understated. Its consolidated observations carry no session id, so only the items that map back to a session count. Of its 12,320 returned items, 7,613 were such observations.
- Supermemory Local 0.0.9 returns no results when the query contains a time expression such as a date, a month or "recently", even one that matches when the memory was stored ("this week" for a memory written seconds before). It returned nothing for 208 questions, all of which contain such an expression. Without those 208, it scores 37.8%, Lobu 76.4% and the control 74.1%. The adapter uses the documented `/v4/memories` and `/v4/search` calls with threshold 0. Rerank stays off because the local binary cannot run it ([METHODOLOGY.md](../METHODOLOGY.md)).
- Three answers, one each for Hindsight, Letta and Mem0, came back empty or malformed three times and count as wrong.
- Search latency is measured by each adapter on its own hardware. The control ran on a laptop and the products in the pod, and Hindsight reranks every candidate on CPU. Ingest time and the cost of extraction calls are not compared here.

## Reproduce

Start the stack and run each config as [deploy/locomo-pod/README.md](../deploy/locomo-pod/README.md) describes: `configs/locomo-1540.<system>.json` for `fts`, `lobu`, `mem0`, `hindsight`, `letta` and `supermemory`, from the same clean commit. The harness names each report by its start time. Grade the six reports together with a Codex CLI that can run `gpt-6.2-sol` from an authenticated ChatGPT session. `BENCH_CODEX_SLOTS` sets how many judge calls run at once (default 3), and the work directory caches every verdict, so an interrupted run resumes.

```sh
python3 scripts/regrade-sol.py \
  /path/to/reports/{fts,hindsight,letta,lobu,mem0,supermemory}.json \
  --live-suite suites/locomo.1540.json \
  --work-dir /path/to/sol-cache --output docs/locomo-sol-1540.json --workers 6
```

[locomo-sol-1540.json](locomo-sol-1540.json) holds every verdict, the per-category totals, token counts, retrieval latency and the checksum of each source report.
