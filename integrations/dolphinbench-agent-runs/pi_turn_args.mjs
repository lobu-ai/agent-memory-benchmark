// One benchmark turn on the pi agent loop, configured the way Lobu's agent turn
// configures it (packages/connector-worker/src/agent-turn/native-session.ts):
// pi-agent-core Agent, the ChatGPT subscription wire protocol over SSE, and
// only the tools the caller admits. Reads one JSON request on stdin and prints
// one JSON line: { messages, error, turns }.
import { randomUUID } from 'node:crypto';
import { Agent } from '@mariozechner/pi-agent-core';
import { streamSimple } from '@mariozechner/pi-ai';

const apiKey = process.env.PI_TURN_API_KEY;
delete process.env.PI_TURN_API_KEY;
if (!apiKey) throw new Error('PI_TURN_API_KEY is not set');

let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const input = JSON.parse(raw);

const model = {
  id: input.model, name: input.model, api: 'openai-codex-responses', provider: 'openai-codex',
  baseUrl: input.baseUrl, reasoning: true, input: ['text'],
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: input.contextWindow, maxTokens: input.maxTokens,
};

const tools = input.tools.map((tool) => ({
  name: tool.name, label: tool.name, description: tool.description, parameters: tool.parameters,
  execute: async (id, params) => {
    // The app gets the arguments the model wrote. Pi's validation has already accepted them; its
    // converted copy turns an explicit null into "" or 0, which an app reads as a new value.
    params = sent.get(id) ?? params;
    const response = await fetch(tool.url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${tool.token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: tool.target, arguments: params ?? {} }),
    });
    if (!response.ok) throw new Error(`Tool ${tool.name} failed with HTTP ${response.status}`);
    const result = await response.json();
    const text = (result.content ?? []).filter((part) => part.type === 'text').map((part) => part.text).join('\n');
    if (result.isError) throw new Error(text || `Tool ${tool.name} failed`);
    return { content: [{ type: 'text', text }], details: {} };
  },
}));

const sent = new Map();
const sessionId = randomUUID();
const agent = new Agent({
  initialState: { systemPrompt: input.system, model, thinkingLevel: input.effort, tools, messages: [] },
  streamFn: (selected, context, options) => streamSimple(selected, context, { ...options, apiKey, transport: 'sse' }),
  sessionId, transport: 'sse', toolExecution: 'parallel',
  beforeToolCall: async ({ toolCall }) => { sent.set(toolCall.id, toolCall.arguments); return undefined; },
});

let turns = 0;
let turnStarted = 0;
let stopped = null;
const durations = [];
agent.subscribe((event) => {
  if (event.type === 'turn_start') {
    turns += 1;
    turnStarted = Date.now();
    if (turns > input.maxTurns) {
      stopped = `stopped after ${input.maxTurns} model turns`;
      agent.abort();
    }
  }
  if (event.type === 'message_end' && event.message?.role === 'assistant') durations.push(Date.now() - turnStarted);
});

let error = null;
try {
  await agent.prompt(input.prompt);
  await agent.waitForIdle();
} catch (caught) {
  error = caught instanceof Error ? caught.message : String(caught);
}
const messages = agent.state.messages;
const last = messages[messages.length - 1];
if (!error && stopped) error = stopped;
if (!error && agent.state.errorMessage) error = agent.state.errorMessage;
if (!error && (!last || last.role !== 'assistant' || last.stopReason !== 'stop')) {
  error = `turn ended with ${last?.role ?? 'no message'}${last?.stopReason ? ` (${last.stopReason})` : ''}${last?.errorMessage ? `: ${last.errorMessage}` : ''}`;
}
// Exit only after the pipe has taken the whole line: a transcript is often larger than the pipe buffer.
process.stdout.write(`${JSON.stringify({ messages, durations, error, turns })}\n`, () => process.exit(0));
