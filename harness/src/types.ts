export interface BenchmarkEntityType {
  slug: string;
  name: string;
  description?: string;
  metadataSchema?: Record<string, unknown>;
  eventKinds?: Record<
    string,
    { description?: string; metadataSchema?: Record<string, unknown> }
  >;
}

export interface BenchmarkRelationshipRule {
  sourceEntityTypeSlug: string;
  targetEntityTypeSlug: string;
}

export interface BenchmarkRelationshipType {
  slug: string;
  name: string;
  description?: string;
  isSymmetric?: boolean;
  inverseTypeSlug?: string;
  rules?: BenchmarkRelationshipRule[];
}

export interface BenchmarkEntity {
  ref: string;
  entityType: string;
  name: string;
  metadata?: Record<string, unknown>;
}

interface BenchmarkStepBase {
  id: string;
  title?: string;
  content: string;
  metadata?: Record<string, unknown>;
}

export interface BenchmarkMemoryStep extends BenchmarkStepBase {
  kind: "memory";
  entityRefs: string[];
  semanticType: string;
  supersedes?: string;
}

export interface BenchmarkRelationshipStep extends BenchmarkStepBase {
  kind: "relationship";
  fromRef: string;
  toRef: string;
  relationshipType: string;
  confidence?: number;
}

export type BenchmarkStep = BenchmarkMemoryStep | BenchmarkRelationshipStep;

export interface BenchmarkQuestion {
  id: string;
  prompt: string;
  expectedAnswers: string[];
  expectedSourceStepIds: string[];
  /** Overrides the scenario category when one scenario mixes question types. */
  category?: string;
  tags?: string[];
}

export interface BenchmarkScenario {
  id: string;
  category: string;
  description?: string;
  entities: BenchmarkEntity[];
  steps: BenchmarkStep[];
  questions: BenchmarkQuestion[];
}

export interface BenchmarkSuite {
  id: string;
  version: string;
  description?: string;
  entityTypes: BenchmarkEntityType[];
  relationshipTypes?: BenchmarkRelationshipType[];
  scenarios: BenchmarkScenario[];
}

export interface RetrievedMemory {
  id: string;
  text: string;
  score?: number;
  sourceType?: "memory" | "relationship" | "unknown";
  metadata?: Record<string, unknown>;
}

export interface RetrievalResult {
  items: RetrievedMemory[];
  latencyMs: number;
  contextPrefix?: string;
  raw?: unknown;
}

export interface AnswererUsage {
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
}

export interface AnswerResult {
  answer: string;
  citedIds: string[];
  usage?: AnswererUsage;
  raw?: unknown;
  provenance?: Record<string, unknown>;
}

interface TrialRunContext {
  runId: string;
  trialIndex: number;
}

export interface TrialContext extends TrialRunContext {
  suite: BenchmarkSuite;
}

export interface ScenarioContext extends TrialContext {
  scenario: BenchmarkScenario;
}

interface ScenarioRunContext extends TrialRunContext {
  scenarioId: string;
}

export interface RetrieveContext extends ScenarioRunContext {
  questionId: string;
  prompt: string;
  topK: number;
}

export interface BenchmarkAdapter {
  readonly id: string;
  readonly label: string;
  reset(ctx: TrialContext): Promise<void>;
  setup(ctx: TrialContext): Promise<void>;
  ingestScenario(ctx: ScenarioContext): Promise<void>;
  retrieve(ctx: RetrieveContext): Promise<RetrievalResult>;
  /** Version of the system under test (recorded per system in the report). */
  version?(): Promise<string | null>;
  dispose?(): Promise<void>;
}

export interface OpenAiCompatibleAnswererConfig {
  type: "openai-compatible";
  model: string;
  baseUrl?: string;
  apiKeyEnv: string;
  temperature?: number;
  maxTokens?: number;
  answerWithoutMemory?: boolean;
}

export interface ExtractiveAnswererConfig {
  type: "extractive";
}

