# DolphinBench agent runs with Lobu memory

These runs put an agent in front of DolphinBench's mock apps and give it Lobu as its memory. Every row covers all 600 tests over the same 13,539 history events, with GPT-5.6 Luna at high reasoning effort as the agent model. The rows differ in the agent loop and in how much memory the agent is shown before it acts.

Self-run, not an official DolphinBench result. The agent is GPT-5.6 Luna on a ChatGPT subscription (Codex backend, 272,000-token context), not the Azure route used for the published leaderboard, and ChatGPT GPT-5.6 Sol applies the upstream rubrics as a substitute judge. The memory setup was tuned on the same public 600 tests it is scored on. Each row is a single run.

## Results

| Agent | Memory shown to the agent | Tests passed |
| --- | --- | ---: |
| Hermes | 8-memory preview | 427 / 600 |
| Hermes | 40-memory preview | 469 / 600 |
| Hermes | 40-memory preview, rarity-weighted keyword rank | 491 / 600 |
| Hermes | Same, plus guidance to carry over specifics | 494 / 600 |
| pi agent loop | 40-memory preview, rarity-weighted keyword rank | 510 / 600 |
| pi agent loop | Same, second run | 502 / 600 |
| pi agent loop | Same, with a checklist written before the turn | 485 / 600 |
| pi agent loop | 6-memory preview, rarity-weighted keyword rank | 496 / 600 |

The [case-by-case verdicts](dolphinbench-agent-runs.json) include each run's plan, the fingerprint of the memory plugin and server build it used, and per-test diagnostics.

Paired comparisons on the tests whose verdict changed (exact two-sided test). The first four rows compare a change with the row above it in the results table:

| Change | Newly passed | Newly failed | p |
| --- | ---: | ---: | ---: |
| 8 to 40 memories in the preview | 87 | 45 | 0.0003 |
| Rarity-weighted keyword rank | 55 | 33 | 0.025 |
| Guidance to carry over specifics | 33 | 30 | 0.80 |
| pi agent loop in place of Hermes | 47 | 31 | 0.089 |
| pi agent loop, second run, against the same Hermes row | 45 | 37 | 0.44 |
| pi agent loop, second run against the first | 29 | 37 | 0.39 |
| Checklist, against the first pi run | 39 | 64 | 0.018 |
| Checklist, against the second pi run | 48 | 65 | 0.13 |
| 6-memory preview, against the first pi run | 35 | 49 | 0.16 |
| 6-memory preview, against the second pi run | 39 | 45 | 0.59 |

The two pi runs are the same setup. They agree on 534 tests and differ on 66: 37 passed only in the first run and 29 only in the second. That is how much one setup varies from run to run, and it is as large as the difference the guidance line made (63 tests changed), so 491 and 494 read as two runs of the same setup. It is also about the size of the gap between pi and Hermes. The pi loop passed more tests than Hermes in both runs, but the second run's margin is within that variation, so its gain is not established.

## What changed in each row

**40-memory preview.** Before the agent's first turn, the memory plugin searches Lobu with the task text and shows the results. The first row shows up to 8 results. The others show up to 40 results, each cut to 2,000 characters, within a 32,000-character budget. The agent can also call `lobu_search` (20 results by default, 50 at most) and `lobu_read`.

**Rarity-weighted keyword rank.** Lobu's keyword score weighs each query word by how few stored items contain it, so the one name a question asks about outweighs its everyday words. This is in Lobu since [lobu#5436](https://github.com/lobu-ai/lobu/pull/5436). The runs used the same server image with that change applied to the server bundle.

