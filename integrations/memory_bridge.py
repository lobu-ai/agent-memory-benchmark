"""Read-only memory tools for a DolphinBench agent: search and read earlier messages.

Launched by the tools runtime. The first stdin line is the backend config;
credentials stay in this process and never reach the model or the traces.
Prints {url, token, tools} like mcp_bridge.py, then serves until stdin closes.

Backends expose the same two tools with the same result shape:
- fts: the frozen SQLite FTS5 store (opened read-only, BM25 ranking);
- lobu-sql: an external database reached live through Lobu `query_sql`
  connection pushdown (nothing stored in Lobu);
- lobu-device-sqlite: the original SQLite control file read in place by a
  paired device through the benchmark connector's two read actions;
- lobu: the frozen Lobu agent scope (public search_memory ranking, then exact
  read_knowledge expansion, scope-checked).
"""
from __future__ import annotations
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import re
import secrets
import sys
import threading
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MAX_CHARS = 4000
TOOLS = [
    {'name': 'search',
     'description': "Search the user's earlier messages (read-only). Returns up to `limit` matching memories, "
                    'best match first. If a search misses, try other keywords, names or phrasings.',
     'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['query'],
                     'properties': {'query': {'type': 'string', 'description': 'What to look for'},
                                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 8}}}},
    {'name': 'read',
     'description': 'Read complete memories by id (read-only).',
     'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['ids'],
                     'properties': {'ids': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 10}}}},
]


def item(memory_id, text, metadata, full=False):
    text = text or ''
    clipped = not full and len(text) > MAX_CHARS
    return {'id': str(memory_id), 'narrative_time': (metadata or {}).get('narrative_time'),
            'text': text[:MAX_CHARS] if clipped else text, 'truncated': clipped}


class FTSBackend:
    def __init__(self, config):
        from integrations.event_store import EventStore
        self.store = EventStore(Path(config['path']), readonly=True)

    def search(self, query, limit):
        return [item(r['id'], r['text'], r['metadata']) for r in self.store.search(query, limit, mode='fts')]

    def read(self, ids):
        with closing(self.store.connect()) as db:
            rows = db.execute('SELECT id,text,metadata FROM events WHERE id IN (%s)' % ','.join('?' * len(ids)), ids).fetchall()
        found = {key: item(key, text, json.loads(metadata), full=True) for key, text, metadata in rows}
        return [found[i] for i in ids if i in found]


class LobuBackend:
    def __init__(self, config):
        self.base, self.org, self.token, self.scope = config['base_url'], config['org'], config['token'], config['scope']
        self.event_ids = {}
        for line in Path(config['ledger']).read_text().splitlines():
            row = json.loads(line)
            self.event_ids[str(row['args']['metadata']['source_interaction_id'])] = row['event_id']

    def call(self, tool, args):
        request = urllib.request.Request(f'{self.base}/api/{self.org}/{tool}', data=json.dumps(args).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.token, 'X-Lobu-Client': 'lobu-cli'})
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)

    def _item(self, row, full=False):
        meta = row.get('metadata') or {}
        if meta.get('agent_id') != self.scope:
            raise RuntimeError('Lobu returned a memory outside the frozen scope')
        return item(meta.get('source_interaction_id'), row.get('payload_text') or row.get('text_content'), meta, full)

    def search(self, query, limit):
        from adapters.lobu_search import search_events
        return [self._item(row) for row in search_events(self.call, query, self.scope, limit)]

    def read(self, ids):
        wanted = [self.event_ids[i] for i in ids if i in self.event_ids]
        if not wanted:
            return []
        rows = self.call('read_knowledge', {'content_ids': wanted, 'agent_id': self.scope, 'limit': len(wanted)}).get('content', [])
        found = {str(r['metadata'].get('source_interaction_id')): self._item(r, full=True) for r in rows}
        return [found[i] for i in ids if i in found]


