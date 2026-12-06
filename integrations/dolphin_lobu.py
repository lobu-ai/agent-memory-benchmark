"""DolphinBench participant whose memory lives in a disposable Lobu install.

Same agent runtime, prompt, interaction flow and top-k as the SQLite FTS
control (integrations.dolphinbench); only the memory store differs:

- write: each ingestion transcript is one append-only Lobu event (save_memory)
  in a persona-private agent scope, with an idempotency key and the narrative
  time as occurred_at;
- read: public search_memory ranking (Lobu's own text + vector retrieval),
  then exact-ID expansion so the agent sees complete transcripts;
- freeze: wait until every event has a completed public indexing receipt, then
  record a provider-side digest (count, max id, md5 over id/payload hashes)
  computed by public SQL. Tests re-check that digest before and after each
  interaction, and tests have no memory-write path at all.

Only loopback Lobu installs are accepted (scripts/ontology-benchmark.py).
"""
from __future__ import annotations
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.request

from integrations.dolphinbench import BenchmarkHarness
from adapters.lobu_ready import wait_indexed
from adapters.lobu_search import search_events

ROOT = Path(__file__).resolve().parents[1]
_PERSONAS = {'morgan', 'alex', 'riley'}


class LobuMemoryHarness(BenchmarkHarness):
    def __init__(self, options, work_dir):
        super().__init__(options, work_dir)
        self.root = Path(work_dir) / 'benchmark-lobu-events'
        self.root.mkdir(parents=True, exist_ok=True)
        if self.mode != 'fts':
            raise ValueError('The Lobu arm always uses Lobu search; leave mode at fts')
        self.base_url = options['base_url']
        self.index_wait = float(options.get('index_wait_seconds', 21600))
        self.lock = threading.Lock()
        self._client = None
        # A durable random run tag keeps scopes disjoint from any other run on
        # the same install, and stable across resumed processes.
        tag_path = self.root / 'scope-tag.txt'
        if not tag_path.exists():
            import secrets
            tag_path.write_text(secrets.token_hex(8))
        self.tag = tag_path.read_text().strip()

    def identity(self):
        value = super().identity()
        value.update(adapter='benchmark-lobu-events-v1', base_url=self.base_url,
                     lobu_runtime=self.options.get('runtime_ref'),
                     lobu_adapter_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                          for p in [Path(__file__), ROOT / 'adapters/lobu_search.py',
                                                    ROOT / 'adapters/lobu_ready.py']})
        return value

    # --- transport -----------------------------------------------------
    def client(self):
        with self.lock:
            if self._client is None:
                spec = importlib.util.spec_from_file_location('ontology_client', ROOT / 'scripts/ontology-benchmark.py')
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self._client = module.Client(self.base_url)
            return self._client

    def call(self, tool, args, attempts=4):
        client = self.client()
        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(f'{client.base}/api/{client.org}/{tool}', data=json.dumps(args).encode(),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + client.token,
                         'X-Lobu-Client': 'lobu-cli'})
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode('utf-8', 'replace')[:500]
                # Writes carry idempotency keys and reads are side-effect free,
                # so transient server errors are safe to retry.
                if exc.code < 500 or attempt == attempts:
                    raise RuntimeError(f'Lobu {tool} failed ({exc.code}): {body}') from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == attempts:
                    raise RuntimeError(f'Lobu {tool} request failed: {exc}') from exc
            time.sleep(2 * attempt)

    def scope(self, persona):
        if persona not in _PERSONAS:
            raise ValueError('Unknown persona')
        return f'dolphin-{self.tag}-{persona}'

    def _ledger(self, persona):
        return self.root / persona / 'writes.jsonl'

    def _frozen_path(self, persona):
        if persona not in _PERSONAS:
            raise ValueError('Unknown persona')
        return self.root / persona / 'frozen.json'

    # --- memory hooks used by BenchmarkHarness.run_interaction ----------
    def _search(self, request, readonly):
        if not readonly and self._frozen_path(request.persona).exists():
            raise PermissionError('Ingestion after freeze is blocked')
        scope = self.scope(request.persona)
        rows = search_events(self.call, request.dated_message, scope, self.top_k)
        context = []
        for row in rows:
            meta = row.get('metadata') or {}
            text = row.get('payload_text') or row.get('text_content') or ''
            if meta.get('agent_id') != scope or not meta.get('source_interaction_id') or not text:
                raise RuntimeError('Lobu returned an out-of-scope or empty memory')
            # Identical item shape to the SQLite control's memory_context.
            context.append({'id': meta['source_interaction_id'], 'text': text,
                            'metadata': {key: meta.get(key) for key in ('narrative_time', 'source_interaction_id', 'phase')}})
        return context

    def _append(self, request, text, metadata):
        if self._frozen_path(request.persona).exists():
            raise PermissionError('Memory is frozen')
        scope = self.scope(request.persona)
        args = {'content': text, 'semantic_type': 'fact',
                'metadata': {'agent_id': scope, **metadata},
                'idempotency_key': hashlib.sha256(f'{scope}:{request.interaction_id}'.encode()).hexdigest()}
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}([T ][0-9:.]+Z?)?', str(request.narrative_time or '')):
            args['occurred_at'] = str(request.narrative_time).replace(' ', 'T')
        saved = self.call('save_memory', args)
        if not isinstance(saved, dict) or not isinstance(saved.get('id'), int) or saved.get('created') is False:
            raise RuntimeError('Lobu did not create a new durable event')
        ledger = self._ledger(request.persona)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open('a') as stream:
            stream.write(json.dumps({'event_id': saved['id'], 'args': args}) + '\n')

    # --- freeze / verification ------------------------------------------
    def _digest(self, persona):
        scope = self.scope(persona)
        client = self.client()
        sql = ("SELECT count(*) AS events, max(id) AS max_id, md5(coalesce(string_agg(id::text || ':' || "
               "md5(coalesce(payload_text, '')) || ':' || coalesce(supersedes_event_id::text, ''), ',' ORDER BY id), '')) "
               "AS digest FROM events WHERE metadata->>'agent_id' = '" + scope + "'")
        # Read-only, so a timed-out digest (the query scans every event under
        # load) is safe to repeat.
        for attempt in range(1, 5):
            try:
                result = client.post('/api/' + client.org + '/query_sql', {'sql': sql, 'limit': 1})
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == 4:
                    raise RuntimeError(f'Checkpoint query failed: {exc}') from exc
            else:
                if 'timeout' not in str(result.get('error') or '').lower() or attempt == 4:
                    break
            time.sleep(5 * attempt)
        if result.get('error') or result.get('has_more') or len(result.get('rows', [])) != 1:
            raise RuntimeError(f'Checkpoint query failed: {result.get("error")}')
        row = result['rows'][0]
        return {'scope': scope, 'events': int(row['events']), 'max_id': row['max_id'], 'provider_digest': row['digest']}

    def freeze(self, persona):
        attempts = list((self.root / 'usage' / 'ingestion' / persona).glob('*.json'))
        if any(json.loads(path.read_text()).get('status') != 'complete' for path in attempts):
            raise ValueError('Cannot freeze memory with unresolved ingestion attempts')
        writes = [json.loads(line) for line in self._ledger(persona).read_text().splitlines()]
        indexing = wait_indexed(self.call, [(row['args'], row['event_id']) for row in writes], self.index_wait)
        checkpoint = {**self._digest(persona), 'indexing': indexing}
        if checkpoint['events'] != len(writes) or (attempts and checkpoint['events'] != len(attempts)):
            raise ValueError('Lobu scope does not match the recorded ingestion writes')
        path = self._frozen_path(persona)
        if path.exists() and json.loads(path.read_text()) != checkpoint:
            raise ValueError('Previously frozen memory changed')
        path.write_text(json.dumps(checkpoint))
        return checkpoint

    def verify_checkpoint(self, persona, checkpoint):
        path = self._frozen_path(persona)
        if not path.exists() or json.loads(path.read_text()) != checkpoint:
            raise ValueError('Frozen memory missing or changed')
        current = self._digest(persona)
        if any(current[key] != checkpoint[key] for key in ('scope', 'events', 'max_id', 'provider_digest')):
            raise ValueError('Lobu memory changed after freeze')
