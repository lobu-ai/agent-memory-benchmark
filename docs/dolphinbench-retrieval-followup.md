# DolphinBench product and retrieval follow-up

This report includes independent experiments on DolphinBench’s public synthetic histories. The one-search answer runs use OpenCode Go with DeepSeek V4.1 Flash and upstream action rubrics graded through Codex with ChatGPT GPT-6.2 Sol. The [upstream submission protocol](https://github.com/mem0ai/dolphinbench/blob/81cb6f8405b40a9e76089cef650806a80af06ea2/docs/DRIVER_CONTRACT.md#5-run-and-submit) specifies normal agent ingestion, isolated tool-loop evaluations, and Azure GPT-5.6 Sol grading.

## One-search answer accuracy

All arms received the same raw history within each run. The answerer got up to eight returned items from one search. Failed answer attempts count against the total. The full run includes 13,539 messages. The smaller run includes the first 600 messages per persona and 201 eligible tasks.

| System and retrieval | Full history | 600 messages per persona |
| --- | ---: | ---: |
| SQLite FTS5 | 380 / 600 | 131 / 201 |
| Lobu 26 | 346 / 600 | 131 / 201 |
| Letta 0.16.8 archive search | 322 / 600 | 132 / 201 |
| Supermemory Local 0.0.9 V4 | 209 / 600 | 75 / 201 |
| Hindsight 1.3.1 facts | — | 69 / 201 |

The [case-by-case answer verdicts](dolphinbench-product-verdicts.json) include run and release fingerprints. The full SQLite and Lobu verdicts match the previously [published results](dolphinbench-sol-full.json) case for case. Letta’s result covers the retired V1 server’s archive API. The recorded Supermemory launcher leaves the selection and ranking overrides unset, which gives the adapter its `memories` mode, threshold zero, and disabled profile and rerank. Hindsight’s adapter passed extracted facts without original chunks. The full run includes four answer failures for Supermemory and one each for SQLite, Lobu, and Letta.

## Evidence retrieval on the full history

Complete evidence at eight means every upstream source message for the task appears in the eight retrieved items. This test ran zero answer and grading model calls. The Lobu arms use the shipped event ranker. The RRF arm shares the hybrid arm’s eligible rows and native lexical signal. It fuses up to 200 results per signal with a reciprocal rank constant of 60. All arms use the same 600 cases. The frozen replay omits 34 unavailable document embeddings and keeps their source texts searchable.

| Retrieval | Complete evidence at 8 | Mean evidence recall at 8 |
| --- | ---: | ---: |
| Lobu native text-only | 135 / 600 | 25.2% |
| Honcho raw-message hybrid | 199 / 600 | 37.1% |
| Lobu hybrid with RRF | 266 / 600 | 48.7% |
| Lobu shipped hybrid | 276 / 600 | 50.3% |
| SQLite FTS5 | 305 / 600 | 56.6% |
| PostgreSQL BM25 with one index per persona | 322 / 600 | 59.1% |
| PostgreSQL BM25 with a shared index and persona filter | 326 / 600 | 59.7% |

Released pg_textsearch [v1.6.1](https://github.com/timescale/pg_textsearch/releases/tag/v1.6.1) was tested with an English BM25 index per persona in a disposable database. Compared with shipped Lobu hybrid, BM25 found complete evidence on 85 additional cases and missed 39 that hybrid covered (exact paired p = 0.000044). SQLite and Postgres BM25 were closer, with 51 Postgres-only and 34 SQLite-only cases (paired p = 0.082). The Postgres plan used the BM25 index. Its local SQL timing covers a standalone text query over a single persona table, while Lobu’s timing covers the event search entry point. A second run put all 13,539 documents in a single table and filtered by persona in SQL. The shared index found complete evidence in 326 cases, with 85 gains and 35 losses against shipped Lobu hybrid. The plan used the shared BM25 index and all returned rows satisfied their persona filter. With 20 copies of the full corpus added under unrelated background scopes, the same filter found complete evidence for the same 326 cases. Local SQL p95 rose from 1.24 ms at 13,539 documents to 7.14 ms at 284,319 documents. This is a synthetic selectivity test with repeated background content. Production indexing cost and end-to-end action accuracy still need measurement.

[Honcho raw-message search](https://github.com/plastic-labs/honcho/tree/5a6e523534e884b0b1535f423f06d91d31561750) ingested all 13,539 messages through its HTTP API. The replay supplied 13,505 frozen BGE document vectors and reused the same query vectors as Lobu. Zero-padding to Honcho’s database dimension preserved the cosine distances. Native workspace search returned eight messages per task using its full-text and vector fusion. This arm measures raw-message retrieval. Honcho’s derived conclusions and peer chat would need an end-to-end evaluation.

## Native recall on 201 matched cases

The native recall test reuses saved 600-message checkpoints for all three personas. Each arm packs whole retrieved blocks subject to a 2,048-token o200k_base budget. Source-ID coverage counts a source when a packed block maps to its ID. A fact attached to a source may omit information from that source. This evidence measure has no new answer grades.

| Native recall path | Complete source IDs | Nonempty responses | Responses containing raw source text |
| --- | ---: | ---: | ---: |
| SQLite FTS5 raw source messages | 135 / 201 | 201 | 201 |
| Lobu native text-only raw source messages | 71 / 201 | 201 | 201 |
| Lobu hybrid raw source messages | 146 / 201 | 201 | 201 |
| PostgreSQL shared-index BM25 raw source messages | 145 / 201 | 201 | 201 |
| Hindsight facts | 159 / 201 | 201 | 0 |
| Hindsight facts with chunks interleaved | 83 / 201 | 201 | 201 |
| Supermemory Local V4 memories | 77 / 201 | 129 | 0 |
| Supermemory Local V5 hybrid | 86 / 201 | 129 | 0 |
| Supermemory Local V5 chunks | 0 / 201 | 0 | 0 |

The four raw-message arms rebuilt indexes from the first 600 messages per persona. Each packed original source messages from up to 40 candidates. Lobu hybrid and shared-index BM25 had nearly identical complete evidence coverage here, despite BM25’s lead in the full-history top-eight run.

Hindsight returned actual chunks for the interleaved arm. They took budget away from facts that mentioned additional source IDs. Each Hindsight checkpoint had 600 documents and no pending operations. Each also reported two historical failed operations. The replay made no new writes to those banks.

Supermemory V5 hybrid used the documented 0.3 default threshold. The chunks-only diagnostic used threshold zero. Both V5 arms requested document references and up to 40 matches. The retained Local 0.0.9 checkpoints yielded facts only. This result is scoped to the existing local stores and their recorded ingestion path. A single freshly added synthetic document passed end-to-end through V5’s chunking pipeline and returned the original passage. A fresh 1,800-document import was accepted and began processing. Its 201-case score requires all three histories to finish indexing.

## Current Mem0 and Letta Code smoke tests

Mem0 OSS 2.2.1 extracted a fact through its native API and returned it through both native search and Qdrant’s sparse BM25 search. The local test used FastEmbed, Qwen3 1.7B for extraction, and Nomic Embed Text for dense vectors. Mem0’s PostgreSQL backend instead implements its lexical score with `ts_rank_cd` over lemmatized text. Its ranker applies keyword and entity scores to the semantic candidate set. [Mem0 Qdrant source](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/vector_stores/qdrant.py), [Mem0 PostgreSQL source](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/vector_stores/pgvector.py), [Mem0 ranking source](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/memory/main.py).

Letta Code 0.34.93 ran a local Qwen3 1.7B turn and retrieved the stored source message with its native message search in FTS mode. This is the current CLI’s local backend. Both smoke tests used a single synthetic fact and provide no matched accuracy score. [Letta Code release](https://github.com/letta-ai/letta-code/releases/tag/v0.34.93).

[Per-case retrieval results and input fingerprints](dolphinbench-retrieval-followup.json).
