import { readFileSync } from "node:fs";

const REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/pilot-2026-12-03.md";
const REPRODUCE = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/upstream-benchmarks.md#budget-bounded-pilot-run-this-before-any-full-run";
const ANSWERER = "opencode-go/deepseek-v4.1-flash";
export const FEATURED_SUITE_ID = "dolphinbench-pilot-2026-12-03";
const PRODUCT_SUITE_ID = "longmemeval-oracle-shared-replay-15";
const REPLAY_REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/product-comparison-2026-12-04.md";

function system(id, label, correct, count, retrievalRecall = null) {
  if (!Number.isInteger(correct) || !Number.isInteger(count) ||
      count <= 0 || correct < 0 || correct > count) {
    throw new Error(`Invalid published pilot counts for ${id}`);
  }
  return {
    systemId: id,
    systemLabel: label,
    summary: {
      passedCount: correct,
      questionCount: count,
      answerAccuracy: correct / count,
      retrievalRecall,
    },
  };
}

export function loadPilotRuns() {
  const summary = JSON.parse(readFileSync(
    new URL("../docs/pilot-2026-12-03-summary.json", import.meta.url), "utf8",
  ));
  const replay = JSON.parse(readFileSync(
    new URL("../docs/product-comparison-2026-12-04.json", import.meta.url), "utf8",
  ));
  const shared = {
    generatedAt: "2026-12-03",
    generatedAtMs: Date.parse("2026-12-03"),
    answererModel: ANSWERER,
    reportUrl: REPORT,
    reproduceUrl: REPRODUCE,
    trials: 1,
  };
  const dolphin = summary.dolphinbench.arms;
  const web = summary.longmemeval_v2.domains.web;
  const dolphinSystems = {
    "fts": ["SQLite FTS5", "One-shot retrieval"],
    "lobu": ["Lobu", "One-shot retrieval"],
    "fts-tools": ["SQLite FTS5", "Local search tools"],
    "lobu-tools": ["Lobu", "Memory tools"],
    "device-sqlite": ["SQLite FTS5", "Search tools on paired Mac mini"],
  };
  const webLabels = { none: "No memory", fts: "SQLite FTS5", lobu: "Lobu events" };
  const remote = dolphin["remote-tools"];
  return [
    {
      suiteId: PRODUCT_SUITE_ID,
      suiteLabel: "LongMemEval comparison",
      generatedAt: replay.generatedAt,
      generatedAtMs: Date.parse(replay.generatedAt),
      answererModel: ANSWERER,
      judge: "normalized-exact",
      selfJudged: false,
      questionCount: 15,
      trials: 1,
      topK: 8,
      scope: "DeepSeek answered the same 15 questions about dates and time using saved retrievals from each product. "
        + "Scores use exact match after text normalization.",
      reportUrl: REPLAY_REPORT,
      reproduceUrl: REPLAY_REPORT + "#replay",
      systems: Object.entries({
        lobu: "Lobu", hindsight: "Hindsight", letta: "Letta", supermemory: "Supermemory",
      }).map(([id, label]) => {
        const row = replay.systems[id];
        if (row.questions !== 15 || row.modelResponses !== 15) {
          throw new Error(`Incomplete DeepSeek replay evidence for ${id}`);
        }
        return system(id, label, row.correct, row.questions, row.sourceRecall);
      }),
    },
    {
      ...shared,
      suiteId: FEATURED_SUITE_ID,
      suiteLabel: "DolphinBench pilot",
      judge: ANSWERER,
      selfJudged: true,
      questionCount: 40,
      fullQuestionCount: 600,
      scope: "40 sampled Morgan tests with raw history and a substitute judge. "
        + `The exploratory remote Postgres arm passed ${remote.passed}/${remote.tests_graded} before it was stopped to stay within budget.`,
      systems: Object.entries(dolphinSystems).map(([id, [label, method]]) => {
        const row = dolphin[id];
        if (row.tests_graded !== 40 || row.retrieval_tests !== 40) {
          throw new Error(`Incomplete DolphinBench pilot evidence for ${id}`);
        }
        return {
          ...system(id, label, row.passed, row.tests_graded, row.mean_source_recall_at_k),
          method,
        };
      }),
    },
    {
      ...shared,
      suiteId: "longmemeval-v2-web-pilot-2026-12-03",
      suiteLabel: "LongMemEval V2 web pilot",
      judge: "deterministic",
      selfJudged: false,
      topK: 8,
      questionCount: 100,
      scope: "100 web questions with deterministic grading. The identical SQLite repeat scored 34/100 with 13 changed verdicts.",
      systems: Object.entries(webLabels).map(([id, label]) => {
        const row = web[id];
        if (row.questions !== 100 || row.llm_graded !== 0) {
          throw new Error(`Incomplete deterministic LongMemEval V2 pilot evidence for ${id}`);
        }
        return system(id, label, row.correct, row.questions);
      }),
    },
  ];
}
