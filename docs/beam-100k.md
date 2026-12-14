# BEAM 100K: Lobu 27 against past.dev

[BEAM](https://huggingface.co/datasets/Mohammadta/BEAM) tests long-term memory over long chats between a user and an assistant. This report covers its 100K tier: 20 conversations of about 100,000 tokens each, 5,732 turns, and 400 questions in ten categories. [Larger tiers](#larger-tiers-500k-and-1m) adds past.dev's comparison at 500K and 1M tokens per conversation. The 10M tier is not covered.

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

The rows above still let later turns into some of these reads, for two reasons. In Lobu 27.0.0, `until` extends a datetime to the end of that day. [lobu#5438](https://github.com/lobu-ai/lobu/pull/5438) makes the bound exact, and Lobu 28.0.0 includes it. The other reason was in this runner. The dataset puts a day's turns one microsecond apart, and Lobu stores times to the millisecond, so every turn of a day was stored at the same instant. Even an exact bound then admits all of the question's day. The control stored its times the same way, to match Lobu. [#36](https://github.com/lobu-ai/agent-memory-benchmark/pull/36) stores a turn that the dataset times n microseconds into its day at n milliseconds instead, which keeps both the order of the turns and their day. Counted by the dataset's own times, Lobu's evidence held a later turn for 35 of the 39 questions (80 turns in all), and the control's for 35 (71 turns).

The 40 knowledge-update questions were rerun on Lobu 28.0.0 with the same recall, through the ChatGPT subscription. Compare these rows with each other. Lobu 27.0.0 is the "turns only" run in [Fact memories](#fact-memories-and-standing-guidance), which used the same transport.

| Memory | Turn times | Questions with a later turn | Knowledge update |
| --- | --- | ---: | ---: |
| Lobu 27.0.0 | One instant per day | 35 | 88.12 |
| Lobu 28.0.0 | One instant per day | 35 | 83.13 |
| Lobu 28.0.0 | A millisecond apart | 0 | 86.88 |
| SQLite FTS5 | A millisecond apart | 0 | 78.12 |
| past.dev (published, OpenRouter) | Its own store | 0 | 89.38 |

With exact times, no read holds a later turn, and the set of recalled turns changes for 37 of the 40 questions. On the same release, the fixed load scores 3.75 points above the old one (higher on 3 questions, lower on 1, p = 0.62). All three gains came with different evidence. The one loss, `13_knowledge_update_1`, recalled the same 16 turns in both loads, and its answer named the budget from before the update. Lobu 28.0.0 with exact times scores 1.25 points below 27.0.0 (p = 1) and 2.50 below past.dev, which is that same question. It scores 8.75 points above the control (higher on 5 questions, lower on 1, p = 0.22). None of these differences is significant over 40 questions.

## Lobu 28.0.0

Lobu 28.0.0 changes the recall in two ways that matter here. `until` is exact ([lobu#5438](https://github.com/lobu-ai/lobu/pull/5438)). A long event also gets up to two passage vectors beside its first one ([lobu#5434](https://github.com/lobu-ai/lobu/pull/5434)): one for characters 960 to 2,160 and one for its last 1,200 characters. The first vector still stops at 512 tokens, so the middle of a turn much longer than 3,360 characters has no vector. The 20 conversations were loaded into 28.0.0 with exact turn times, and all 400 questions were asked through the ChatGPT subscription. Compare this run with Lobu 27.0.0 through the subscription, the "turns only" run in [Fact memories](#fact-memories-and-standing-guidance).

| Category | past.dev (published) | Lobu 27.0.0 | Lobu 28.0.0 |
| --- | ---: | ---: | ---: |
| All questions | 92.08 | 87.62 | 88.70 |
| Abstention | 98.75 | 92.50 | 98.75 |
| Contradiction resolution | 78.12 | 68.13 | 68.75 |
| Event ordering | 100.00 | 100.00 | 100.00 |
| Information extraction | 95.00 | 79.27 | 82.08 |
| Instruction following | 96.25 | 92.50 | 91.87 |
| Knowledge update | 89.38 | 88.12 | 89.38 |
| Multi-session reasoning | 68.95 | 63.01 | 65.32 |
| Preference following | 100.00 | 100.00 | 100.00 |
| Summarization | 99.38 | 97.02 | 97.77 |
| Temporal reasoning | 95.00 | 95.63 | 93.13 |

Lobu 28.0.0 scores 1.09 points above 27.0.0 (higher on 33 questions, lower on 25, p = 0.36). That is not significant. past.dev's lead is 3.38 points, but its run used OpenRouter, which scored 1.00 point above the subscription for the same Lobu recall.

The passage vectors move long assistant turns up the ranking. BEAM names the turns each question is drawn from, its source turns. Of the 29 assistant turns that are source turns for an information-extraction question, 9 rank in the top five on 28.0.0 against 3 on 27.0.0. The evidence adds whole turns until it reaches 8,000 tokens, so those long turns also take more of the budget. A question's evidence holds a median of 12 turns instead of 16.5, and assistant text makes up 93% of its characters on average instead of 86%. The share of source turns that reach the evidence fell from 0.616 to 0.548 over the 355 questions that name any, and from 0.626 to 0.516 for multi-session reasoning. The score rose all the same, in multi-session reasoning too, so this share does not predict the score well.

The knowledge-update questions show how far the answer and the verdict alone can move a category. This run recalled the same evidence for them as the 40-question rerun in [Question time](#question-time), from the same load and question times. It scores 89.38 on them where the rerun scored 86.88.

### Partial runs: passages and text-only ranking

The two runs below are partial, and neither changes the full result above. The passages run scored conversations 1 to 5 and 7 (120 questions), and the text-only run conversations 1 to 8 (160 questions). Each is paired with whole-turn recall from the same load, and with the full Lobu 28.0.0 run on the questions they share. Those questions are easier than the tier: in the full run, whole turns score 90.42 on the passages questions and 89.58 on the text-only ones, against 88.70 on all 400.

Both runs read a second load of the same 5,732 turns into Lobu 28.0.0, made the same way as the first, while the full run read the first load. The load alone moves the score. Whole turns from the second load, asked with the full run's settings over conversations 1 to 8, score 88.18 against 89.58 from the first load, higher on 5 questions and lower on 13 (p = 0.072). Most of that gap is in multi-session reasoning (44.90 against 51.61), information extraction (79.17 against 83.85) and summarization (93.75 against 97.03). On the passages questions, whole turns from the second load score 88.59 against 90.42. Each change below is therefore paired with this second-load run, which differs from it only in the change under test. The pairing with the first load is kept for reference. Whole-turn recall from the two loads holds the same set of turns for 180 of the 400 questions, in the same order for 22. It reaches about the same share of source turns, 54.8% from the first load and 54.4% from the second.

The source-turn shares in this section come from replaying the recall without calling a model: each question's search and evidence, then the share of its reachable source turns, those before the question time, that the evidence holds. That is 1,094 turns over the 355 questions that name any.

#### Passages instead of whole turns

`--evidence passages` ranks with one public `search_memory` call at its 50-result ceiling. For each turn, the answer model gets the passage `search_memory` returns instead of the whole turn. A turn up to 500 characters comes back whole. A longer one comes back as a window of about 500 characters around the words of the question. With the same 8,000-token budget, a question's evidence holds a median of 49 turns instead of 12, and a median of 36 of them are windows. `search_memory` has no date bound, so the runner drops hits after the question time once `search_memory` has capped its results.

The evidence reaches 70.3% of the source turns against 54.4% for whole turns, more on 121 questions and fewer on none. Counting only the turns that arrive whole, it reaches 54.7%. The answers score lower all the same: 86.40 against 88.59 for whole turns from the same load, higher on 12 questions and lower on 12 (p = 0.45). That gap is not significant. Against the first load it was 86.40 against 90.42, higher on 5 and lower on 14 (p = 0.048), so the load accounts for 1.83 of those 4 points and passages for the other 2.19. The 120 questions come from six conversations of a run that was stopped. Conversation 6 is missing because the run was stopped by hand to free the subscription for another run. All 20 of its questions had been answered, but the runner writes a conversation's rows only once all of its verdicts are in, and none were written. It was not left out for its score.

Each category has 12 of the 120 questions. "Higher" and "lower" count the questions where passages scored above or below whole turns from the same (second) load.

| Category | Whole turns, first load | Whole turns, second load | Passages | Higher | Lower |
| --- | ---: | ---: | ---: | ---: | ---: |
| Abstention | 95.83 | 100.00 | 91.67 | 0 | 1 |
| Contradiction resolution | 70.83 | 68.75 | 63.54 | 1 | 3 |
| Event ordering | 100.00 | 97.78 | 100.00 | 1 | 0 |
| Information extraction | 89.58 | 83.33 | 88.19 | 3 | 1 |
| Instruction following | 100.00 | 100.00 | 95.83 | 0 | 1 |
| Knowledge update | 97.92 | 97.92 | 81.25 | 0 | 2 |
| Multi-session reasoning | 52.92 | 44.38 | 50.83 | 3 | 2 |
| Preference following | 100.00 | 100.00 | 95.83 | 0 | 1 |
| Summarization | 99.17 | 95.83 | 98.96 | 4 | 1 |
| Temporal reasoning | 97.92 | 97.92 | 97.92 | 0 | 0 |

The two knowledge-update losses make up that category's whole drop, and both show the same failure: a passage is a window around the question's words, and it left out the sentence with the updated value. `3_knowledge_update_1` asks how many project cards the gallery holds. Both runs recalled the turn that says "now I have a total of 10 cards". Its passage starts just after that sentence, at the words "Bootstrap 5.3.0" from the question, and the answer said 8, the count from an earlier turn. `5_knowledge_update_1` asks how many conditional probability problems the user is practicing. The whole turn says "I've recently increased my practice sessions to 12 conditional probability problems". Its passage keeps the same turn's earlier "I've completed 8 conditional probability problems", and the answer said 8. Both questions also score lower than whole turns from the second load. They show the failure, but the comparison cannot say how many of the other 10 losses against the same load it caused.

#### Text-only ranking

Lobu ranks by text alone when a search has no query embedding. Lobu 28.0.0's hybrid ranking divides the text score by one plus the logarithm of the turn's length, but its text-only ranking did not, so long turns outranked short ones that matched better. [lobu#5480](https://github.com/lobu-ai/lobu/pull/5480) applies the same division to text-only ranking. On the second load, text-only ranking reaches 26.9% of the source turns without that change and 45.6% with it, against 54.4% for the hybrid ranking. Those shares measure retrieval, not answers.

This run asks the questions on the Lobu 28.0.0 runtime with lobu#5480's change patched in. Its embedding service points at an address that refuses connections, so every search ranks by text alone. Over conversations 1 to 8 (160 questions), it scores 87.80 against 88.18 for the hybrid ranking from the same load, higher on 14 questions and lower on 12 (p = 0.72). These 160 questions show no difference in answer quality between the two rankings. Against the first load it scored 87.80 against 89.58, higher on 8 and lower on 14 (p = 0.19), so the load accounts for most of that gap.

Each category has 16 of the 160 questions. "Higher" and "lower" count the questions where text-only ranking scored above or below hybrid ranking from the same (second) load. Knowledge update falls on 2 of its 16, `6_knowledge_update_0` and `8_knowledge_update_1`, against either load. Information extraction and summarization rise, higher on 3 and 4 questions and lower on 1 and none.

| Category | Hybrid, first load | Hybrid, second load | Text only | Higher | Lower |
| --- | ---: | ---: | ---: | ---: | ---: |
| Abstention | 96.88 | 100.00 | 93.75 | 0 | 1 |
| Contradiction resolution | 69.53 | 68.75 | 67.19 | 2 | 2 |
| Event ordering | 100.00 | 98.33 | 100.00 | 1 | 0 |
| Information extraction | 83.85 | 79.17 | 86.98 | 3 | 1 |
| Instruction following | 100.00 | 100.00 | 100.00 | 0 | 0 |
| Knowledge update | 98.44 | 98.44 | 85.94 | 0 | 2 |
| Multi-session reasoning | 51.61 | 44.90 | 50.99 | 4 | 4 |
| Preference following | 100.00 | 100.00 | 96.88 | 0 | 1 |
| Summarization | 97.03 | 93.75 | 99.38 | 4 | 0 |
| Temporal reasoning | 98.44 | 98.44 | 96.88 | 0 | 1 |

### Claims next to the turns

Claims at the head of the evidence do not raise the score. With `--claims`, all 400 questions score 88.30 against 88.70 for the full Lobu 28.0.0 run (higher on 33 questions, lower on 31, p = 0.89). The two categories where past.dev leads most stay where they were: information extraction 82.19 against 82.08, and contradiction resolution 69.06 against 68.75. The 1M tier was not run with claims.

A claim is one attribute of one subject and its value, as a turn states it, in the form past.dev's published recall shows: `Speaker: subject attribute: value. Effective <date>.` The extraction model, the same model as the answers, reads each conversation a window of turns at a time (the windows `--facts` uses), and is shown the keys already written so that a changed value can reuse its key. Each claim is saved with the public `save_memory` tool as a `fact` in the conversation's scope, at its source turn's time and linked to that turn. A claim that cites a turn outside its window is credited to the window's last user turn; 45 were. The run wrote 5,846 claims under 5,528 keys, and 263 of those keys got a later value.

The claims carry no supersede links: Lobu's search drops a superseded row whatever the question's time, so a question asked before a change would lose the value that was current then. The runner tracks replacement itself instead. One `read_knowledge` search returns up to 12 claims under the question's date bound, 12 being the 90th percentile of claims per question in past.dev's published recall. A claim whose key got a later value by the question's time is marked with that time and followed by the later claim. The usual turn search, restricted to turns, fills the rest of the 8,000 tokens. A question's evidence holds a median of 12 claims and 11 turns, and 288 claims across 187 questions were marked as replaced. On all 400 questions, the turns in the evidence are the leading turns of the whole-turn ranking from the same load.

The run read the second load from [Partial runs](#partial-runs-passages-and-text-only-ranking) with the claims added, so the 400-question comparison also carries the load effect. Over conversations 1 to 8, against whole turns from the same load, claims score 89.24 against 88.18 (higher on 15, lower on 10, p = 0.40). Multi-session reasoning rises from 44.90 to 63.75 there (higher on 6, lower on 2), and summarization from 93.75 to 99.38 (higher on 4, lower on none). On conversations 9 to 20, which have only the first load to pair with, multi-session reasoning falls from 74.45 to 71.12 (higher on 4, lower on 5).

"Higher" and "lower" count the questions where claims scored above or below the full Lobu 28.0.0 run. Each category has 40 questions.

| Category | Lobu 28.0.0 | Claims | Higher | Lower |
| --- | ---: | ---: | ---: | ---: |
| Abstention | 98.75 | 92.50 | 0 | 3 |
| Contradiction resolution | 68.75 | 69.06 | 8 | 5 |
| Event ordering | 100.00 | 99.33 | 0 | 1 |
| Information extraction | 82.08 | 82.19 | 6 | 5 |
| Instruction following | 91.87 | 98.12 | 4 | 0 |
| Knowledge update | 89.38 | 81.88 | 0 | 3 |
| Multi-session reasoning | 65.32 | 68.17 | 8 | 7 |
| Preference following | 100.00 | 99.38 | 0 | 1 |
| Summarization | 97.77 | 97.38 | 3 | 5 |
| Temporal reasoning | 93.13 | 95.00 | 4 | 1 |

The replacement depends on a changed value reusing its key, and the knowledge-update losses show the extraction model does not always reuse it. `10_knowledge_update_1` asks for the peer-reviewed draft's deadline. The update was filed as `new screenplay deadline: April 25, 2024`, under a different key from `editing deadline for peer-reviewed draft: April 20, 2024`, so April 20 was never marked as replaced, and the April 25 claim was not among the 12. The answer said April 20. In `13_knowledge_update_1`, the two budgets sit under `monthly book budget` ($35) and `January book budget` ($50), and the answer chose $35. The three abstention losses answered from claims close to the question's words instead of saying the conversation does not cover it. Two of them are in conversations 1 to 8, where whole turns from the same load abstained correctly. In `20_abstention_0`, the answer credited Jake with a documentation plan that the assistant had proposed.

## Larger tiers: 500K and 1M

The 500K and 1M tiers each have 35 conversations and 700 questions, 70 per category. Lobu's loads hold 38,058 turns at 500K and 74,630 at 1M. The install, the recall (50 results, 8,000 tokens) and past.dev's question times are the same as above. past.dev asks 66 of the 500K knowledge-update questions and 65 of the 1M ones before the end of the conversation. These runs predate both fixes in [Question time](#question-time). Lobu's evidence held a later turn for 47 of the 66 questions at 500K (129 turns) and 48 of the 65 at 1M (82 turns). The knowledge-update questions of both tiers are [rerun below](#knowledge-update-on-lobu-2800) on Lobu 28.0.0.

These rows answer and judge through the ChatGPT subscription (`--llm codex`), while past.dev's published runs use OpenRouter. At 100K, the subscription scored 1.00 point below OpenRouter with the same recall (p = 0.16). That effect was not measured at 500K or 1M, so this section cannot say how much of the gap below comes from the transport.

| Tier | past.dev (published) | Lobu 27.0.0 | Difference | past.dev higher | Lobu higher | p |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 500K | 89.63% | 84.95% | -4.68 | 119 | 26 | 2e-9 |
| 1M | 90.65% | 85.17% | -5.48 | 151 | 32 | 9e-14 |

"past.dev higher" and "Lobu higher" count questions; p is the same two-sided Wilcoxon signed-rank test as above. No answer or verdict failed in either run.

| Category | past.dev 500K | Lobu 500K | past.dev 1M | Lobu 1M |
| --- | ---: | ---: | ---: | ---: |
| Abstention | 92.14 | 93.57 | 97.14 | 95.71 |
| Contradiction resolution | 78.57 | 69.64 | 75.36 | 64.82 |
| Event ordering | 100.00 | 100.00 | 99.81 | 99.07 |
| Information extraction | 86.32 | 73.23 | 83.98 | 69.89 |
| Instruction following | 92.02 | 85.36 | 96.43 | 86.01 |
| Knowledge update | 86.07 | 85.83 | 85.71 | 85.71 |
| Multi-session reasoning | 71.39 | 56.75 | 72.82 | 65.62 |
| Preference following | 99.05 | 98.10 | 98.87 | 97.02 |
| Summarization | 97.25 | 94.12 | 99.60 | 96.80 |
| Temporal reasoning | 93.45 | 92.86 | 96.79 | 91.07 |

The gap sits where it does at 100K: information extraction (13.1 points at 500K, 14.1 at 1M) and contradiction resolution (8.9 and 10.5). Multi-session reasoning (14.6 and 7.2) and instruction following (6.7 and 10.4) widen at the larger tiers. Knowledge update matches past.dev at both, with later turns in the evidence.

### Knowledge update on Lobu 28.0.0

The 500K and 1M knowledge-update questions were rerun on Lobu 28.0.0 with exact turn times, through the subscription. No read held a later turn at either tier.

| Tier | past.dev | Lobu 27.0.0 | Lobu 28.0.0, exact times | Against 27.0.0 | p |
| --- | ---: | ---: | ---: | ---: | ---: |
| 500K | 86.07 | 85.83 | 82.14 | -3.69 (4 higher, 5 lower) | 0.30 |
| 1M | 85.71 | 85.71 | 79.29 | -6.43 (4 higher, 7 lower) | 0.07 |

Both tiers score lower on 28.0.0 than on 27.0.0, by 3.69 and 6.43 points, and neither difference is significant at 0.05. The 28.0.0 loads differ from 27.0.0's in both the turn times and the passage vectors, so these rows do not separate the two changes. At both tiers, every question that changed recalled a different set of turns. past.dev scores higher than Lobu 28.0.0 on 4 of the 70 questions at 500K and lower on none (p = 0.12), and at 1M higher on 7 and lower on 2 (p = 0.18).

The per-question scores are in [beam-500k.json](beam-500k.json) and [beam-1m.json](beam-1m.json).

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

## Built-in agent memory

A Lobu agent gets memory from `@lobu/plugin-memory`. In 27.0.0, after each turn the plugin saves one observation: the user message and the reply as quoted excerpts of up to 800 characters each, under a fixed header. Before each turn it makes one `search_memory` call (6 content results) and puts the raw JSON result into the prompt. `--memory agent` makes the same calls through the same public tools for every answered turn, then asks each question with the plugin's recall as the only evidence.

`search_memory` has no date bound, so these rows ask every question at the end of the conversation. They run through the ChatGPT subscription. Compare them with each other.

The rows marked "expanded" measure the recall that [lobu#5454](https://github.com/lobu-ai/lobu/pull/5454) adds to the plugin after 27.1.0. "As shipped" means 27.0.0. The same `search_memory` ranking is asked for 50 results, and an exact `read_knowledge` read expands the ranked ids. Whole records are added in rank order until the evidence reaches the budget.

| Capture | Recall | Recalled tokens | Evidence text | Score | Against shipped | p |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 800-character excerpts | As shipped | 1,177 | 344 | 79.18% | | |
| Full turns | As shipped | 1,188 | 347 | 80.88% | +1.71 | 0.31 |
| 800-character excerpts | Expanded, 2,000 tokens | 1,922 | 1,526 | 83.60% | +4.43 | 0.0002 |
| Full turns | Expanded, 2,000 tokens | 1,964 | 1,512 | 84.03% | +4.85 | 0.0004 |
| 800-character excerpts | Expanded, 8,000 tokens | 7,957 | 6,290 | 85.12% | +5.94 | 7e-6 |
| Full turns | Expanded, 8,000 tokens | 7,962 | 6,478 | 86.65% | +7.48 | 2e-7 |

Token counts are medians per question (o200k_base). "Evidence text" counts only the recalled memory text, without the JSON fields around it.

The shipped recall is what limits built-in memory. Each `search_memory` result carries a snippet of about 500 characters, so a question gets about 350 tokens of evidence. Saving whole turns therefore changes little while recall stays the same (+1.71, not significant). Expanding the same ranked results is significant at both budgets. With excerpts, going from 2,000 to 8,000 tokens adds 1.51 points (p = 0.14). Full turns with the 2,000-token budget score 84.03%, 0.42 points above excerpts at that budget (p = 0.65; higher on 53 questions, lower on 42). That row is the closest to lobu#5454, which captures whole turns of up to 16,000 characters per role and bounds the recall block at 8,000 characters, about 2,000 tokens. The plugin also lists matching entities, which these runs do not have. With full turns and the 8,000-token budget, built-in memory reaches 86.65%, 2.63 points above the 2,000-token budget (p = 0.011). The careful client asked at the end of the conversation through OpenRouter scores 87.45%, but the transports differ.

| Category | As shipped | Full turns, expanded to 8,000 tokens |
| --- | ---: | ---: |
| Contradiction resolution | 56.87 | 66.56 |
| Information extraction | 61.30 | 82.81 |
| Instruction following | 87.50 | 95.63 |
| Knowledge update | 51.88 | 74.38 |
| Multi-session reasoning | 43.59 | 59.49 |

The other five categories stay within 2.5 points. The [DolphinBench agent runs](dolphinbench-agent-runs.md) point the same way: showing an agent 40 recalled memories instead of 8 passed 42 more of 600 tests.

## Token use and cost

Every row in this report was run before the runner recorded token use, except the knowledge-update rerun in [Question time](#question-time) and the runs on [Lobu 28.0.0](#lobu-2800). That includes the 500K and 1M rows on Lobu 27.0.0. Their token use and cost are not recorded, and this report does not estimate them. Each 100K knowledge-update rerun costs $0.10 to $0.12 at list prices for its 40 answers and their judging. The full 400-question run on Lobu 28.0.0 costs $1.35, the 500K knowledge-update rerun $0.19 and the 1M one $0.23, each for its 70 answers and their judging. The partial passages run costs $0.44 for its 120 answers and their judging, plus $0.14 for 65 calls of runs that were stopped and resumed. The same run also made 222 calls ($0.22 at list prices) on conversations 6, 8, 9 and 10, which it stopped before their rows were written; they are not part of its cost. The partial text-only run costs $0.51 for its 160. The whole-turn run on the second load costs $0.61 for its 160 answers and their judging. Five of its calls reported no token use, so that total is slightly low. The claims run costs $3.00: $1.43 for 487 claim extraction calls, $0.92 for 414 answer calls and $0.65 for 1,081 judge calls. 51 of its calls reported no token use. The per-question files have the totals per call kind.

Runs from now on write one line per model call to `usage.jsonl` in the run's directory. Each line has the call's kind (answer, judge or fact extraction), its transport, the model, the conversation and question (or extraction window), and the input, cached input, output and reasoning tokens the transport reported. A call that came back without usage is marked as missing, not guessed. `summary.json` totals the calls per kind.

- Through OpenRouter, the counts come from each response's `usage` object. past.dev's client already asks for it and then drops it. The runner reads it as each response arrives without editing the client, so the upstream digests do not change. OpenRouter's own charge for each call is kept next to the counts.
- Through the subscription, the counts come from the `turn.completed` event of `codex exec --json`. Codex adds its own fixed context to every call, so a call counts more input tokens than the same call through OpenRouter. A one-word prompt counted 6,732 input tokens through codex-cli 0.171.0.

Both transports count cached input tokens as part of the input tokens, and reasoning tokens as part of the output tokens. A resumed run appends to the same file and counts each call once. A conversation's answer and judge calls count from the run that wrote its scores. Calls that a stopped run made for the same conversation are listed apart as discarded.

`scripts/summarize-beam.py` prices the totals with the snapshot the [DolphinBench agent runs](dolphinbench-agent-runs.md#token-use-in-the-test-phase) use: [`pricing/latest.json`](https://github.com/mem0ai/dolphinbench/blob/81cb6f8405b40a9e76089cef650806a80af06ea2/pricing/latest.json) in mem0ai/dolphinbench, dated 2026-06-10, which takes GPT-5.6 Luna's rates from [OpenAI's model page](https://developers.openai.com/api/docs/models/gpt-5.6-luna). That is $0.20 per million input tokens, $0.02 per million cached input tokens, $0.25 per million tokens written to the cache and $1.20 per million output tokens, for prompts up to 272,000 tokens. The script stops on a longer prompt rather than price it at the wrong rate. The subscription is not billed per token, so for its rows the figure is what the same tokens would cost at list prices.

The cost covers every answer, judge and extraction call, including retried calls and replies that were rejected. It leaves out:

- Lobu's own work. The local install computes embeddings with its bundled `bge-base-en-v1.5` model on the same machine, so there are no tokens to count, and that compute is not measured. Lobu 27.0.0 makes its own model calls (a query rewrite when a `read_knowledge` search finds nothing, and policy classifiers) only through a model provider in the workspace. [fixtures/beam](../fixtures/beam) configures none, so they do not run.
- OpenRouter requests that failed with an HTTP error. They carry no usage.
- Subscription calls that timed out or failed before finishing a turn. Codex reports no usage for them, so they are counted as calls with missing usage.

## Per-question data

[beam-100k.json](beam-100k.json) holds every arm's per-question score, its category, and the run fingerprint from its `summary.json`. That includes the models, the Lobu version (and the build, when the version does not name it), the dataset revision, the upstream digests and the recall settings. An arm that scored fewer conversations than past.dev's run is marked `partial`, with the conversations it scored. The file also holds the paired comparisons reported above. past.dev's rows come from its published `results/100k/results.jsonl`.

## Reproduce

Check out [pastdotdev/benchmarks](https://github.com/pastdotdev/benchmarks) at `b3971de`. Start a Lobu install from [fixtures/beam](../fixtures/beam) (`bun install`, then `bunx lobu run --port 8941`). Then run:

```sh
python integrations/beam_lobu.py --upstream /path/to/pastdev-benchmarks/beam \
  --base-url http://localhost:8941 --split 100k --as-of past --output results/beam-lobu-100k-past
```

- Omit `--as-of past` to ask every question at the end of its conversation.
- Use `--memory fts` for the control.
- Add `--llm codex` to answer and judge through a ChatGPT subscription.
- Use `--split 500k` or `--split 1m` for the larger tiers, each with its own `--output` directory (a directory keeps its load's ledger and scope tag), and past.dev's `results/500k` or `results/1m` as the reference when building their per-question files.
- The fact-memory, guidance-first, passages and claims rows use the runner at `d45e592`, the last one with `--facts`, `--always-guidance`, `--evidence passages` and `--claims`. Add `--facts` to write fact memories, and `--always-guidance` to read guidance first.
- For the knowledge-update rerun, set `@lobu/cli` to 28.0.0 in [fixtures/beam](../fixtures/beam) and add `--llm codex --categories knowledge_update`. The "one instant per day" row on 28.0.0 uses the runner at `b641fe2`, before #36. The full 400-question row on 28.0.0 drops `--categories`, and the 500K and 1M rows add `--split 500k` or `--split 1m`.
- The partial runs in [Lobu 28.0.0](#partial-runs-passages-and-text-only-ranking) read a second load: load the turns into a fresh install with `--phase ingest`, then copy its `ledger` directory and `scope-tag.txt` into each run's output directory and score with `--phase score --llm codex`. The passages run, on the runner at `d45e592`, adds `--evidence passages --conversation-ids 1,2,3,4,5,7`. The text-only run needs a Lobu build that includes lobu#5480: after the load, restart the install with `EMBEDDINGS_SERVICE_URL` set to an address that refuses connections, and add `--conversations 8`. The whole-turn run on the second load adds only `--conversations 8`, on the stock install with its embedding service. `--lobu-build` records in `summary.json` a build that its version does not name.
- The claims run, on the runner at `d45e592`, copies the second load's `ledger` directory and `scope-tag.txt` into its output directory the same way, then runs `--phase ingest` and `--phase score` on the stock install, both with `--claims --llm codex`. That runner's `--evidence passages` ranks with `search_memory`, which cannot leave the claims out, and a separate output directory does not separate the server scope. Run the passages arm before the claims are written, or on a load without them.
- Use `--memory agent` for the built-in agent memory rows. Add `--agent-recall expand --recall-budget 2000` (or `8000`) for the expanded recall. To recall over full turns, copy the `ledger` directory of an existing `--memory lobu` load into the output directory and pass that load's `--scope-tag`.

`OPENROUTER_API_KEY` must be set for the OpenRouter rows. A rerun into the same `--output` resumes per conversation: a conversation with saved rows is not asked again, and one stopped before its rows were written is asked again in full. It resumes only with the settings those rows were scored with, which the output directory's `run-settings.json` records (or, for a directory from before that file, its `summary.json`); to change a setting, pass a new `--output`. Each run writes its token use to `usage.jsonl` and the totals per call kind to `summary.json`.

Build the per-question file with the command below. It also prints each arm's token use and its cost at list prices, or that it was not recorded.

```sh
python -I scripts/summarize-beam.py docs/beam-100k.json --reference pastdev \
  --pair fts:lobu --pair lobu-end:lobu --pair subscription:lobu \
  --pair facts:subscription --pair facts-guidance:facts \
  --pair agent-fullturns:agent --pair agent-expand2k:agent --pair agent-expand8k:agent \
  --pair agent-expand8k:agent-expand2k --pair agent-expand8k-fullturns:agent \
  --pair agent-expand2k-fullturns:agent --pair agent-expand2k-fullturns:agent-expand2k \
  --pair agent-expand8k-fullturns:agent-expand2k-fullturns \
  --pair lobu28-ku:lobu28-ku-oldtimes --pair lobu28-ku:subscription --pair fts-ku:lobu28-ku \
  --pair lobu28:subscription --pair lobu28-passages:lobu28 --pair lobu28-textonly:lobu28 \
  --pair lobu28-load2:lobu28 --pair lobu28-passages:lobu28-load2 --pair lobu28-textonly:lobu28-load2 \
  --pair lobu28-claims:lobu28 --pair lobu28-claims:lobu28-load2 \
  pastdev=/path/to/pastdev-benchmarks/beam/results/100k lobu=results/beam-lobu-100k-past \
  fts=results/beam-fts-100k-past lobu-end=results/beam-lobu-100k fts-end=results/beam-fts-100k \
  subscription=results/beam-lobu-100k-past-codex facts=results/beam-facts-100k \
  facts-guidance=results/beam-facts-guidance-100k-codex agent=results/beam-agent-100k-codex \
  agent-fullturns=results/beam-agentrecall-fullturns-100k-codex \
  agent-expand2k=results/beam-agentexpand2k-100k-codex agent-expand8k=results/beam-agentexpand8k-100k-codex \
  agent-expand8k-fullturns=results/beam-agentexpand8k-fullturns-100k-codex \
  agent-expand2k-fullturns=results/beam-agentexpand2k-fullturns-100k-codex \
  lobu28-ku=results/beam-lobu28-100k-past-ku lobu28-ku-oldtimes=results/beam-lobu28-100k-past-ku-oldtimes \
  fts-ku=results/beam-fts-100k-past-ku lobu28=results/beam-lobu28-100k-past \
  lobu28-passages=results/beam-lobu28-100k-passages lobu28-textonly=results/beam-lobu28-100k-novec-n1 \
  lobu28-load2=results/beam-lobu28-100k-turns-load2 lobu28-claims=results/beam-lobu28-100k-claims
```

The 500K file takes `--pair lobu28-ku:lobu` and the arms `pastdev` (past.dev's `results/500k`), `lobu=results/beam-lobu-500k-codex` and `lobu28-ku=results/beam-lobu28-500k-past-ku`. The 1M file takes the same pair with past.dev's `results/1m`, `lobu=results/beam-lobu-1m-codex` and `lobu28-ku=results/beam-lobu28-1m-past-ku`.
