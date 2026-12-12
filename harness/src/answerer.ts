import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";
import type {
  AnswererConfig,
  AnswerResult,
  OpenAiCompatibleAnswererConfig,
  RetrievedMemory,
} from "./types";

interface BenchmarkAnswerer {
  describe(): string;
  answer(
    question: string,
    items: RetrievedMemory[],
    contextPrefix?: string
  ): Promise<AnswerResult>;
}

function stripCodeFences(value: string): string {
  return value
    .replace(/^```(?:json)?\s*/i, "")
    .replace(/\s*```$/i, "")
    .trim();
}

export function buildContextText(
  items: RetrievedMemory[],
  contextPrefix?: string
): string {
  const sections: string[] = [];

  if (contextPrefix?.trim()) {
    sections.push(
      `Supplemental context (non-citable background):\n${contextPrefix.trim()}`
    );
  }

  const itemContexts = items
    .map(
      (item, index) =>
        `[${index + 1}] benchmark_id=${item.id}\n${item.text}${item.metadata ? `\nmetadata=${JSON.stringify(item.metadata)}` : ""}`
    )
    .join("\n\n");

  if (itemContexts) sections.push(itemContexts);
  return sections.join("\n\n");
}

export function estimateApproxTokens(text: string): number {
  const trimmed = text.trim();
  if (!trimmed) return 0;
  return Math.ceil(trimmed.length / 4);
}

function buildPrompt(
  question: string,
  items: RetrievedMemory[],
  contextPrefix?: string
): string {
  const contexts = buildContextText(items, contextPrefix);

  return [
    "You answer benchmark questions using only the provided contexts.",
    "Many questions require temporal reasoning over session dates, relative time expressions, event ordering, and simple arithmetic.",
    "Use the session dates/times and evidence text to infer chronology when needed.",
    "If two or more contexts give DIFFERENT values for the same fact about the same subject (an amount, location, status, count, or preference that changed over time), treat the value from the MOST RECENT session date as the current, correct answer — unless the question explicitly asks for an earlier, original, or prior value.",
    "If the question asks which of several options happened first, last, earlier, later, or most recently, answer with exactly one option text from the question.",
    "If the question asks for a time, date, duration, or count and it can be inferred from the contexts, infer it and answer concisely.",
    'For "when" questions, your answer MUST be an absolute date written in day-month-year form as it appears in the evidence (e.g. "20 May 2023", "June 2023", "2022"). Never return relative phrases like "last year", "last week", "this month", "next month", "a while ago", or "last Friday" — always resolve them against the Session date index first.',
    'Do not answer "unknown" if the answer can be directly inferred from the contexts.',
    "Supplemental context may appear before the itemized benchmark entries. Use it as background only; only cite benchmark_id entries.",
    "Return strict JSON with keys: answer (string), cited_ids (array of benchmark_id strings).",
    "Only cite the minimum benchmark_ids that directly support the answer.",
    'If the answer is unknown from the contexts, return {"answer":"unknown","cited_ids":[]}.',
    "",
    `Question: ${question}`,
    "",
    "Contexts:",
    contexts || "(none)",
  ].join("\n");
}

function normalize(value: string): string {
  return value.toLowerCase().replace(/\s+/g, " ").trim();
}

