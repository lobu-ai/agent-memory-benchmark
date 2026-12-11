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

The [case-by-case verdicts](dolphinbench-agent-runs.json) include each run's plan, the fingerprint of the memory plugin and server build it used, and per-test diagnostics.

Each step compared with the row above it, on the tests whose verdict changed (exact two-sided test):

| Change | Newly passed | Newly failed | p |
| --- | ---: | ---: | ---: |
| 8 to 40 memories in the preview | 87 | 45 | 0.0003 |
| Rarity-weighted keyword rank | 55 | 33 | 0.025 |
| Guidance to carry over specifics | 33 | 30 | 0.80 |
| pi agent loop in place of Hermes | 47 | 31 | 0.089 |

The guidance line had no measurable effect, so 491 and 494 read as two runs of the same setup. The pi result is one run and its gain over Hermes is not yet established.

## What changed in each row

**40-memory preview.** Before the agent's first turn, the memory plugin searches Lobu with the task text and shows the results. The first row shows up to 8 results. The others show up to 40 results, each cut to 2,000 characters, within a 32,000-character budget. The agent can also call `lobu_search` (20 results by default, 50 at most) and `lobu_read`.

**Rarity-weighted keyword rank.** Lobu's keyword score weighs each query word by how few stored items contain it, so the one name a question asks about outweighs its everyday words. This is in Lobu since [lobu#5436](https://github.com/lobu-ai/lobu/pull/5436). The runs used the same server image with that change applied to the server bundle.

**pi agent loop.** The agent loop is [pi-agent-core](https://www.npmjs.com/package/@mariozechner/pi-agent-core) 0.73.1, set up the way Lobu's own agent turns set it up, in place of Hermes. It sees only the mock app tools plus `lobu_search` and `lobu_read`, with the same memory plugin code, server, model, effort and judge. Twelve of its 600 tests come from a rerun that passes the app the arguments the model wrote: pi 0.73.1 turned an explicit `null` into an empty value, which the grader rejects as a mismatch between the app log and the transcript. That is fixed in Lobu by [lobu#5439](https://github.com/lobu-ai/lobu/pull/5439).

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

In the pi run, 480 tests had every source message in front of the agent before it acted and 88% of those passed. The other 120 passed 72% of the time: 82% of the 66 where the agent did not search, and 59% of the 54 where it searched and still did not surface every source message. Of its 90 failures, 56 had complete evidence, 22 came after a search that missed, and 12 came with no search. Most of the gain over Hermes comes from making the expected app action (594 against 570 to 576): Hermes sometimes scheduled the action for later or made no app call.

## Open items

- A second full pi run, to settle whether its gain over Hermes holds.
- Better results for the agent's own follow-up searches. In 54 tests it searched, three times on average, and still acted without every source message.
- A short brief written for the request on top of the raw evidence, for failures where the evidence was present and one specific was left out of the answer.
- The 40-memory preview is the benchmark plugin's setting. Lobu's own agent recalls fewer memories per turn.

## Reproduce

The harness is [mem0ai/dolphinbench](https://github.com/mem0ai/dolphinbench) at `81cb6f8` with [this patch](../integrations/upstream-patches/dolphinbench-lobu-hermes.patch), which adds the Lobu memory plugin for Hermes and the ChatGPT subscription route. [deploy/dolphinbench-hermes](../deploy/dolphinbench-hermes) sets up the runner.

The scripts that produced these rows are in [integrations/dolphinbench-agent-runs](../integrations/dolphinbench-agent-runs), as they ran. They use the runner's paths under `/data`.

- `seed.py` loads the three histories into Lobu, one scope per persona.
- `mkplan-wide.py`, `mkplan-ranked.py` and `mkplan-specifics.py` write the plan for each Hermes row, and `plans/` holds the plans that ran.
- `wide.py` runs one lane of a Hermes row with `plugin.py` as the memory plugin (`plugin-specifics.py` for the guidance row, `wide-first-run.py` for the first 40-memory run).
- `pi.py` runs one lane of the pi row. It starts `pi_turn_args.mjs` once per test (`pi_turn.mjs` for the first pi run).
- `rank_at_k.py` records where each source message ranks in one search, before and with the rarity-weighted rank.
- `launch-hermes.sh` and `launch-pi.sh` start a lane, `supervise.sh` restarts a lane that stops on a rate limit, and `report.py` prints a row's summary.
- `scripts/summarize-dolphin-agent-runs.py <directory of run directories>` writes the verdict file from the lanes' `results.json`.
