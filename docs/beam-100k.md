# BEAM 100K: Lobu 27 against past.dev

[BEAM](https://huggingface.co/datasets/Mohammadta/BEAM) tests long-term memory over long chats between a user and an assistant. This report covers its 100K tier: 20 conversations of about 100,000 tokens each, 5,732 turns, and 400 questions in ten categories. Larger tiers (500K, 1M and 10M tokens per conversation) are not covered here.

past.dev publishes its BEAM harness and per-question results in [pastdotdev/benchmarks](https://github.com/pastdotdev/benchmarks/tree/main/beam). These runs import that harness unchanged from commit `b3971de` (dataset loading, ExaBase's answer and judge prompts, the model client and the scoring) and replace only the memory system. The runner is [integrations/beam_lobu.py](../integrations/beam_lobu.py). Each `summary.json` records the SHA-256 digest of every imported file, so a reader can check that the scoring matched past.dev's.

Self-run, not a past.dev or BEAM result. Each row is a single run.

## Setup

- Dataset: `Mohammadta/BEAM` revision `3205395e`, the revision of past.dev's published run.
- Answer and judge model: `openai/gpt-5.6-luna` with reasoning off, through OpenRouter, as in past.dev's run.
- Memory: a local Lobu 27.0.0 install. Each turn is one event written with the public `save_memory` tool, with its author and its own timestamp, in a scope private to its conversation. Every event is indexed before any question is asked.
- Recall: one `read_knowledge` search with the question (50 results), then an exact `read_knowledge` read of those ids. Whole turns are added in rank order until the evidence reaches 8,000 tokens (o200k_base), the budget past.dev gives its own recall.
- Control: the same turns in one SQLite FTS5 file per conversation, ranked by BM25 over the question's words and filled into the same budget. It is a reference point, not a product.

## Results

| System | Question time | Score |
| --- | --- | ---: |
| past.dev (published) | As of the question | 92.08% |
| Lobu 27.0.0 | As of the question | 88.62% |
| SQLite FTS5 | As of the question | 87.12% |
| Lobu 27.0.0 | End of conversation | 87.45% |
| SQLite FTS5 | End of conversation | 85.66% |

Each question is scored from 0 to 1 against its rubric, and the score is the mean over 400 questions.

Lobu scores 3.46 points below past.dev. past.dev scores higher on 53 questions and Lobu on 10 (two-sided Wilcoxon signed-rank test over the paired per-question scores, p = 1e-6). Lobu scores 1.50 points above the FTS5 control (higher on 43 questions, lower on 33, p = 0.18).

| Category | past.dev | Lobu | FTS5 |
| --- | ---: | ---: | ---: |
| Abstention | 98.75 | 97.50 | 97.50 |
| Contradiction resolution | 78.12 | 70.94 | 68.44 |
| Event ordering | 100.00 | 100.00 | 100.00 |
| Information extraction | 95.00 | 81.67 | 81.04 |
| Instruction following | 96.25 | 95.00 | 90.62 |
| Knowledge update | 89.38 | 86.88 | 79.37 |
| Multi-session reasoning | 68.95 | 64.99 | 63.55 |
| Preference following | 100.00 | 98.75 | 98.75 |
| Summarization | 99.38 | 96.13 | 96.31 |
| Temporal reasoning | 95.00 | 94.37 | 95.63 |

The scores in this table are for questions asked as of the question. Most of the gap is in information extraction (13.3 points) and contradiction resolution (7.2 points).

Two answers failed for a reason outside the memory and count as 0, as past.dev's scoring counts them. OpenRouter refused one rubric verdict in Lobu's as-of run (question `14_summarization_0`, worth at most 0.03 points overall) and one answer in the FTS5 as-of run (`4_summarization_0`, at most 0.25 points).

## Question time

BEAM asks every question at the end of its conversation. past.dev asks each knowledge-update question as of the update turn that BEAM marks for it. For 39 of the 40, that turn comes before the end. The rows marked "As of the question" use past.dev's question times. Lobu bounds the read with `read_knowledge`'s `until` argument, and the control bounds its query by timestamp.

The question time matters most for knowledge updates. Asked at the end of the conversation, Lobu scores 73.12 there instead of 86.88, and the control 59.38 instead of 79.37.

In Lobu 27.0.0, `until` extends a datetime to the end of that day. For each of the 39 questions, the read could include between 1 and 12 later turns from the same day. [lobu#5438](https://github.com/lobu-ai/lobu/pull/5438) makes the bound exact. These 39 questions will be rerun on a release that includes it.

## Fact memories and standing guidance

These rows send the same model's answer, judge and extraction calls through a ChatGPT subscription (`codex exec`, `--llm codex`) rather than OpenRouter. Compare them with each other, not with the table above.

| Arm | Score | Against the row above | p |
| --- | ---: | ---: | ---: |
| Lobu, turns only | 87.62% | | |
| Lobu, turns plus fact memories | 88.58% | +0.97 | 0.36 |
| Same, plus every guidance memory at the head of the evidence | 87.90% | -0.68 | 0.29 |

The two transports differ by themselves. The same turns, recall and question times score 88.62% through OpenRouter and 87.62% through the subscription (-1.00, p = 0.16). That is as large as the gain from fact memories, so neither change shows a measurable effect.

Fact memories (`--facts`) are short typed notes that the same model extracts from each window of turns. They are stored with the public `save_memory` tool in the same scope, so one search ranks them with the turns. The run wrote 4,485 of them across all 20 conversations, and 35 were later replaced by an update. Of these, 2,287 were facts, 711 decisions, 529 guidance, 490 events and 468 preferences. The run log records the counts for every conversation. The summary file lists only the last four, because the counter was added while the run was in progress.

`--always-guidance` reads every current guidance memory with one `read_knowledge` listing and puts it ahead of the ranked evidence. Compared with fact memories alone, instruction following rose by 3.1 points, while summarization fell 5.7 and information extraction 4.7.

## Per-question data

[beam-100k.json](beam-100k.json) holds every arm's per-question score, its category, and the run fingerprint from its `summary.json`. That includes the models, the Lobu version, the dataset revision, the upstream digests and the recall settings. It also holds the paired comparisons reported above. past.dev's rows come from its published `results/100k/results.jsonl`.

## Reproduce

Check out [pastdotdev/benchmarks](https://github.com/pastdotdev/benchmarks) at `b3971de`. Start a Lobu install from [fixtures/beam](../fixtures/beam) (`bun install`, then `bunx lobu run --port 8941`). Then run:

```sh
python integrations/beam_lobu.py --upstream /path/to/pastdev-benchmarks/beam \
  --base-url http://localhost:8941 --split 100k --as-of past --output results/beam-lobu-100k-past
```

- Omit `--as-of past` to ask every question at the end of its conversation.
- Use `--memory fts` for the control.
- Add `--llm codex` to answer and judge through a ChatGPT subscription.
- Add `--facts` to write fact memories, and `--always-guidance` to read guidance first.

`OPENROUTER_API_KEY` must be set for the OpenRouter rows. A run resumes per conversation and per question.

Build the per-question file with:

```sh
python -I scripts/summarize-beam.py docs/beam-100k.json --reference pastdev \
  --pair fts:lobu --pair lobu-end:lobu --pair subscription:lobu \
  --pair facts:subscription --pair facts-guidance:facts \
  pastdev=/path/to/pastdev-benchmarks/beam/results/100k lobu=results/beam-lobu-100k-past \
  fts=results/beam-fts-100k-past lobu-end=results/beam-lobu-100k fts-end=results/beam-fts-100k \
  subscription=results/beam-lobu-100k-past-codex facts=results/beam-facts-100k \
  facts-guidance=results/beam-facts-guidance-100k-codex
```