function escapeRegex(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function normalizeAnswer(value: string): string {
  return value.replace(/\s+/g, " ").replace(/\s+\./g, ".").trim();
}

function findProperNouns(value: string): string[] {
  return (
    value.match(/\b[A-Z][A-Za-z0-9]+(?:\s+[A-Z][A-Za-z0-9]+){0,3}\b/g) ?? []
  );
}

function findMentionedPhrase(
  question: string,
  phrases: string[]
): string | null {
  const normalizedQuestion = normalize(question);
  const sorted = [...phrases].sort((a, b) => b.length - a.length);
  for (const phrase of sorted) {
    if (normalizedQuestion.includes(normalize(phrase))) return phrase;
  }
  return null;
}

function sentenceResult(item: RetrievedMemory): AnswerResult {
  return { answer: item.text, citedIds: [item.id] };
}

function pickByRegex(
  items: RetrievedMemory[],
  regex: RegExp,
  transform?: (match: RegExpMatchArray) => string
): AnswerResult | null {
  for (const item of items) {
    const match = item.text.match(regex);
    if (!match) continue;
    return {
      answer: normalizeAnswer(
        transform ? transform(match) : (match[1] ?? "unknown")
      ),
      citedIds: [item.id],
    };
  }
  return null;
}

function pickSentenceForQuestion(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const phrases = findProperNouns(question);
  const mentioned = findMentionedPhrase(question, phrases);
  if (mentioned) {
    const matchingItem = items.find((item) =>
      normalize(item.text).includes(normalize(mentioned))
    );
    if (matchingItem) return sentenceResult(matchingItem);
  }
  return items[0] ? sentenceResult(items[0]) : null;
}

function answerPreference(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  const asksForPerson = q.startsWith("who") || q.startsWith("which person");
  if (asksForPerson) {
    return pickByRegex(
      items,
      /^([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)*)\s+prefers\s+/i,
      (m) => m[1]!.trim()
    );
  }

  return pickByRegex(items, /prefers\s+([A-Za-z][A-Za-z\s-]+)\.?$/i, (m) =>
    m[1]!.trim()
  );
}

function answerEmployment(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  const employmentFacts = items
    .map((item) => {
      const match = item.text.match(
        /^(.*?)\s+(?:now\s+)?works?\s+at\s+(.*?)\.?$/i
      );
      return match
        ? {
            item,
            person: normalizeAnswer(match[1]!.trim()),
            company: normalizeAnswer(match[2]!.trim()),
          }
        : null;
    })
    .filter(
      (
        value
      ): value is { item: RetrievedMemory; person: string; company: string } =>
        value !== null
    );

  const mentionedCompany = findMentionedPhrase(
    question,
    employmentFacts.map((fact) => fact.company)
  );

  if (q.startsWith("who")) {
    const fact = mentionedCompany
      ? employmentFacts.find(
          (entry) => normalize(entry.company) === normalize(mentionedCompany)
        )
      : employmentFacts[0];
    return fact ? { answer: fact.person, citedIds: [fact.item.id] } : null;
  }

  const mentionedPerson = findMentionedPhrase(
    question,
    employmentFacts.map((fact) => fact.person)
  );

  if (mentionedPerson) {
    const fact = employmentFacts.find(
      (entry) => normalize(entry.person) === normalize(mentionedPerson)
    );
    return fact ? { answer: fact.company, citedIds: [fact.item.id] } : null;
  }

  const firstFact = employmentFacts[0];
  return firstFact
    ? { answer: firstFact.company, citedIds: [firstFact.item.id] }
    : null;
}

function answerBudget(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  const wantsOriginal =
    q.includes("original") || q.includes("initial") || q.includes("before");
  const wantsLatest =
    q.includes("latest") ||
    q.includes("current") ||
    q.includes("after") ||
    q.includes("revision");
  const mentionedEntity = findMentionedPhrase(
    question,
    findProperNouns(question)
  );

  const entityScopedItems = mentionedEntity
    ? items.filter((item) =>
        normalize(item.text).includes(normalize(mentionedEntity))
      )
    : items;

  const preferredItems = entityScopedItems.filter((item) => {
    const text = normalize(item.text);
    if (wantsOriginal)
      return !text.includes("revised") && !text.includes("later");
    if (wantsLatest) return text.includes("revised") || text.includes("later");
    return true;
  });

  const candidateItems =
    preferredItems.length > 0
      ? preferredItems
      : entityScopedItems.length > 0
        ? entityScopedItems
        : items;

  return pickByRegex(candidateItems, /(\$?\d[\d,]*)/i, (m) =>
    m[1]!.replace(/,/g, "")
  );
}

function answerBudgetChange(items: RetrievedMemory[]): AnswerResult | null {
  return (
    pickByRegex(items, /(launch\s+was\s+[^.]+)\.?$/i, (m) => m[1]!.trim()) ??
    pickByRegex(items, /([^.]*(?:delayed|changed)[^.]+)\.?$/i, (m) =>
      m[1]!.trim()
    )
  );
}

function answerDecision(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  if (
    q.startsWith("which project") ||
    q.startsWith("what project") ||
    q.startsWith("who")
  ) {
    return pickByRegex(
      items,
      /(Project\s+[A-Z][A-Za-z0-9]+).*decided\s+to\s+/i,
      (m) => m[1]!.trim()
    );
  }

  return pickByRegex(items, /decided\s+to\s+([^.]*)\.?$/i, (m) => m[1]!.trim());
}

function answerLead(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  const role = q.includes("support lead")
    ? "support lead"
    : q.includes("product lead")
      ? "product lead"
      : null;
  const asksForPerson = q.startsWith("who") || q.startsWith("which");

  if (asksForPerson && role) {
    return pickByRegex(
      items,
      new RegExp(
        `^([A-Z][A-Za-z]+(?:\\s+[A-Z][A-Za-z]+)*)\\s+is\\s+(?:now\\s+)?the\\s+${escapeRegex(role)}\\.?$`,
        "i"
      ),
      (m) => m[1]!.trim()
    );
  }

  const mentionedPerson = findMentionedPhrase(
    question,
    findProperNouns(question)
  );
  if (mentionedPerson) {
    return pickByRegex(
      items,
      new RegExp(
        `^${escapeRegex(mentionedPerson)}\\s+is\\s+(?:now\\s+)?the\\s+([^.]*)\\.?$`,
        "i"
      ),
      (m) => m[1]!.trim()
    );
  }

  return null;
}

function answerBased(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  const asksForPerson = q.startsWith("who") || q.startsWith("which");

  if (asksForPerson) {
    const mentionedLocation = findMentionedPhrase(
      question,
      items
        .map(
          (item) =>
            item.text.match(/based\s+in\s+([A-Z][A-Za-z0-9\s.-]+)\.?$/i)?.[1]
        )
        .filter((value): value is string => Boolean(value))
    );

    if (mentionedLocation) {
      return pickByRegex(
        items,
        new RegExp(
          `^([A-Z][A-Za-z]+(?:\\s+[A-Z][A-Za-z]+)*)\\s+is\\s+based\\s+in\\s+${escapeRegex(mentionedLocation)}\\.?$`,
          "i"
        ),
        (m) => m[1]!.trim()
      );
    }
  }

  const mentionedPerson = findMentionedPhrase(
    question,
    findProperNouns(question)
  );
  if (mentionedPerson) {
    return pickByRegex(
      items,
      new RegExp(
        `^${escapeRegex(mentionedPerson)}\\s+is\\s+based\\s+in\\s+([A-Z][A-Za-z0-9\\s.-]+)\\.?$`,
        "i"
      ),
      (m) => m[1]!.trim()
    );
  }

  return null;
}

function answerManages(items: RetrievedMemory[]): AnswerResult | null {
  return pickByRegex(
    items,
    /^([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)*)\s+manages\s+/i,
    (m) => m[1]!.trim()
  );
}

function answerOwnership(
  question: string,
  items: RetrievedMemory[]
): AnswerResult | null {
  const q = normalize(question);
  if (!q.includes("team")) return null;

  const partRelations = items
    .map((item) => {
      const match = item.text.match(/^(.*?)\s+is\s+part\s+of\s+(.*?)\.?$/i);
      return match
        ? {
            item,
            feature: normalizeAnswer(match[1]!.trim()),
            product: normalizeAnswer(match[2]!.trim()),
          }
        : null;
    })
    .filter(
      (
        value
      ): value is { item: RetrievedMemory; feature: string; product: string } =>
        value !== null
    );

  const ownerRelations = items
    .map((item) => {
      const match = item.text.match(/^(.*?)\s+owns\s+(.*?)\.?$/i);
      return match
        ? {
            item,
            team: normalizeAnswer(match[1]!.trim()),
            product: normalizeAnswer(match[2]!.trim()),
          }
        : null;
    })
    .filter(
      (
        value
      ): value is { item: RetrievedMemory; team: string; product: string } =>
        value !== null
    );

  const part = partRelations.find((relation) =>
    normalize(question).includes(normalize(relation.feature))
  );
  if (!part) return null;

  const owner = ownerRelations.find(
    (relation) => normalize(relation.product) === normalize(part.product)
  );
  if (!owner) return null;

  return {
    answer: owner.team,
    citedIds: [...new Set([part.item.id, owner.item.id])],
  };
}

class ExtractiveAnswerer implements BenchmarkAnswerer {
  describe(): string {
    return "deterministic-extractive";
  }

  async answer(
    question: string,
    items: RetrievedMemory[],
    _contextPrefix?: string
  ): Promise<AnswerResult> {
    const q = normalize(question);
    if (items.length === 0) return { answer: "unknown", citedIds: [] };

    if (q.includes("prefer") || q.includes("drink") || q.includes("beverage")) {
      return (
        answerPreference(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("work") || q.includes("employ")) {
      return (
        answerEmployment(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (
      (q.includes("team") && q.includes("own")) ||
      q.includes("owned by which team")
    ) {
      return (
        answerOwnership(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (
      q.includes("budget") &&
      (q.includes("change") || q.includes("changed") || q.includes("happened"))
    ) {
      return (
        answerBudgetChange(items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("budget")) {
      return (
        answerBudget(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("decid")) {
      return (
        answerDecision(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("lead")) {
      return (
        answerLead(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("based")) {
      return (
        answerBased(question, items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    if (q.includes("manages") || q.includes("manage")) {
      return (
        answerManages(items) ??
        pickSentenceForQuestion(question, items) ?? {
          answer: "unknown",
          citedIds: [],
        }
      );
    }

    return (
      pickSentenceForQuestion(question, items) ?? {
        answer: "unknown",
        citedIds: [],
      }
    );
  }
}

// Global cap on concurrent answerer requests across ALL systems running in
// parallel. The shared answerer (e.g. z.ai glm-5.1) rate-limits aggressively;
// without this, N systems x parallel questions burst past the provider's RPM
// and every system dies with 429 (observed with a 5-way run). Tunable via
// ANSWERER_MAX_CONCURRENCY (default 3).
const ANSWERER_MAX_CONCURRENCY = Math.max(
  1,
  Number.parseInt(process.env.ANSWERER_MAX_CONCURRENCY ?? "3", 10) || 3
);
let answererActive = 0;
const answererWaiters: Array<() => void> = [];
async function acquireAnswererSlot(): Promise<() => void> {
  if (answererActive >= ANSWERER_MAX_CONCURRENCY) {
    await new Promise<void>((resolve) => answererWaiters.push(resolve));
  }
  answererActive += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    answererActive -= 1;
    const next = answererWaiters.shift();
    if (next) next();
  };
}

// Attempts per question before an empty or malformed reply is recorded as unknown.
const EMPTY_ANSWER_ATTEMPTS = 3;

type CompletionResponse = {
  choices?: Array<{
    finish_reason?: string;
    message?: { content?: string; reasoning_content?: string };
  }>;
  usage?: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
  };
};

class OpenAiCompatibleAnswerer implements BenchmarkAnswerer {
  // Public-safe fields are stored separately from the apiKeyEnv name so
  // CodeQL doesn't taint the description via class-wide field access on
  // an object that also exposes the secret env name.
  private readonly model: string;
  private readonly baseUrl: string;
  private readonly temperature: number;
  private readonly maxTokens: number;
  private readonly description: string;
  private readonly usesOpenCodeGo: boolean;
  private readonly answerWithoutMemory: boolean;
  // Both the env var name and value are read through closures so they
  // never appear as class fields, which CodeQL otherwise flags as
  // sensitive even when only the name (not the value) is stored.
  private readonly readApiKey: () => string | undefined;
  private readonly missingKeyError: () => Error;

  constructor(config: OpenAiCompatibleAnswererConfig) {
    this.model = config.model;
    this.baseUrl = (config.baseUrl ?? "https://api.openai.com/v1").replace(
      /\/+$/,
      ""
    );
    this.temperature = config.temperature ?? 0;
    this.maxTokens = config.maxTokens ?? 300;
    this.description = `${this.model} via ${this.baseUrl}`;
    this.usesOpenCodeGo = this.baseUrl.startsWith("https://opencode.ai/inference/go/");
    this.answerWithoutMemory = config.answerWithoutMemory === true;
    const envVar = config.apiKeyEnv;
    this.readApiKey = () => process.env[envVar];
    this.missingKeyError = () =>
      new Error(`Missing answerer API key env '${envVar}'`);
  }

  describe(): string {
    return this.description;
  }

  private async sleep(ms: number): Promise<void> {
    await new Promise((resolve) => setTimeout(resolve, ms));
  }

  private shouldRetryStatus(status: number): boolean {
    return status === 408 || status === 409 || status === 429 || status >= 500;
  }

  private async requestCompletion(args: {
    apiKey: string;
    question: string;
    items: RetrievedMemory[];
    contextPrefix?: string;
    maxTokens: number;
    sessionId?: string;
  }): Promise<CompletionResponse> {
    const isZai = /api\.z\.ai/i.test(this.baseUrl);
    const maxAttempts = 6;
    const release = await acquireAnswererSlot();

    try {
      for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
        try {
          const response = await fetch(`${this.baseUrl}/chat/completions`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${args.apiKey}`,
              ...(args.sessionId ? {
                "User-Agent": "agent-memory-benchmark/0.1",
                "x-opencode-session": args.sessionId,
              } : {}),
            },
            body: JSON.stringify({
              model: this.model,
              temperature: this.temperature,
              max_tokens: args.maxTokens,
              response_format: { type: "json_object" },
              ...(isZai ? { thinking: { type: "disabled" } } : {}),
              messages: [
                { role: "system", content: "Return only valid JSON." },
                {
                  role: "user",
                  content: buildPrompt(
                    args.question,
                    args.items,
                    args.contextPrefix
                  ),
                },
              ],
            }),
          });

          if (!response.ok) {
            const text = await response.text();
            if (
              attempt < maxAttempts &&
              this.shouldRetryStatus(response.status)
            ) {
              await this.sleep(
                this.backoffMs(attempt, response.headers.get("retry-after"))
              );
              continue;
            }
            throw new Error(
              `Answerer request failed: ${response.status} ${response.statusText} ${text}`
            );
          }

          return (await response.json()) as CompletionResponse;
        } catch (error) {
          if (attempt >= maxAttempts) throw error;
          await this.sleep(this.backoffMs(attempt, null));
        }
      }

      throw new Error("Answerer request failed after retries");
    } finally {
      release();
    }
  }

  private backoffMs(attempt: number, retryAfter: string | null): number {
    const headerMs = retryAfter ? Number.parseFloat(retryAfter) * 1000 : NaN;
    const base = Number.isFinite(headerMs)
      ? headerMs
      : 750 * 2 ** (attempt - 1);
    // +/-30% jitter so parallel systems don't retry in lockstep.
    const jitter = base * (0.7 + Math.random() * 0.6);
    return Math.min(jitter, 30_000);
  }

  async answer(
    question: string,
    items: RetrievedMemory[],
    contextPrefix?: string
  ): Promise<AnswerResult> {
    if (items.length === 0 && !this.answerWithoutMemory) {
      return { answer: "unknown", citedIds: [] };
    }

    const apiKey = this.readApiKey();
    if (!apiKey) {
      throw this.missingKeyError();
    }

    const sessionId = this.usesOpenCodeGo ? randomUUID() : undefined;
    const usage = { promptTokens: 0, completionTokens: 0, totalTokens: 0 };
    let sawUsage = false;
    let json: CompletionResponse = {};
    let failure = "empty_content";
    // A reasoning model sometimes spends the whole budget thinking and returns
    // no content, or returns malformed JSON. Ask again; if every attempt fails,
    // record an unknown answer for this question instead of aborting the run.
    for (let attempt = 1; attempt <= EMPTY_ANSWER_ATTEMPTS; attempt += 1) {
      json = await this.requestCompletion({
        apiKey,
        question,
        items,
        contextPrefix,
        maxTokens: attempt === 1 ? this.maxTokens : Math.max(this.maxTokens, 800),
        sessionId,
      });
      if (json.usage) {
        sawUsage = true;
        usage.promptTokens += json.usage.prompt_tokens ?? 0;
        usage.completionTokens += json.usage.completion_tokens ?? 0;
        usage.totalTokens +=
          json.usage.total_tokens ??
          (json.usage.prompt_tokens ?? 0) + (json.usage.completion_tokens ?? 0);
      }
      const content = json.choices?.[0]?.message?.content?.trim();
      if (!content) {
        failure = "empty_content";
        continue;
      }
      let parsed: { answer?: unknown; cited_ids?: unknown };
      try {
        parsed = JSON.parse(stripCodeFences(content));
      } catch {
        failure = "invalid_json";
        continue;
      }
      return {
        answer: typeof parsed.answer === "string" ? parsed.answer : "unknown",
        citedIds: Array.isArray(parsed.cited_ids)
          ? parsed.cited_ids.filter(
              (value): value is string => typeof value === "string"
            )
          : [],
        usage: sawUsage ? usage : undefined,
        raw: json,
        ...(attempt > 1 ? { provenance: { answererAttempts: attempt } } : {}),
      };
    }

    return {
      answer: "unknown",
      citedIds: [],
      usage: sawUsage ? usage : undefined,
      raw: json,
      provenance: {
        answererAttempts: EMPTY_ANSWER_ATTEMPTS,
        answererFailure: failure,
        finishReason: json.choices?.[0]?.finish_reason ?? null,
      },
    };
  }
}

class ClaudeCliAnswerer implements BenchmarkAnswerer {
  constructor(private readonly config: Extract<AnswererConfig, { type: "claude-cli" }>) {}

  describe(): string { return `${this.config.model} via claude CLI (tools disabled)`; }

  async answer(question: string, items: RetrievedMemory[], contextPrefix?: string): Promise<AnswerResult> {
    // A fresh no-tools process is only the shared reader, never the system under test.
    const child = spawn("claude", ["-p", "--model", this.config.model,
      "--output-format", "json", "--safe-mode", "--tools", "",
      "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
      "--disable-slash-commands", "--no-session-persistence",
      "--system-prompt", "Answer using only the supplied evidence. Return strict JSON. Keep the answer to the requested name, reference, value, or recommendation, without an explanatory preamble."],
      { stdio: ["pipe", "pipe", "pipe"] });
    const output = await new Promise<string>((resolve, reject) => {
      let stdout = "";
      const timer = setTimeout(() => { child.kill("SIGKILL"); reject(new Error("Claude reader timed out")); }, this.config.timeoutMs ?? 120_000);
      child.stdout.on("data", chunk => { stdout += chunk; if (stdout.length > 1_000_000) { child.kill("SIGKILL"); } });
      child.stderr.resume();
      child.on("error", error => { clearTimeout(timer); reject(error); });
      child.on("close", code => { clearTimeout(timer); code === 0 ? resolve(stdout) : reject(new Error(`Claude reader exited with code ${code}`)); });
      child.stdin.on("error", error => { clearTimeout(timer); reject(error); });
      child.stdin.end(buildPrompt(question, items, contextPrefix));
    });
    const result = JSON.parse(output);
    if (result.is_error || typeof result.result !== "string") throw new Error(`Claude reader failed: ${String(result.result ?? result.subtype ?? "invalid envelope").slice(0, 300)}`);
    const parsed = JSON.parse(stripCodeFences(result.result));
    if (typeof parsed.answer !== "string" || !Array.isArray(parsed.cited_ids) || !parsed.cited_ids.every((id: unknown) => typeof id === "string")) {
      throw new Error("Claude reader returned an invalid answer envelope");
    }
    const inputTokens = result.usage?.input_tokens;
    const outputTokens = result.usage?.output_tokens;
    return { answer: parsed.answer, citedIds: parsed.cited_ids,
      usage: typeof inputTokens === "number" && typeof outputTokens === "number" ? {
        promptTokens: inputTokens + (result.usage.cache_read_input_tokens ?? 0) + (result.usage.cache_creation_input_tokens ?? 0),
        completionTokens: outputTokens,
        totalTokens: inputTokens + outputTokens + (result.usage.cache_read_input_tokens ?? 0) + (result.usage.cache_creation_input_tokens ?? 0),
      } : undefined };
  }
}

class OpenCodeCliAnswerer implements BenchmarkAnswerer {
  constructor(private readonly config: Extract<AnswererConfig, { type: "opencode-cli" }>) {}
  describe(): string { return `${this.config.model} via OpenCode CLI (tools denied)`; }
  async answer(question: string, items: RetrievedMemory[], contextPrefix?: string): Promise<AnswerResult> {
    const child = spawn("python3", [fileURLToPath(new URL("../../integrations/opencode_reader.py", import.meta.url))], { stdio: ["pipe", "pipe", "pipe"] });
    const timeout = this.config.timeoutMs ?? 120_000;
    const output = await new Promise<string>((resolve, reject) => {
      let stdout = "";
      const timer = setTimeout(() => { child.kill("SIGKILL"); reject(new Error("OpenCode reader timed out")); }, timeout * 2 + 15_000);
      child.stdout.on("data", chunk => { stdout += chunk; if (stdout.length > 2_000_000) { child.kill("SIGKILL"); reject(new Error("OpenCode reader output exceeded limit")); } });
      child.stderr.resume();
      child.on("error", error => { clearTimeout(timer); reject(error); });
      child.on("close", code => { clearTimeout(timer); code === 0 ? resolve(stdout) : reject(new Error(`OpenCode reader exited with code ${code}`)); });
      child.stdin.on("error", reject);
      child.stdin.end(JSON.stringify({ prompt: buildPrompt(question, items, contextPrefix), model: this.config.model, timeoutSeconds: timeout / 1000 }));
    });
    const result = JSON.parse(output);
    const answer = JSON.parse(stripCodeFences(result.text));
    if (typeof answer.answer !== "string" || !Array.isArray(answer.cited_ids) || !answer.cited_ids.every((id: unknown) => typeof id === "string")) throw new Error("Invalid OpenCode answer envelope");
    const { text: _text, usage: _usage, ...provenance } = result;
    return { answer: answer.answer, citedIds: answer.cited_ids, usage: result.usage, raw: result, provenance };
  }
}

export function createAnswerer(
  config: AnswererConfig | undefined
): BenchmarkAnswerer | null {
  if (!config) return new ExtractiveAnswerer();
  if (config.type === "none") return null;
  if (config.type === "extractive") return new ExtractiveAnswerer();
  if (config.type === "claude-cli") return new ClaudeCliAnswerer(config);
  if (config.type === "opencode-cli") return new OpenCodeCliAnswerer(config);
  return new OpenAiCompatibleAnswerer(config);
}