**pi agent loop.** The agent loop is [pi-agent-core](https://www.npmjs.com/package/@mariozechner/pi-agent-core) 0.73.1, set up the way Lobu's own agent turns set it up, in place of Hermes. It sees only the mock app tools plus `lobu_search` and `lobu_read`, with the same memory plugin code, server, model, effort and judge. Twelve of its 600 tests come from a rerun that passes the app the arguments the model wrote: pi 0.73.1 turned an explicit `null` into an empty value, which the grader rejects as a mismatch between the app log and the transcript. That is fixed in Lobu by [lobu#5439](https://github.com/lobu-ai/lobu/pull/5439).

**Checklist.** Before the agent's turn, one model call with no tools (the same model at low effort, about 10 seconds) reads the request and the same 40-memory preview and writes a checklist: which memories the request is about, the specifics the result has to carry, any standing rule the user set, what to leave out and what is missing. The agent sees the checklist after the memories. This passed fewer tests than either plain pi run. The agent skipped the expected app action in 13 tests, against 5 and 6 without the checklist, and had every source message before acting in 471 tests, against 480 and 484.

**6-memory preview.** The preview holds 6 memories in place of 40, a median of 4,600 characters against 30,200. Every source message was in the preview in 291 tests, against 432, but the agent searched more (1.7 searches per test against about 1) and had every source message before acting in 462. It passed 496 tests, 6 and 14 fewer than the two 40-memory runs, and neither gap is established. With Hermes, going from 8 to 40 memories was worth 42 tests.

## Evidence in the first results

This check makes no model calls. Each test's request is sent to Lobu once, the way the memory preview sends it, to the server before the rarity-weighted keyword rank and to the server with it. A test is complete at a cutoff when every source message behind it is within that many results.

| Results kept | Before | Rarity-weighted rank | Newly complete | No longer complete |
| ---: | ---: | ---: | ---: | ---: |
| 8 | 273 | 320 | 57 | 10 |
| 20 | 345 | 391 | 57 | 11 |
| 40 | 399 | 436 | 46 | 9 |
| 50 | 412 | 446 | 42 | 8 |

At 8 results the mean share of source messages found rises from 50.5% to 58.7%. The [ranks for each test](dolphinbench-agent-runs-retrieval.json) come from `rank_at_k.py`.

The [earlier retrieval replay](dolphinbench-retrieval-followup.md) counted 276 tests complete at 8 for Lobu's ranking at the time, 305 for SQLite FTS5 and 322 to 326 for PostgreSQL BM25. It used its own request text and scoring script, so the figures here sit beside those and are not a paired comparison with them.

## Where the remaining failures are

| Row | All evidence in the preview | All evidence before the agent acted | Expected app action made | Median agent time |
| --- | ---: | ---: | ---: | ---: |
| Hermes, 40-memory preview | 390 | 460 | 570 | 48 s |
| Hermes, ranked | 432 | 483 | 576 | 45 s |
| Hermes, ranked, with guidance | 432 | 478 | 570 | 46 s |
| pi agent loop, ranked | 432 | 480 | 594 | 15 s |
| pi agent loop, ranked, second run | 432 | 484 | 595 | 15 s |
| pi agent loop, ranked, checklist | 432 | 471 | 587 | 15 s, plus 10 s for the checklist |
| pi agent loop, 6-memory preview | 291 | 462 | 596 | 16 s |

In the first pi run, 480 tests had every source message in front of the agent before it acted and 88% of those passed. The other 120 passed 72% of the time: 82% of the 66 where the agent did not search, and 59% of the 54 where it searched and still did not surface every source message. Of its 90 failures, 56 had complete evidence, 22 came after a search that missed, and 12 came with no search. Where pi is ahead of Hermes, it is in making the expected app action (594 against 570 to 576): Hermes sometimes scheduled the action for later or made no app call.

We read the 56 failures of the first pi run that had complete evidence. In 31 the result left out one detail the test requires, and in 27 of those the detail was in the preview. In 11 the agent used a different instance from the one the request names, or added facts the test excludes. In 3 it did not apply a standing rule the user had set. In 4 it made no call of the expected tool, twice because the test does not offer that tool. One had its evidence cut off by the 2,000-character limit, and 6 look like grading variation. The checklist row was built to address the first three groups and did not.

## Token use in the test phase

Nothing here was billed per token: the runs used a ChatGPT subscription. The dollar figures are each run's recorded token counts multiplied by the list prices in the leaderboard's own price snapshot of 2026-06-10 for GPT-5.6 Luna ($0.20 per million input tokens, $0.02 per million cached input tokens, $1.20 per million output tokens).

| Row | Model calls | Input tokens | Cached input tokens | Output tokens | At list prices |
| --- | ---: | ---: | ---: | ---: | ---: |
| Hermes, 40-memory preview | 2,245 | 15.8M | 36.0M | 0.70M | $4.71 |
| Hermes, ranked | 2,140 | 14.6M | 30.6M | 0.67M | $4.33 |
| Hermes, ranked, with guidance | 2,202 | 15.0M | 31.9M | 0.70M | $4.48 |
| pi agent loop, ranked | 1,865 | 8.3M | 13.1M | 0.41M | $2.43 |
| pi agent loop, ranked, second run | 1,833 | 8.2M | 12.4M | 0.41M | $2.38 |
| pi agent loop, ranked, checklist | 1,924, plus 600 for the checklist | 8.3M, plus 4.1M | 14.1M | 0.39M, plus 0.28M | $2.40, plus $1.16 |
| pi agent loop, 6-memory preview | 2,021 | 6.7M | 9.1M | 0.43M | $2.02 |

These cover the agent's calls while it answers the 600 tests, including attempts that were retried. They leave out the judge's calls and the loading of the history into Lobu. Lobu computed its embeddings on the runner itself, so that step has no token count, and its compute is not measured here. The 8-memory row is not priced because only 241 of its 600 traces were kept.

A Hermes call carries about twice the prompt of a pi call (21,000 to 23,000 tokens against about 11,000), which accounts for most of the difference between the two agents. The 6-memory preview made more calls than the 40-memory preview and still used fewer tokens.

For scale, the [official Hermes results](https://github.com/mem0ai/dolphinbench/tree/81cb6f8/results/hermes/gpt-5.6-luna) with the same agent model list a test agent cost for each persona. Summed over the three personas they are $3.23 for Mem0, $3.84 for Hindsight, $4.94 for Honcho, $7.38 for Supermemory and $8.05 for Hermes's built-in memory. Those were measured on the Azure route with a larger context, so they are a rough guide and not a like-for-like comparison. The official headline costs ($61 to $346) are mostly the replay of the history through the agent and the memory provider's own processing, which these runs do not have: the history was loaded into Lobu directly.

## Open items

- Better results for the agent's own follow-up searches. In 54 tests it searched, three times on average, and still acted without every source message.
- Lobu's own agent recalls 6 memories before a turn. The 6-memory row suggests that costs little when the agent can search, but it ran the benchmark plugin and not Lobu's own recall code.
- Three Morgan tests (085, 130 and 136) expect a tool that their runtime config does not offer, reported as [mem0ai/dolphinbench#17](https://github.com/mem0ai/dolphinbench/issues/17). They count as failures here.

## Reproduce

The harness is [mem0ai/dolphinbench](https://github.com/mem0ai/dolphinbench) at `81cb6f8` with [this patch](../integrations/upstream-patches/dolphinbench-lobu-hermes.patch), which adds the Lobu memory plugin for Hermes and the ChatGPT subscription route. [deploy/dolphinbench-hermes](../deploy/dolphinbench-hermes) sets up the runner.

The scripts that produced these rows are in [integrations/dolphinbench-agent-runs](../integrations/dolphinbench-agent-runs), as they ran. They use the runner's paths under `/data`.

- `seed.py` loads the three histories into Lobu, one scope per persona.
- `mkplan-wide.py`, `mkplan-ranked.py` and `mkplan-specifics.py` write the plan for each Hermes row, and `plans/` holds the plans that ran.
- `wide.py` runs one lane of a Hermes row with `plugin.py` as the memory plugin (`plugin-specifics.py` for the guidance row, `wide-first-run.py` for the first 40-memory run).
- `pi.py` runs one lane of the pi row. It starts `pi_turn_args.mjs` once per test (`pi_turn.mjs` for most of the first pi run).
- `rank_at_k.py` records where each source message ranks in one search, before and with the rarity-weighted rank.
- `pi-checklist.py` is `pi.py` with the checklist call added.
- `token_cost.py <run directory>` sums the token use recorded in a row's traces and prices it at the leaderboard's snapshot.
- `launch-hermes.sh` and `launch-pi.sh` start a lane, `supervise.sh` restarts a lane that stops on a rate limit, and `report.py` prints a row's summary.
- `scripts/summarize-dolphin-agent-runs.py <directory of run directories>` writes the verdict file from the lanes' `results.json`.
