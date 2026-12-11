import { existsSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";

const REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/pilot-2026-12-03.md";
const REPRODUCE = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/upstream-benchmarks.md#budget-bounded-pilot-run-this-before-any-full-run";
const ANSWERER = "opencode-go/deepseek-v4.1-flash";
const SOL = "codex/gpt-6.2-sol";
const SOL_REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/sol-comparison-2026-12-04.md";
const EVIDENCE = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/";
export const FEATURED_SUITE_ID = "dolphinbench-pilot-2026-12-03";
export const DOLPHIN_FULL_SUITE_ID = "dolphinbench-raw-history-600";
const DOLPHIN_AGENT_SUITE_ID = "dolphinbench-agent-600";
const AGENT_REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/dolphinbench-agent-runs.md";
const PRODUCT_SUITE_ID = "longmemeval-oracle-shared-replay-15";
export const LIVE_PRODUCT_SUITE_ID = "longmemeval-oracle-live-50";
const REPLAY_REPORT = "https://github.com/lobu-ai/agent-memory-benchmark/blob/main/docs/product-comparison-2026-12-04.md";
const PRODUCTS = { lobu: "Lobu", hindsight: "Hindsight", letta: "Letta", supermemory: "Supermemory" };

function evidence(file) {
  return JSON.parse(readFileSync(new URL(`../docs/${file}`, import.meta.url), "utf8"));
}

function verifyVerdicts(verdicts, correct, count) {
  if (verdicts.length !== count || verdicts.some((value) => typeof value !== "boolean") ||
      verdicts.filter(Boolean).length !== correct) {
    throw new Error("Published Sol verdicts do not match their counts");
  }
}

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

export function loadFullDolphinRun() {
  const file = "dolphinbench-sol-full.json";
  if (!existsSync(new URL(`../docs/${file}`, import.meta.url))) return null;
  const result = evidence(file);
  const expectedRelease = "6da84edd86670a2c91476ac732bcaf07e4e7f210c3fee3aed225c54b104a82df";
  const history = { alex: 5011, morgan: 3400, riley: 5128 };
  const labels = {
    fts: ["SQLite FTS5", "benchmark-raw-fts-v1"],
    lobu: ["Lobu", "benchmark-lobu-events-v1"],
  };
  if (result.judge !== SOL || result.answerer !== ANSWERER || result.expectedCases !== 600) {
    throw new Error("Unexpected full DolphinBench run");
  }
  const caseIds = Object.keys(result.arms.fts.verdicts);
  const systems = Object.entries(labels).map(([id, [label, adapter]]) => {
    const row = result.arms[id];
    const verdicts = caseIds.map((caseId) => row.verdicts[caseId]);
    // A test the agent never completed (three failed attempts) counts as failed.
    const failures = row.agentFailures ?? [];
    if (row.answered + failures.length !== 600 || failures.some((caseId) => row.verdicts[caseId] !== false) ||
        row.releaseSha256 !== expectedRelease ||
        row.adapter !== adapter || row.topK !== 8 || Object.keys(row.verdicts).length !== 600 ||
        Object.keys(row.historiesByPersona).length !== 3 ||
        Object.entries(history).some(([persona, count]) => row.historiesByPersona[persona] !== count)) {
      throw new Error(`Incomplete or mismatched DolphinBench evidence for ${id}`);
    }
    verifyVerdicts(verdicts, row.passed, 600);
    return {
      ...system(id, label, row.passed, 600),
      method: "One-shot retrieval",
      version: row.runtimeVersion?.match(/@([^@]+)$/)?.[1] ?? null,
      verdicts,
    };
  });
  const failures = Object.entries(labels).flatMap(([id, [label]]) =>
    (result.arms[id].agentFailures ?? []).map((caseId) => `${label} ${caseId}`));
  const failureNote = failures.length
    ? ` Tests where the agent timed out on all three attempts count as failed: ${failures.join(", ")}.`
    : "";
  return {
    suiteId: DOLPHIN_FULL_SUITE_ID,
    suiteLabel: "DolphinBench one-search replay",
    answererModel: ANSWERER,
    judge: SOL,
    selfJudged: false,
    questionCount: 600,
    fullQuestionCount: 600,
    generatedAt: result.created,
    generatedAtMs: Date.parse(result.created),
    trials: 1,
    topK: 8,
    scope: "All 600 tests across Morgan, Alex, and Riley, answered from one search with no agent loop: each system searched the same 13,539 raw history events once and the answering model saw the top 8 results. Lobu's row predates its rarity-weighted keyword rank, which the DolphinBench agent runs include. ChatGPT Sol applies the upstream rubrics as a substitute judge." + failureNote,
    reportUrl: SOL_REPORT + "#dolphinbench",
    reproduceUrl: SOL_REPORT + "#reproduce",
    verdictsUrl: EVIDENCE + file,
    caseIds,
    systems,
  };
}

export function loadAgentDolphinRun() {
  const file = "dolphinbench-agent-runs.json";
  if (!existsSync(new URL(`../docs/${file}`, import.meta.url))) return null;
  const result = evidence(file);
  const caseIds = result.caseIds;
  if (result.expectedCases !== 600 || caseIds.length !== 600 || result.memory !== "Lobu") {
    throw new Error("Unexpected DolphinBench agent runs");
  }
  const systems = Object.entries(result.arms).map(([id, row]) => {
    if (Object.keys(row.verdicts).length !== 600) {
      throw new Error(`Incomplete DolphinBench agent evidence for ${id}`);
    }
    const verdicts = caseIds.map((caseId) => row.verdicts[caseId]);
    verifyVerdicts(verdicts, row.passed, 600);
    return { ...system(id, "Lobu", row.passed, 600), method: `${row.agent} · ${row.setup}`, verdicts };
  });
  return {
    suiteId: DOLPHIN_AGENT_SUITE_ID,
    suiteLabel: "DolphinBench agent runs",
    answererModel: result.actor,
    judge: result.judge,
    selfJudged: false,
    questionCount: 600,
    fullQuestionCount: 600,
    generatedAt: result.created,
    generatedAtMs: Date.parse(result.created),
    trials: 1,
    scope: "All 600 tests with an agent that acts in the mock apps and Lobu as its memory over the same 13,539 history events. Each row changes the agent or how much memory it is shown. "
      + "Self-run, not an official DolphinBench result. The agent is GPT-5.6 Luna on a ChatGPT subscription (Codex backend, 272,000-token context), not the Azure route used for the published leaderboard, "
      + "and ChatGPT GPT-5.6 Sol applies the upstream rubrics as a substitute judge. The memory setup was tuned on the same public 600 tests it is scored on. Each row is a single run.",
    reportUrl: AGENT_REPORT,
    reproduceUrl: AGENT_REPORT + "#reproduce",
    verdictsUrl: EVIDENCE + file,
    caseIds,
    systems,
  };
}

export function loadLiveProductRun() {
  const file = "longmemeval-sol-live-50.json";
  if (!existsSync(new URL(`../docs/${file}`, import.meta.url))) return null;
  const result = evidence(file);
  const suiteBytes = readFileSync(new URL("../suites/longmemeval-oracle.50.json", import.meta.url));
  const suite = JSON.parse(suiteBytes);
  const questions = suite.scenarios.flatMap(({ id, questions }) => questions.map(({ id: questionId }) => `${id}::${questionId}`));
  if (result.suite !== suite.id || result.suiteSha256 !== createHash("sha256").update(suiteBytes).digest("hex") ||
      result.judge !== SOL || result.answerer !== ANSWERER || questions.length !== 50 ||
      JSON.stringify(result.questionKeys) !== JSON.stringify(questions) ||
      Object.keys(result.systems).length !== 4 || Object.keys(result.sources).length !== 4) {
    throw new Error("Incomplete or mismatched live LongMemEval evidence");
  }
  const systems = Object.entries(PRODUCTS).map(([id, label]) => {
    const row = result.systems[id];
    const source = result.sources[id];
    if (row?.questions !== questions.length || !Number.isFinite(row.sourceRecall) || row.sourceRecall < 0 || row.sourceRecall > 1 ||
        !/^[0-9a-f]{64}$/.test(source?.reportSha256) || !/^[0-9a-f]{40}$/.test(source?.harnessRevision) || !source?.version) {
      throw new Error(`Incomplete live evidence for ${id}`);
    }
    verifyVerdicts(row.verdicts, row.correct, row.questions);
    return { ...system(id, label, row.correct, row.questions, row.sourceRecall), version: source.version, verdicts: row.verdicts };
  });
  return {
    suiteId: LIVE_PRODUCT_SUITE_ID,
    suiteLabel: "LongMemEval oracle (50 questions)",
    answererModel: ANSWERER,
    judge: SOL,
    selfJudged: false,
    questionCount: questions.length,
    generatedAt: result.created,
    generatedAtMs: Date.parse(result.created),
    trials: 1,
    topK: 8,
    scope: "Four self-hosted products freshly ingested the oracle histories for the same 50 temporal questions. DeepSeek answered from up to eight retrieved items per question. ChatGPT Sol graded the answers without product names.",
    reportUrl: SOL_REPORT + "#longmemeval-oracle-50",
    reproduceUrl: SOL_REPORT + "#reproduce",
    verdictsUrl: EVIDENCE + file,
    caseIds: questions.map((key) => key.split("::")[1]),
    systems,
  };
}

export function loadPilotRuns() {
  const summary = evidence("pilot-2026-12-03-summary.json");
  const replay = evidence("product-comparison-2026-12-04.json");
  const dolphinFile = "dolphinbench-sol-pilot-2026-12-04.json";
  const replayFile = "longmemeval-sol-replay-2026-12-04.json";
  const dolphinSol = evidence(dolphinFile);
  const replaySol = evidence(replayFile);
  if (dolphinSol.judge !== SOL || replaySol.judge !== SOL ||
      dolphinSol.answerer !== ANSWERER || replaySol.answerer !== ANSWERER ||
      replaySol.suite !== replay.suite || replaySol.sourceSha256 !== replay.reportSha256 ||
      JSON.stringify(replaySol.questionKeys) !== JSON.stringify(replay.questionKeys)) {
    throw new Error("Sol evidence does not match the published DeepSeek runs");
  }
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
  const product = {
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
      systems: Object.entries(PRODUCTS).map(([id, label]) => {
        const row = replay.systems[id];
        if (row.questions !== 15 || row.modelResponses !== 15) {
          throw new Error(`Incomplete DeepSeek replay evidence for ${id}`);
        }
        return system(id, label, row.correct, row.questions, row.sourceRecall);
      }),
  };
  const dolphinCaseIds = Object.keys(dolphinSol.arms.fts.verdicts);
  if (dolphinSol.expectedCases !== 40 || dolphinCaseIds.length !== 40) {
    throw new Error("DolphinBench Sol pilot needs 40 matched cases");
  }
  return [
    product,
    {
      ...product,
      generatedAt: replaySol.created,
      generatedAtMs: Date.parse(replaySol.created),
      judge: SOL,
      scope: "DeepSeek answered 15 temporal questions using saved retrievals from each product. ChatGPT Sol graded the answers without seeing product names.",
      reportUrl: SOL_REPORT + "#longmemeval",
      reproduceUrl: SOL_REPORT + "#reproduce",
      verdictsUrl: EVIDENCE + replayFile,
      caseIds: replay.questionKeys.map((key) => key.split("::")[1]),
      systems: product.systems.map(({ systemId: id, systemLabel: label, summary }) => {
        const row = replaySol.systems[id];
        if (row.questions !== product.questionCount) {
          throw new Error(`Incomplete LongMemEval Sol grades for ${id}`);
        }
        verifyVerdicts(row.verdicts, row.correct, row.questions);
        return { ...system(id, label, row.correct, row.questions, summary.retrievalRecall), verdicts: row.verdicts };
      }),
    },
    {
      ...shared,
      suiteId: FEATURED_SUITE_ID,
      suiteLabel: "DolphinBench pilot",
      generatedAt: dolphinSol.created,
      generatedAtMs: Date.parse(dolphinSol.created),
      judge: SOL,
      selfJudged: false,
      questionCount: 40,
      fullQuestionCount: 600,
      scope: "40 matched tests from the Morgan persona with raw history. ChatGPT Sol applies the DolphinBench rubrics as a substitute judge.",
      reportUrl: SOL_REPORT + "#dolphinbench",
      reproduceUrl: SOL_REPORT + "#reproduce",
      verdictsUrl: EVIDENCE + dolphinFile,
      caseIds: dolphinCaseIds,
      systems: Object.entries(dolphinSol.arms).map(([id, row]) => {
        const [label, method] = dolphinSystems[id];
        const verdicts = dolphinCaseIds.map((caseId) => row.verdicts[caseId]);
        if (row.answered !== 40 || Object.keys(row.verdicts).length !== 40 ||
            row.releaseSha256 !== dolphinSol.arms.fts.releaseSha256 || dolphin[id].retrieval_tests !== 40) {
          throw new Error(`Incomplete DolphinBench Sol grades for ${id}`);
        }
        verifyVerdicts(verdicts, row.passed, row.answered);
        return { ...system(id, label, row.passed, row.answered, dolphin[id].mean_source_recall_at_k), method, verdicts };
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