class LobuSQLBackend:
    """Remote, not stored: Lobu `query_sql` pushdown to an external database through a connection.

    Nothing is copied into Lobu. Search reduces the query to lowercase word
    tokens (so no agent text is spliced into SQL) and ranks with the external
    full-text index; read returns full text and hash-checks it, so a result-cell
    cap can never silently truncate evidence.
    """

    def __init__(self, config):
        self.base, self.org, self.token = config['base_url'], config['org'], config['token']
        self.connection, self.persona = config['connection'], config['persona']
        if not re.fullmatch(r'[a-z]+', self.persona):
            raise ValueError('Invalid persona')

    def sql(self, statement, limit):
        request = urllib.request.Request(f'{self.base}/api/{self.org}/query_sql',
            data=json.dumps({'sql': statement, 'connection': self.connection, 'limit': limit}).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.token, 'X-Lobu-Client': 'lobu-cli'})
        with urllib.request.urlopen(request, timeout=60) as response:
            result = json.load(response)
        if result.get('error') or result.get('has_more'):
            raise RuntimeError(f'query_sql failed or was partial: {result.get("error")}')
        return result['rows']

    def search(self, query, limit):
        tokens = list(dict.fromkeys(re.findall(r'[a-z0-9]+', query.lower())))[:24]
        if not tokens:
            return []
        expression = ' | '.join(tokens)
        rows = self.sql("SELECT id, narrative_time, left(text, %d) AS text, length(text) > %d AS truncated "
                        "FROM messages, to_tsquery('english', '%s') q WHERE persona = '%s' AND tsv @@ q "
                        "ORDER BY ts_rank_cd(tsv, q) DESC, id LIMIT %d" % (MAX_CHARS, MAX_CHARS, expression, self.persona, limit), limit)
        return [{'id': r['id'], 'narrative_time': r['narrative_time'], 'text': r['text'], 'truncated': bool(r['truncated'])} for r in rows]

    def read(self, ids):
        ids = [i for i in ids if re.fullmatch(r'[A-Za-z0-9_-]+', i)]
        if not ids:
            return []
        rows = self.sql("SELECT id, narrative_time, text, md5(text) AS digest FROM messages WHERE persona = '%s' AND id IN (%s)"
                        % (self.persona, ','.join("'%s'" % i for i in ids)), len(ids))
        found = {}
        for r in rows:
            if hashlib.md5(r['text'].encode()).hexdigest() != r['digest']:
                raise RuntimeError('query_sql returned a truncated or altered memory')
            found[r['id']] = item(r['id'], r['text'], {'narrative_time': r['narrative_time']}, full=True)
        return [found[i] for i in ids if i in found]


class LobuDeviceSQLiteBackend:
    def __init__(self, config):
        path = Path(__file__).resolve().parents[1] / 'scripts' / 'ontology-benchmark.py'
        spec = importlib.util.spec_from_file_location('ontology_client', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.client = module.Client(config['base_url'])
        self.connection_id = config['connection_id']
        self.operations = config['operations']

    def _execute(self, action, inputs):
        result = self.client.call('operations.execute', {
            'connection_id': self.connection_id,
            'operation_key': self.operations[action],
            'input': inputs,
        })
        output = result.get('output')
        if result.get('status') != 'completed' or not isinstance(output, dict) or not isinstance(output.get('memories'), list):
            raise RuntimeError(f'Device SQLite {action} did not return a complete response')
        return output['memories']

    def search(self, query, limit):
        return self._execute('search', {'query': query, 'limit': limit})

    def read(self, ids):
        return self._execute('read', {'ids': ids})


def main(config):
    backend = {'fts': FTSBackend, 'lobu': LobuBackend, 'lobu-sql': LobuSQLBackend,
               'lobu-device-sqlite': LobuDeviceSQLiteBackend}[config['kind']](config)
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.headers.get('Authorization') != 'Bearer ' + token:
                self.send_error(403)
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                args = body.get('arguments') or {}
                if body['name'] == 'search':
                    query = args.get('query')
                    limit = int(args.get('limit', 8))
                    if not isinstance(query, str) or not query.strip() or not 1 <= limit <= 10:
                        result = {'error': 'search needs a non-empty query and limit between 1 and 10'}
                    else:
                        result = {'memories': backend.search(query, limit)}
                elif body['name'] == 'read':
                    ids = args.get('ids')
                    if not isinstance(ids, list) or not 1 <= len(ids) <= 10 or not all(isinstance(i, str) for i in ids):
                        result = {'error': 'read needs 1-10 string ids'}
                    else:
                        result = {'memories': backend.read(ids)}
                else:
                    raise ValueError('Unknown memory tool')
                payload = json.dumps(result, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception:  # noqa: BLE001 - surfaced to the runtime as a failed tool call
                self.send_error(500, 'Memory tool failed')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'token': token, 'tools': TOOLS}), flush=True)
    try:
        sys.stdin.read()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main(json.loads(sys.stdin.readline()))