export interface NoneAnswererConfig {
  type: "none";
}

export type AnswererConfig =
  | OpenAiCompatibleAnswererConfig
  | { type: "claude-cli"; model: string; timeoutMs?: number }
  | { type: "opencode-cli"; model: string; timeoutMs?: number }
  | ExtractiveAnswererConfig
  | NoneAnswererConfig;

interface BenchSystemConfigBase {
  id: string;
  label: string;
  type: string;
  enabled?: boolean;
  topK?: number;
  searchLimit?: number;
  readLimit?: number;
  linkLimit?: number;
}

export interface CommandSystemConfig extends BenchSystemConfigBase {
  type: "command";
  argv: string[];
  env?: Record<string, string>;
  /** Deployment under test: "self-hosted" or "cloud". Shown on the board. */
  mode?: string;
}

export type BenchSystemConfig = CommandSystemConfig;

export interface BenchmarkRunConfig {
  suitePath: string;
  outputDir?: string;
  trials?: number;
  topK?: number;
  answerer?: AnswererConfig;
  systems: BenchSystemConfig[];
  parallelSystems?: boolean;
  answerMatch?: "substring-proxy" | "normalized-exact";
}

export interface QuestionScore {
  answerCorrect: number | null;
  retrievalRecall: number | null;
  citationRecall: number | null;
  citationPrecision: number | null;
}

export interface QuestionResult {
  scenarioId: string;
  category: string;
  questionId: string;
  prompt: string;
  expectedAnswers: string[];
  expectedSourceStepIds: string[];
  retrievedIds: string[];
  answer: string | null;
  citedIds: string[];
  latencyMs: number;
  contextTokensApprox: number;
  answererPromptTokens: number;
  answererCompletionTokens: number;
  answererProvenance?: Record<string, unknown>;
  score: QuestionScore;
}

export interface TrialResult {
  systemId: string;
  systemLabel: string;
  runId: string;
  trialIndex: number;
  questions: QuestionResult[];
  summary: TrialSummary;
}

export interface TrialSummary {
  questionCount: number;
  answerAccuracy: number | null;
  retrievalRecall: number | null;
  citationRecall: number | null;
  citationPrecision: number | null;
  averageLatencyMs: number;
  p95LatencyMs: number;
  averageContextTokensApprox: number;
  averageAnswererPromptTokens: number;
  averageAnswererCompletionTokens: number;
  totalAnswererPromptTokens: number;
  totalAnswererCompletionTokens: number;
}

export interface CategorySummary extends TrialSummary {
  category: string;
}

export interface AggregateSummary extends TrialSummary {
  overallScore: number;
  latencyScore: number;
  confidence95?: {
    answerAccuracy?: number;
    retrievalRecall?: number;
    citationRecall?: number;
    overallScore?: number;
  };
}

export interface AggregateSystemResult {
  systemId: string;
  systemLabel: string;
  /** Version of the system under test, recorded at run time (null if unknown). */
  version?: string | null;
  /** Deployment mode under test: "self-hosted" or "cloud" (null if unset). */
  mode?: string | null;
  trials: TrialResult[];
  summary: AggregateSummary;
  byCategory: CategorySummary[];
}

export interface BenchmarkReport {
  suiteId: string;
  suiteVersion: string;
  generatedAt: string;
  provenance?: { suiteSha256: string; harnessRevision: string | null; harnessDirty: boolean | null; runtime: string };
  config: {
    trials: number;
    topK: number;
    answerer: string | null;
    contextTokenEstimate: "chars_div_4";
    scenarioIsolation: "per-scenario";
    latencyMeasurement: "retrieval-only";
    answerMatch?: "substring-proxy" | "normalized-exact";
  };
  systems: AggregateSystemResult[];
  /** Failed systems are retained as diagnostics, never ranked as successful runs. */
  failures?: Array<{ systemId: string; systemLabel: string; error: string }>;
}
