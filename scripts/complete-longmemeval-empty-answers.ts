import { createHash } from "node:crypto";
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { createAnswerer } from "../harness/src/answerer.ts";
import type { BenchmarkReport, OpenAiCompatibleAnswererConfig } from "../harness/src/types.ts";
import { validateBenchmarkSuite } from "../harness/src/suite.ts";
import answererConfig from "../configs/answerers/deepseek-v4.1-flash.json";

const [source, output] = process.argv.slice(2);
if (!source || !output) {
  throw new Error("Usage: bun scripts/complete-longmemeval-empty-answers.ts <report.json> <sidecar.json>");
}

const suiteBytes = readFileSync(new URL("../suites/longmemeval-oracle.50.json", import.meta.url));
const suiteHash = createHash("sha256").update(suiteBytes).digest("hex");
const suite = validateBenchmarkSuite(JSON.parse(suiteBytes.toString("utf8")));
const prompts = new Map<string, string>(suite.scenarios.flatMap((scenario) =>
  scenario.questions.map((question) => [`${scenario.id}::${question.id}`, question.prompt] as const),
));
const sourceBytes = readFileSync(source);
const report: BenchmarkReport = JSON.parse(sourceBytes.toString("utf8"));
const answerer = createAnswerer({ ...answererConfig, type: "openai-compatible", answerWithoutMemory: true } satisfies OpenAiCompatibleAnswererConfig);
const [system] = report.systems;
const [trial] = system?.trials ?? [];
const questions = trial?.questions ?? [];
const caseKeys = questions.map((question) => `${question.scenarioId}::${question.questionId}`);

if (!answerer || report.failures?.length || report.suiteId !== suite.id || report.provenance?.suiteSha256 !== suiteHash ||
    report.config.answerer !== answerer.describe() || report.config.topK !== 8 || report.systems.length !== 1 ||
    system?.trials.length !== 1 || questions.length !== prompts.size || new Set(caseKeys).size !== prompts.size ||
    questions.some((question, index) => prompts.get(caseKeys[index]!) !== question.prompt)) {
  throw new Error("Expected one complete verified DeepSeek LongMemEval oracle report");
}

const answers: Record<string, { answer: string; promptTokens: number; completionTokens: number }> = {};
for (const [index, question] of questions.entries()) {
  if (question.answererPromptTokens > 0 && question.answererCompletionTokens > 0) continue;
  if (question.answererPromptTokens !== 0 || question.answererCompletionTokens !== 0 ||
      question.retrievedIds.length || question.answer !== "unknown" || question.citedIds.length) {
    throw new Error(`Missing recorded answer for ${caseKeys[index]}`);
  }
  const result = await answerer.answer(question.prompt, []);
  if (!result.usage?.promptTokens || !result.usage.completionTokens || result.citedIds.length || !result.answer.trim()) {
    throw new Error(`DeepSeek returned incomplete empty-context evidence for ${caseKeys[index]}`);
  }
  answers[caseKeys[index]!] = {
    answer: result.answer, promptTokens: result.usage.promptTokens, completionTokens: result.usage.completionTokens,
  };
}

const sidecar = { sourceSha256: createHash("sha256").update(sourceBytes).digest("hex"), model: answerer.describe(), answers };
writeFileSync(`${output}.tmp`, `${JSON.stringify(sidecar, null, 2)}\n`, { mode: 0o600 });
renameSync(`${output}.tmp`, output);
