/**
 * Benchmark-owned connector: query a memory SQLite FTS5 file where it lives.
 *
 * Nothing is ingested into Lobu. Each action delegates to an existing os.shell
 * connection (the iMessage connector's pattern) and runs the system sqlite3
 * read-only, in -safe mode (no .shell/.system/.output dot-commands), with a
 * fixed argv and the SQL on stdin. Agent text never reaches SQL as-is: search
 * reduces it to lowercase alphanumeric tokens, read accepts only id-shaped
 * strings. Expects the benchmark's FTS5 table `events(id, text, metadata)`.
 */
import {
  ConnectorRuntime,
  type ActionContext,
  type ActionDefinition,
  type ActionResult,
  type RuntimeConnectorDefinition,
} from '@lobu/connector-sdk';

const SQLITE_BINARY = '/usr/bin/sqlite3';
const READ_TIMEOUT_MS = 15000;
const MAX_CHARS = 4000;
const ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

type Memory = { id: string; narrative_time: string | null; text: string; truncated: boolean };

/** FNV-1a: deterministic per input, so a retried call reuses its receipt (keys are parent-run scoped). */
function inputKey(value: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < value.length; i++) hash = Math.imul(hash ^ value.charCodeAt(i), 0x01000193) >>> 0;
  return hash.toString(16);
}

function quoteShellArg(value: string): string {
  if (value.includes('\0')) throw new Error('Expected a string without NUL bytes');
  return "'" + value.replaceAll("'", "'\\''") + "'";
}

function sqlStringLiteral(value: string): string {
  if (value.includes('\0')) throw new Error('Expected a string without NUL bytes');
  return "'" + value.replaceAll("'", "''") + "'";
}

function action(key: string, name: string, description: string, properties: Record<string, unknown>, required: string[]): ActionDefinition {
  return {
    key,
    name,
    description,
    kind: 'read',
    inputSchema: { type: 'object', properties, required, additionalProperties: false },
    annotations: { destructiveHint: false, openWorldHint: false, idempotentHint: true },
  };
}

function toMemory(row: Record<string, unknown>): Memory {
  let narrative: string | null = null;
  try {
    const meta = JSON.parse(String(row.metadata ?? '{}')) as Record<string, unknown>;
    narrative = typeof meta.narrative_time === 'string' ? meta.narrative_time : null;
  } catch {
    narrative = null;
  }
  return { id: String(row.id), narrative_time: narrative, text: String(row.text ?? ''), truncated: row.truncated === 1 };
}

export default class LocalSqliteMemoryConnector extends ConnectorRuntime {
  readonly definition: RuntimeConnectorDefinition = {
    key: 'bench-local-sqlite-memory',
    name: 'Benchmark local SQLite memory',
    version: '1.0.0',
    description:
      'Read-only full-text search and exact reads over a local SQLite FTS5 memory file, queried in place through an existing os.shell connection. Nothing is copied into Lobu.',
    authSchema: { methods: [{ type: 'none' }] },
    feeds: {},
    optionsSchema: {
      type: 'object',
      required: ['shell_connection_id', 'db_path'],
      properties: {
        shell_connection_id: { type: 'integer', minimum: 1, title: 'Shell connection ID' },
        db_path: { type: 'string', minLength: 1, maxLength: 1024, title: 'Absolute path of the SQLite file on that device' },
      },
      additionalProperties: false,
    },
    actions: {
      search: action('search', 'Search memories',
        "Search the user's earlier messages, best match first. Words are matched as alternatives; try other keywords if a search misses.",
        {
          query: { type: 'string', minLength: 1, maxLength: 500 },
          limit: { type: 'integer', minimum: 1, maximum: 10, default: 8 },
        }, ['query']),
      read: action('read', 'Read memories', 'Read complete memories by id.',
        { ids: { type: 'array', items: { type: 'string', pattern: ID_PATTERN.source }, minItems: 1, maxItems: 10 } }, ['ids']),
    },
  };

  async execute(ctx: ActionContext): Promise<ActionResult> {
    if (!ctx.operations) return { success: false, error: 'Connector operation delegation is unavailable.' };
    const shell = ctx.config.shell_connection_id;
    const dbPath = ctx.config.db_path;
    if (typeof shell !== 'number' || !Number.isSafeInteger(shell) || shell < 1 || typeof dbPath !== 'string' || !dbPath.startsWith('/'))
      return { success: false, error: 'Configure shell_connection_id and an absolute db_path.', error_code: 'PRECONDITION_FAILED' };
    const input = (ctx.input ?? {}) as Record<string, unknown>;
    let sql: string;
    if (ctx.actionKey === 'search') {
      const query = typeof input.query === 'string' ? input.query : '';
      const limit = Number.isSafeInteger(input.limit) ? Math.min(Math.max(Number(input.limit), 1), 10) : 8;
      const tokens = [...new Set(query.toLowerCase().match(/[\p{L}\p{N}_]+/gu) ?? [])];
      if (tokens.length === 0) return { success: true, output: { memories: [] } };
      const match = tokens.map((token) => `"${token}"`).join(' OR ');
      sql = `SELECT id, substr(text, 1, ${MAX_CHARS}) AS text, length(text) > ${MAX_CHARS} AS truncated, metadata `
        + `FROM events WHERE events MATCH ${sqlStringLiteral(match)} ORDER BY rank LIMIT ${limit};`;
    } else if (ctx.actionKey === 'read') {
      const ids = input.ids;
      if (!Array.isArray(ids) || ids.length === 0 || ids.length > 10 ||
          !ids.every((id): id is string => typeof id === 'string' && ID_PATTERN.test(id))) {
        return { success: false, error: 'read needs 1-10 memory ids.', error_code: 'VALIDATION' };
      }
      sql = `SELECT id, text, 0 AS truncated, metadata FROM events WHERE id IN (${ids.map(sqlStringLiteral).join(', ')});`;
    } else {
      return { success: false, error: `Unknown action ${ctx.actionKey}`, error_code: 'VALIDATION' };
    }
    const receipt = await ctx.operations.execute({
      connection_id: shell,
      operation_key: 'run',
      idempotency_key: `bench-sqlite-${ctx.actionKey}-${inputKey(sql)}`,
      input: { command: `${quoteShellArg(SQLITE_BINARY)} -readonly -safe -json ${quoteShellArg(dbPath)}`, stdin: sql, timeout_ms: READ_TIMEOUT_MS },
    });
    if ('error' in receipt) return { success: false, error: String(receipt.error) };
    if (receipt.status !== 'completed') return { success: false, error: JSON.stringify(receipt).slice(0, 2000) };
    const out = receipt.output as { stdout?: string; stderr?: string; exit_code?: number; timed_out?: boolean } | undefined;
    if (!out || out.exit_code !== 0 || out.timed_out)
      return { success: false, error: `sqlite3 failed: ${(out?.stderr ?? '').slice(-1000)}` };
    const rows = out.stdout && out.stdout.trim() ? (JSON.parse(out.stdout) as Record<string, unknown>[]) : [];
    if (ctx.actionKey === 'read') {
      const found = new Map(rows.map((row) => [String(row.id), toMemory(row)]));
      return { success: true, output: { memories: (input.ids as string[]).flatMap((id) => found.get(id) ?? []) } };
    }
    return { success: true, output: { memories: rows.map(toMemory) } };
  }
}
