"""Source-preserving trajectory ontology ablation through public Lobu SDK/SQL.

Deterministically maps the published workflow schema to typed trajectory/state
records and source edges. This measures structured storage and SQL retrieval,
not LLM entity extraction or ontology inference. No labels enter this backend.
"""
import importlib.util
import json
from pathlib import Path
import re
import uuid

from memory_modules.memory import register_memory
from integrations.longmemeval_v2 import BenchmarkFTSMemory


@register_memory
class BenchmarkLobuOntology(BenchmarkFTSMemory):
    memory_type = 'benchmark_lobu_ontology'

    def __init__(self, memory_params):
        super().__init__(memory_params)
        if self.include_images:
            raise ValueError('This declared ontology ablation is text-only')
        self.retrieval = memory_params.get('retrieval', 'ontology')
        if self.retrieval not in {'ontology', 'hybrid'}:
            raise ValueError('retrieval must be ontology or hybrid')
        self.scope = uuid.uuid4().hex
        self.types = {k: f'bench-{k}-{self.scope[:12]}' for k in ('trajectory', 'state')}
        self.relationship = f'bench_has_state_{self.scope[:12]}'
        self.client = None
        self.source_hashes = {}
        self.source_lengths = {}
        self.index_writes = []
        self.index_ready = None

    def _client(self):
        if self.client is None:
            # Reuse the benchmark's audited loopback bootstrap and SDK error /
            # pending-approval checks. Never select or log a cloud credential.
            spec = importlib.util.spec_from_file_location('ontology_client', Path(__file__).parents[1] / 'scripts/ontology-benchmark.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.client = module.Client(self.memory_params['base_url'])
            for kind, slug in self.types.items():
                fields = {'scope': {'type': 'string'}, 'source_id': {'type': 'string'},
                    'text': {'type': 'string'}, 'url': {'type': 'string'},
                    'goal': {'type': 'string'}, 'outcome': {'type': ['string', 'null']}}
                if kind == 'state':
                    fields.update(trajectory_id={'type': 'string'}, state_index={'type': 'integer', 'minimum': 0},
                        action={'type': ['string', 'null']}, screenshot_source={'type': 'string'},
                        chunk_index={'type': 'integer', 'minimum': 0}, chunk_count={'type': 'integer', 'minimum': 1})
                self.client.call('entitySchema.createType', {'slug': slug, 'name': f'Benchmark {kind}',
                    'metadata_schema': {'type': 'object', 'properties': fields,
                        'required': ['scope', 'source_id', 'text']}})
            self.client.call('entitySchema.createRelType', {'slug': self.relationship, 'name': 'Has trajectory state'})
            self.client.call('entitySchema.addRule', {'slug': self.relationship,
                'source_entity_type_slug': self.types['trajectory'], 'target_entity_type_slug': self.types['state']})
        return self.client

    def _write(self, tool, args, key):
        c = self._client()
        c.calls += 1
        import urllib.error
        import urllib.request
        try:
            request = urllib.request.Request(c.base + '/api/' + c.org + '/' + tool,
                data=json.dumps(args).encode(), headers={'Content-Type': 'application/json',
                    'Authorization': 'Bearer ' + c.token, 'X-Lobu-Client': 'lobu-cli'})
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *_args, **_kwargs):
                    return None
            # Generous timeout, no automatic retry: a timed-out create may still
            # have been applied, and a blind retry could duplicate a record.
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=300) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')[:800]
            raise RuntimeError(f'Public ontology write {tool} failed ({exc.code}): {detail}') from exc
        if result.get('status') in {'pending_approval', 'denied'} or not result.get(key):
            raise RuntimeError('Ontology write was not applied')
        return result[key]

    def insert(self, trajectory):
        with self.lock:
            super().insert(trajectory)
            key = trajectory['id']
            from contextlib import closing
            with closing(self.store.connect()) as db:
                rows = db.execute('SELECT id,text,metadata FROM events ORDER BY rowid').fetchall()
            states = [{'source_id': source, 'text': text, **json.loads(meta)}
                for source, text, meta in rows if json.loads(meta)['trajectory_id'] == key]
            self._client()
            parent = self._write('manage_entity', {'action': 'create', 'entity_type': self.types['trajectory'],
                'name': key, 'slug': self.scope + '-' + key, 'metadata': {'scope': self.scope, 'source_id': key, 'text': trajectory['goal'],
                    'goal': trajectory['goal'], 'outcome': trajectory.get('outcome'), 'url': trajectory['start_url']}}, 'entity')
            for state in states:
                original = trajectory['states'][state['state_index']]
                import hashlib
                self.source_hashes[state['source_id']] = hashlib.sha256(state['text'].encode()).hexdigest()
                self.source_lengths[state['source_id']] = len(state['text'])
                chunks = [state['text'][i:i+8000] for i in range(0, len(state['text']), 8000)]
                for index, text in enumerate(chunks):
                    child = self._write('manage_entity', {'action': 'create', 'entity_type': self.types['state'],
                        'name': state['source_id'] + f' fragment {index}',
                        'slug': self.scope + '-' + state['source_id'].replace(':', '-') + f'-{index}',
                        'metadata': {'scope': self.scope, 'source_id': state['source_id'],
                            'text': text, 'trajectory_id': key, 'state_index': state['state_index'],
                            'chunk_index': index, 'chunk_count': len(chunks), 'url': original['url'],
                            'action': original.get('action'), 'screenshot_source': state['screenshot_source']}}, 'entity')
                    self._write('manage_entity', {'action': 'link', 'from_entity_id': parent['id'], 'to_entity_id': child['id'],
                        'relationship_type_slug': self.relationship, 'source': 'api'}, 'relationship')
                if self.retrieval == 'hybrid':
                    args = {'content': state['text'], 'semantic_type': 'fact',
                        'idempotency_key': self.scope + '-' + state['source_id'],
                        'entity_ids': [parent['id'], child['id']], 'metadata': {'agent_id': self.scope,
                            'benchmark_run_id': self.scope, 'benchmark_step_id': state['source_id']}}
                    result = self._client().post('/api/' + self.client.org + '/save_memory', args)
                    if not isinstance(result.get('id'), int):
                        raise RuntimeError('Hybrid event was not saved')
                    self.index_writes.append((args, result['id']))
                    self.index_ready = None

    def query(self, query, query_image=None):
        with self.lock:
            c = self._client()
            tokens = list(dict.fromkeys(re.findall(r'[a-z0-9]+', query.lower())))
            if not tokens:
                return []
            expression = ' | '.join(tokens)
            where = "entity_type = '" + self.types['state'] + "' AND metadata->>'scope' = '" + self.scope + "'"
            def sql_read(sql, limit):
                result = c.post('/api/' + c.org + '/query_sql', {'sql': sql, 'limit': limit})
                if result.get('error') or result.get('has_more'):
                    raise RuntimeError('Ontology SQL failed or returned partial coverage: ' + str(result.get('error')))
                return result['rows']
            # Public SQL has a five-second statement budget. Cover every source
            # in bounded batches, then merge absolute ts_rank_cd scores. Unlike
            # BM25 these scores do not depend on the other documents in a batch.
            # Keeping each complete state together preserves max-fragment rank.
            batches, batch, characters = [], [], 0
            for source in sorted(self.source_hashes):
                if not re.fullmatch(r'[a-zA-Z0-9_-]+:[0-9]+', source):
                    raise ValueError('Invalid source identifier')
                length = self.source_lengths.get(source, 0)
                if batch and characters + length > 1_000_000:
                    batches.append(batch)
                    batch, characters = [], 0
                batch.append(source)
                characters += length
            if batch:
                batches.append(batch)
            candidates = []
            for batch in batches:
                bounded = where + " AND metadata->>'source_id' IN (" + ','.join("'" + s + "'" for s in batch) + ')'
                sql = ("WITH candidates AS MATERIALIZED (SELECT metadata->>'source_id' AS source_id, metadata->>'text' AS text "
                    "FROM entities WHERE " + bounded + ") SELECT source_id, max(ts_rank_cd(to_tsvector('english',text),"
                    "to_tsquery('english','" + expression + "'))) AS score FROM candidates WHERE "
                    "to_tsvector('english',text) @@ to_tsquery('english','" + expression +
                    "') GROUP BY source_id ORDER BY score DESC, source_id ASC LIMIT " + str(self.top_k))
                candidates.extend(sql_read(sql, self.top_k))
            ranked = sorted(candidates, key=lambda r: (-float(r['score']), r['source_id']))[:self.top_k]
            structured = []
            for row in ranked:
                source = row['source_id']
                if not re.fullmatch(r'[a-zA-Z0-9_-]+:[0-9]+', source):
                    raise ValueError('Invalid source identifier returned by ontology query')
                ids = sql_read("SELECT id FROM entities WHERE " + where + " AND metadata->>'source_id' = '" + source +
                    "' ORDER BY (metadata->>'chunk_index')::int ASC LIMIT 500", 500)
                # Query JSON cells have size caps. Fetch each complete fragment
                # through the public record API and validate lossless assembly.
                records = [self._write('manage_entity', {'action': 'get', 'entity_id': r['id']}, 'entity')['metadata'] for r in ids]
                if (not records or any(r.get('scope') != self.scope or r.get('source_id') != source for r in records)
                        or [r['chunk_index'] for r in records] != list(range(records[0]['chunk_count']))):
                    raise RuntimeError('Incomplete or out-of-scope ontology source')
                text = ''.join(r['text'] for r in records)
                import hashlib
                if hashlib.sha256(text.encode()).hexdigest() != self.source_hashes[source]:
                    raise RuntimeError('Ontology source changed or was truncated')
                structured.append({'id': source, 'text': text})
            if self.retrieval == 'hybrid':
                from adapters.lobu_search import search_events, require_indexed
                if self.memory_params.get('require_indexed') and self.index_ready is None:
                    self.index_ready = require_indexed(
                        lambda tool, args: c.post('/api/' + c.org + '/' + tool, args),
                        self.index_writes, float(self.memory_params.get('index_wait_seconds', 300)))
                raw = search_events(lambda tool, args: c.post('/api/' + c.org + '/' + tool, args),
                    query, self.scope, self.top_k)
                if any(r.get('metadata', {}).get('benchmark_run_id') != self.scope for r in raw):
                    raise RuntimeError('Out-of-scope hybrid event')
                raw = [{'id': r['metadata']['benchmark_step_id'], 'text': r.get('payload_text') or ''}
                    for r in raw]
                scores, items = {}, {}
                for ranked in (structured, raw):
                    for rank, item in enumerate(ranked):
                        scores[item['id']] = scores.get(item['id'], 0) + 1 / (60 + rank + 1)
                        items.setdefault(item['id'], item)  # retain verified full source over a raw search snippet
                structured = [items[key] for key in sorted(scores, key=lambda key: (-scores[key], key))[:self.top_k]]
            return [{'type': 'text', 'value': self.render_source(r['id'], r['text'])} for r in structured]

    def save_memory(self, output_dir):
        raise NotImplementedError('Remote ontology snapshots require provider verification')

    _save_backend = save_memory
    _load_backend = save_memory
