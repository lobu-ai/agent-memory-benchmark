import { afterEach, expect, spyOn, test } from 'bun:test';
import { chmodSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createAnswerer } from '../answerer';
import { runBenchmark } from '../runner';
import { scoreQuestion } from '../scoring';
import type { BenchmarkRunConfig } from '../types';

const dirs: string[] = [];
afterEach(() => { for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true }); });

function fixture(fail = false): BenchmarkRunConfig {
  const dir = mkdtempSync(join(tmpdir(), 'memory-bench-'));
  dirs.push(dir);
  const suitePath = join(dir, 'suite.json');
  writeFileSync(suitePath, JSON.stringify({ id: 'synthetic', version: '1', entityTypes: [{ slug: 'subject', name: 'Subject' }], scenarios: [{
    id: 'one', category: 'correction', entities: [{ ref: 'subject', entityType: 'subject', name: 'Synthetic subject' }], steps: [{ kind: 'memory', id: 'fact', content: 'The answer is blue.', entityRefs: ['subject'], semanticType: 'fact', metadata: { evidence_turns: 1, has_answer: true } }],
    questions: [{ id: 'q', prompt: 'What color?', expectedAnswers: ['blue'], expectedSourceStepIds: ['fact'] }],
  }] }));
  const adapter = join(dir, 'adapter.mjs');
  writeFileSync(adapter, `import readline from 'node:readline';
import {readFileSync,writeFileSync} from 'node:fs';
for await (const line of readline.createInterface({input:process.stdin})) {
 const {id,action,payload}=JSON.parse(line);
 if(action==='ingest' && process.env.MUTATE_SUITE) {
  const path=process.env.MUTATE_SUITE;const source=JSON.parse(readFileSync(path,'utf8'));source.description='changed while benchmark was running';writeFileSync(path,JSON.stringify(source));
 }
 const leaked=JSON.stringify(payload).includes('expectedAnswers') || JSON.stringify(payload).includes('expectedSourceStepIds') || JSON.stringify(payload).includes('evidence_turns') || JSON.stringify(payload).includes('has_answer');
 const failed=leaked || (process.env.FAIL==='1' && action==='retrieve');
 console.log(JSON.stringify({id,ok:!failed,error:leaked?'gold labels exposed':'synthetic outage',result:action==='retrieve'?{items:process.env.EMPTY==='1'?[]:[{id:'fact',text:'The answer is blue.'}],latencyMs:1}:null}));
}`);
  return { suitePath, outputDir: join(dir, 'reports'), answerer: { type: 'none' }, systems: [
    { id: 'working', label: 'Working', type: 'command', argv: [process.execPath, adapter] },
    ...(fail ? [{ id: 'failed', label: 'Failed', type: 'command' as const, argv: [process.execPath, adapter], env: { FAIL: '1' } }] : []),
  ] };
}

test('gold labels never cross the real subprocess boundary', async () => {
  const report = await runBenchmark(fixture());
  expect(report.systems[0]?.summary.retrievalRecall).toBe(1);
});

test('the shared DeepSeek answerer handles every system in a comparison', async () => {
  const config = fixture();
  config.systems.push({ ...config.systems[0]!, id: 'second', label: 'Second', env: { EMPTY: '1' } });
  const answerer = JSON.parse(readFileSync('configs/answerers/deepseek-v4.1-flash.json', 'utf8'));
  const requests: { model: string; path: string }[] = [];
  const server = Bun.serve({
    hostname: '127.0.0.1', port: 0,
    async fetch(request) {
      const body = await request.json() as { model: string; messages: { content: string }[] };
      requests.push({ model: body.model, path: new URL(request.url).pathname });
      const grounded = body.messages.some(message => message.content.includes('benchmark_id=fact'));
      return Response.json({
        choices: [{ finish_reason: 'stop', message: {
          content: JSON.stringify(grounded ? { answer: 'blue', cited_ids: ['fact'] } : { answer: 'unknown', cited_ids: [] }),
        } }],
      });
    },
  });
  try {
    config.answerMatch = 'normalized-exact';
    config.answerer = {
      ...answerer,
      baseUrl: server.url.href,
      apiKeyEnv: 'BENCH_TEST_ANSWERER_KEY',
    };
    process.env.BENCH_TEST_ANSWERER_KEY = 'mock-only';
    const report = await runBenchmark(config);
    expect(report.systems.map(system => system.summary.answerAccuracy)).toEqual([1, 0]);
    expect(requests).toEqual(Array(2).fill({
      model: 'deepseek-v4.1-flash', path: '/chat/completions',
    }));
  } finally {
    delete process.env.BENCH_TEST_ANSWERER_KEY;
    server.stop(true);
  }
});

