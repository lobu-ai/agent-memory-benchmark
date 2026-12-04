// OpenCode v2 native HTTP hooks: record bodies, never authorization headers.
// Variant of ../opencode-recorder that also exposes read-only memory tools.
import { appendFileSync } from 'node:fs';

export default {
  id: 'benchmark.recorder.tools',
  async setup(ctx: any) {
    const options = ctx.options;
    const emit = (value: unknown) => appendFileSync(options.trace, JSON.stringify(value) + '\n', { mode: 0o600 });
    emit({ type: 'loaded', version: ctx.app.version });
    await ctx.tool.transform((editor: any) => {
      // App tools from the supplied mock MCP, plus read-only memory tools.
      const bridges = [{ bridge: options.bridge, prefix: 'mcp_dolphinbench_apps_', failure: 'Supplied mock MCP call failed' },
        ...(options.memory ? [{ bridge: options.memory, prefix: 'memory_', failure: 'Memory tool failed' }] : [])];
      for (const { bridge, prefix, failure } of bridges) {
        for (const tool of bridge.tools) {
          editor.add({ name: prefix + tool.name,
            description: tool.description || tool.name, input: tool.inputSchema,
            options: { codemode: false },
            execute: async (input: any, context: any) => {
              const response = await fetch(bridge.url, { method: 'POST', signal: context.signal,
                headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + bridge.token },
                body: JSON.stringify({ name: tool.name, arguments: input }) });
              if (!response.ok) throw new Error(failure);
              const result = await response.json();
              return { content: JSON.stringify(result) };
            },
          });
        }
      }
    });
    await ctx.session.hook('title', (event: any) => { event.result = 'Benchmark'; });
    await ctx.session.hook('prompt', (event: any) => {
      event.prompt.text = options.message;
      event.prompt.files = [];
      event.prompt.agents = [];
      event.prompt.skills = [];
    });
    await ctx.session.hook('context', (event: any) => {
      emit({ type: 'offered-tools', names: Object.keys(event.tools) });
      // Remove coding/environment prompts and tools, including Code Mode.
      event.system = [{ type: 'text', text: options.system }];
      for (const key of Object.keys(event.tools)) {
        if (!['dolphinbench_apps_', 'mcp_dolphinbench_apps_', 'mcp__dolphinbench_apps__', 'memory_'].some(prefix => key.startsWith(prefix))) delete event.tools[key];
      }
      event.options.temperature = 0;
      event.options.maxTokens = 8000;
    });
    await ctx.session.hook('compaction', () => { throw new Error('Benchmark forbids context compaction'); });
    await ctx.session.hook('generate', () => { throw new Error('Unexpected auxiliary model call'); });
    await ctx.session.hook('retry', (event: any) => { event.decision = { retry: false }; });
    await ctx.session.hook('experimental.ws.handshake', () => { throw new Error('Recorder requires HTTP transport'); });
    await ctx.session.hook('http.request', async (event: any) => {
      if (event.kind !== 'primary') throw new Error('Unaccounted auxiliary call');
      emit({ type: 'request', sessionID: event.sessionID, kind: event.kind,
        model: event.model, body: await event.request.clone().text() });
    });
    await ctx.session.hook('http.response', async (event: any) => {
      emit({ type: 'response', sessionID: event.sessionID, kind: event.kind,
        status: event.response.status, body: await event.response.clone().text() });
    });
  },
};