test('OpenCode Go assigns a session per answer and keeps it when retrying', async () => {
  const sessions: (string | null)[] = [];
  const fakeFetch = async (...[url, options]: Parameters<typeof fetch>) => {
    expect(url).toBe('https://opencode.ai/inference/go/openai/v1/chat/completions');
    const headers = new Headers(options?.headers);
    expect(headers.get('user-agent')).toBe('agent-memory-benchmark/0.1');
    sessions.push(headers.get('x-opencode-session'));
    const prompt = JSON.parse(String(options?.body)).messages[1].content as string;
    const content = prompt.includes('Never answered?') ? (sessions.length % 2 ? '' : '{not json')
      : sessions.length === 1 ? '' : JSON.stringify({ answer: 'blue' });
    return Response.json({ choices: [{ finish_reason: 'length', message: { content } }] });
  };
  const fetchSpy = spyOn(globalThis, 'fetch').mockImplementation(
    Object.assign(fakeFetch, { preconnect: fetch.preconnect }),
  );
  const envName = 'BENCH_TEST_OPENCODE_KEY';
  process.env[envName] = 'mock-only';
  try {
    const answerer = createAnswerer({
      ...JSON.parse(readFileSync('configs/answerers/deepseek-v4.1-flash.json', 'utf8')),
      apiKeyEnv: envName,
    })!;
    const items = [{ id: 'fact', text: 'The answer is blue.' }];
    expect((await answerer.answer('What color?', items)).answer).toBe('blue');
    expect((await answerer.answer('What color?', items)).answer).toBe('blue');
    expect(sessions[0]).toMatch(/^[0-9a-f-]{36}$/);
    expect(sessions[1]).toBe(sessions[0]);
    expect(sessions[2]).toMatch(/^[0-9a-f-]{36}$/);
    expect(sessions[2]).not.toBe(sessions[0]);
    // A reply that stays empty or malformed becomes an unknown answer, not a failed run.
    const failed = await answerer.answer('Never answered?', items);
    expect(failed.answer).toBe('unknown');
    expect(failed.provenance).toMatchObject({ answererAttempts: 3, finishReason: 'length' });
    expect(sessions.length).toBe(6);
  } finally {
    delete process.env[envName];
    fetchSpy.mockRestore();
  }
});

test('suite provenance hashes the input snapshot rather than a file modified during execution', async () => {
  const config = fixture();
  const hash = createHash('sha256').update(readFileSync(config.suitePath)).digest('hex');
  config.systems[0]!.env = { MUTATE_SUITE: config.suitePath };
  const report = await runBenchmark(config);
  expect(report.provenance?.suiteSha256).toBe(hash);
});

test('CLI writes a partial report and fails visibly when one system is unavailable', async () => {
  const config = fixture(true);
  const path = join(dirs.at(-1)!, 'config.json');
  writeFileSync(path, JSON.stringify(config));
  const child = Bun.spawn([process.execPath, resolve('scripts/run.ts'), '--config', path], { stdout: 'pipe', stderr: 'pipe' });
  const [exitCode] = await Promise.all([child.exited, new Response(child.stdout).text(), new Response(child.stderr).text()]);
  expect(exitCode).toBe(1);
  const reportPath = readdirSync(config.outputDir!).find(name => name.endsWith('.json'));
  expect(reportPath).toBeDefined();
  const report = JSON.parse(readFileSync(join(config.outputDir!, reportPath!), 'utf8'));
  expect(report.systems.map((s: { systemId: string }) => s.systemId)).toEqual(['working']);
  expect(report.failures).toEqual([{ systemId: 'failed', systemLabel: 'Failed', error: "Command adapter 'failed' action 'retrieve' failed: synthetic outage" }]);
});

test('all-system failure still leaves a diagnostic report', async () => {
  const config = fixture(true);
  config.systems = config.systems.slice(1);
  const report = await runBenchmark(config);
  expect(report.systems).toEqual([]);
  expect(report.failures).toHaveLength(1);
});

test('missing gold is unscored and empty normalized answers cannot pass', () => {
  const base = { expectedAnswers: ['blue'], expectedSourceStepIds: ['fact'], answer: '!!!', citedIds: [], retrievedIds: [] };
  expect(scoreQuestion(base).answerCorrect).toBe(0);
  expect(scoreQuestion({ ...base, answer: 'the' }).answerCorrect).toBe(0);
  expect(scoreQuestion({ ...base, answer: '' }).answerCorrect).toBe(0);
  const noGold = scoreQuestion({ ...base, expectedSourceStepIds: [], answer: 'blue' });
  expect(noGold.retrievalRecall).toBeNull();
  expect(noGold.citationRecall).toBeNull();
  expect(noGold.citationPrecision).toBeNull();
});

test('exact pilot scoring distinguishes an affirmative recommendation from its negation', () => {
  const base = { expectedAnswers: ['eligible'], expectedSourceStepIds: [], citedIds: [], retrievedIds: [], answerMatch: 'normalized-exact' as const };
  expect(scoreQuestion({ ...base, answer: 'not eligible' }).answerCorrect).toBe(0);
  expect(scoreQuestion({ ...base, answer: 'Eligible.' }).answerCorrect).toBe(1);
});

test('semantic grading retains partial verdicts but refuses to score incomplete judgments', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'memory-judge-'));
  dirs.push(dir);
  const reader = join(dir, 'claude');
  writeFileSync(reader, '#!/usr/bin/env node\nconsole.log(JSON.stringify({type:"result",result:JSON.stringify([{i:0,correct:true}])}));\n');
  chmodSync(reader, 0o755);
  const question = { scenarioId: 'one', questionId: 'q', category: 'synthetic', prompt: 'Color?', answer: 'blue', expectedAnswers: ['blue'] };
  const report = join(dir, 'report.json');
  writeFileSync(report, JSON.stringify({ systems: [{ systemId: 'reference', systemLabel: 'Reference', trials: [{ questions: [question, { ...question, questionId: 'q2' }] }] }] }));
  const child = Bun.spawn(['node', resolve('scripts/regrade-claude-judge.mjs'), report], { env: { ...process.env, PATH: `${dir}:${process.env.PATH}`, JUDGE_MODEL: 'synthetic-judge' }, stdout: 'pipe', stderr: 'pipe' });
  const [exitCode] = await Promise.all([child.exited, new Response(child.stdout).text(), new Response(child.stderr).text()]);
  expect(exitCode).toBe(1);
  const result = JSON.parse(readFileSync(join(dir, 'judges/report.judge-synthetic-judge.json'), 'utf8'));
  expect(result.systems[0].summary).toMatchObject({ questionCount: 2, unjudgeableCount: 1, answerAccuracy: null });
  expect(result.sourceReportSha256).toHaveLength(64);
});


test('semantic grading hashes the report snapshot even if the file changes during the judge call', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'memory-judge-snapshot-'));
  dirs.push(dir);
  const reader = join(dir, 'claude');
  writeFileSync(reader, '#!/usr/bin/env node\n' +
    'require("node:fs").writeFileSync(process.env.MUTATE_REPORT, JSON.stringify({changed:true}));\n' +
    'console.log(JSON.stringify({type:"result",result:JSON.stringify([{i:0,correct:true}])}));\n');
  chmodSync(reader, 0o755);
  const question = { scenarioId: 'one', questionId: 'q', category: 'synthetic', prompt: 'Color?', answer: 'blue', expectedAnswers: ['blue'] };
  const report = join(dir, 'report.json');
  const original = JSON.stringify({ systems: [{ systemId: 'reference', systemLabel: 'Reference', trials: [{ questions: [question] }] }] });
  writeFileSync(report, original);
  const child = Bun.spawn(['node', resolve('scripts/regrade-claude-judge.mjs'), report], {
    env: { ...process.env, PATH: dir + ':' + process.env.PATH, JUDGE_MODEL: 'synthetic-judge', MUTATE_REPORT: report },
    stdout: 'pipe', stderr: 'pipe',
  });
  const [exitCode, stdout, stderr] = await Promise.all([child.exited, new Response(child.stdout).text(), new Response(child.stderr).text()]);
  if (exitCode !== 0) throw new Error(stdout + stderr);
  expect(readFileSync(report, 'utf8')).not.toBe(original);
  const result = JSON.parse(readFileSync(join(dir, 'judges/report.judge-synthetic-judge.json'), 'utf8'));
  expect(result.sourceReportSha256).toBe(createHash('sha256').update(original).digest('hex'));
  expect(result.systems[0].summary.answerAccuracy).toBe(1);
});

test('pilot prose contains no dangling renamed source label', () => {
  const suite = readFileSync(resolve('suites/correction-relationships-pilot.json'), 'utf8');
  expect(suite).not.toContain('stale-record-001');
  const parsed = JSON.parse(suite);
  const steps = parsed.scenarios.flatMap((scenario: { steps: Array<{ id: string; supersedes?: string }> }) => scenario.steps);
  expect(steps.find((step: { id: string }) => step.id === 'record-019')?.supersedes).toBe('record-017');
});
