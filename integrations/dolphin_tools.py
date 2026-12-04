"""DolphinBench participants where the agent searches memory itself through tools.

The one-shot arms inject the top-k memories retrieved for the raw user request.
These arms inject nothing; the agent gets read-only `memory_search` and
`memory_read` tools over the same frozen store and decides what to look up
(integrations/opencode_dolphin_tools_runtime.py, memory_bridge.py).

`memory_from` reuses a completed run's frozen memory instead of ingesting
again: the ingest stage copies store files (SQLite) or the write ledger (Lobu;
the scope tag is copied at construction), and re-verifies the source
checkpoint against the actual store before any test runs. Memory stays read-only: the tools only search and read,
and the checkpoint is re-checked before and after every test.
"""
from __future__ import annotations
import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
import shutil
import subprocess

from integrations.dolphin_lobu import LobuMemoryHarness
from integrations.dolphinbench import BenchmarkHarness
from integrations.event_store import EventStore
from integrations.memory_bridge import LobuDeviceSQLiteBackend, item

PERSONAS = ('morgan', 'alex', 'riley')
REPO = Path(__file__).resolve().parents[1]
TOOL_FILES = ('opencode_dolphin_tools_runtime.py', 'memory_bridge.py', 'opencode-recorder-tools/index.ts')
DIGEST_SQL = ("SELECT count(*) AS events, md5(coalesce(string_agg(id || ':' || md5(text), ',' ORDER BY id), '')) AS digest "
              "FROM messages WHERE persona = '%s'")


def _check_runtime(options):
    if any(Path(value).name == 'opencode_dolphin_tools_runtime.py' for value in options['runtime_argv']):
        if os.environ.get('DOLPHIN_MODEL') != options['runtime_identity'].get('model'):
            raise ValueError('DOLPHIN_MODEL differs from the advertised runtime identity')
        version = subprocess.check_output(['opencode', '--version'], text=True).strip()
        if version != options['runtime_identity'].get('opencode'):
            raise ValueError('OpenCode version differs from the advertised runtime identity')


def _copy_memory(source_root, target_root, names):
    target_root.mkdir(parents=True, exist_ok=True)
    for name in names:
        source, target = source_root / name, target_root / name
        if target.exists() or not source.exists():
            continue
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns('usage'))
        else:
            shutil.copyfile(source, target)


def _memory_source(options):
    source = options.get('memory_from')
    return str(REPO / source) if source and source.startswith('./') else source


class _ToolsMixin:
    memory_from = None

    def _search(self, request, readonly):
        return []  # nothing pre-injected: memory is reachable only through the tools

    def _tools_identity(self, value, name):
        here = Path(__file__).parent
        value.update(adapter=name, memory_access='tools', memory_from=self.memory_from,
                     tools_sha256={f: hashlib.sha256((here / f).read_bytes()).hexdigest() for f in (*TOOL_FILES, 'dolphin_tools.py')})
        return value


class FTSToolsHarness(_ToolsMixin, BenchmarkHarness):
    def __init__(self, options, work_dir):
        _check_runtime(options)
        super().__init__(options, work_dir)
        self.memory_from = _memory_source(options)
        os.environ['BENCH_MEMORY_BACKENDS'] = json.dumps(
            {p: {'kind': 'fts', 'path': str(self.root / p / 'events.sqlite')} for p in PERSONAS})

    def adopt_memory(self):
        _copy_memory(Path(self.memory_from) / 'benchmark-raw-fts', self.root, PERSONAS)

    def identity(self):
        return self._tools_identity(super().identity(), 'benchmark-raw-fts-tools-v1')


class LobuToolsHarness(_ToolsMixin, LobuMemoryHarness):
    def __init__(self, options, work_dir):
        _check_runtime(options)
        self.memory_from = _memory_source(options)
        if self.memory_from:
            # The scope tag must exist before the base class reads or creates it.
            # It is not run evidence; persona files are adopted by the ingest stage.
            _copy_memory(Path(self.memory_from) / 'benchmark-lobu-events',
                         Path(work_dir) / 'benchmark-lobu-events', ('scope-tag.txt',))
        super().__init__(options, work_dir)
        client = self.client()
        os.environ['BENCH_MEMORY_BACKENDS'] = json.dumps({p: {
            'kind': 'lobu', 'base_url': client.base, 'org': client.org, 'token': client.token,
            'scope': self.scope(p), 'ledger': str(self._ledger(p))} for p in PERSONAS})

    def adopt_memory(self):
        _copy_memory(Path(self.memory_from) / 'benchmark-lobu-events', self.root, PERSONAS)

    def identity(self):
        return self._tools_identity(super().identity(), 'benchmark-lobu-events-tools-v1')


class RemoteSQLToolsHarness(_ToolsMixin, BenchmarkHarness):
    """Remote, not stored: memory stays in an external database; the agent's tools
    query it live through Lobu `query_sql` connection pushdown. The checkpoint is
    a digest the external database computes through the same pushdown."""
    external_memory = True

    def __init__(self, options, work_dir):
        _check_runtime(options)
        super().__init__(options, work_dir)
        self.root = Path(work_dir) / 'benchmark-remote-sql'
        import importlib.util
        spec = importlib.util.spec_from_file_location('ontology_client', Path(__file__).parents[1] / 'scripts/ontology-benchmark.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.client = module.Client(options['base_url'])
        self.connection = options['connection']
        os.environ['BENCH_MEMORY_BACKENDS'] = json.dumps({p: {
            'kind': 'lobu-sql', 'base_url': self.client.base, 'org': self.client.org, 'token': self.client.token,
            'connection': self.connection, 'persona': p} for p in PERSONAS})

    def _digest(self, persona):
        if persona not in PERSONAS:
            raise ValueError('Unknown persona')
        result = self.client.post('/api/' + self.client.org + '/query_sql',
                                  {'sql': DIGEST_SQL % persona, 'connection': self.connection, 'limit': 1})
        if result.get('error') or len(result.get('rows', [])) != 1:
            raise RuntimeError(f'External checkpoint query failed: {result.get("error")}')
        row = result['rows'][0]
        return {'connection': self.connection, 'persona': persona, 'events': int(row['events']), 'digest': row['digest']}

    def freeze(self, persona):
        checkpoint = self._digest(persona)
        path = self._frozen_path(persona)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and json.loads(path.read_text()) != checkpoint:
            raise ValueError('Previously frozen memory changed')
        path.write_text(json.dumps(checkpoint))
        return checkpoint

    def verify_checkpoint(self, persona, checkpoint):
        path = self._frozen_path(persona)
        if not path.exists() or json.loads(path.read_text()) != checkpoint or self._digest(persona) != checkpoint:
            raise ValueError('External memory missing or changed')

    def identity(self):
        value = self._tools_identity(super().identity(), 'benchmark-remote-sql-tools-v1')
        value.update(connection=self.connection, base_url=self.options['base_url'], lobu_runtime=self.options.get('runtime_ref'))
        return value


class DeviceSQLiteToolsHarness(_ToolsMixin, BenchmarkHarness):
    external_memory = True

    def __init__(self, options, work_dir):
        _check_runtime(options)
        super().__init__(options, work_dir)
        self.root = Path(work_dir) / 'benchmark-device-sqlite'
        self.memory_from = _memory_source(options)
        if not self.memory_from:
            raise ValueError('Set memory_from to the original frozen SQLite control run')
        self.backends = {}
        for persona, target in options['device_targets'].items():
            if persona not in PERSONAS or type(target.get('connection_id')) is not int or target['connection_id'] < 1:
                raise ValueError('Each device target needs a known persona and a discovered numeric connection id')
            operations = target.get('operations', {})
            if set(operations) != {'search', 'read'} or not all(isinstance(op, str) and op for op in operations.values()):
                raise ValueError('Copy the search and read operation keys from operations.listAvailable')
            self.backends[persona] = {'kind': 'lobu-device-sqlite', 'base_url': options['base_url'],
                                      'connection_id': target['connection_id'], 'operations': operations}
        if not self.backends:
            raise ValueError('Configure at least one persona device target')
        os.environ['BENCH_MEMORY_BACKENDS'] = json.dumps(self.backends)

    def _source_store(self, persona):
        if persona not in self.backends:
            raise ValueError(f'No SQLite device connection for {persona}')
        path = Path(self.memory_from) / 'benchmark-raw-fts' / persona / 'events.sqlite'
        store = EventStore(path, readonly=True)
        checkpoint = json.loads((Path(self.memory_from) / 'checkpoints' / f'{persona}.json').read_text())
        if store.checkpoint() != checkpoint:
            raise ValueError('The original SQLite control no longer matches its checkpoint')
        return store, checkpoint

    def freeze(self, persona):
        store, checkpoint = self._source_store(persona)
        with closing(store.connect()) as db:
            sample = db.execute('SELECT id, text, metadata FROM events ORDER BY rowid LIMIT 1').fetchone()
        if sample is None:
            raise ValueError('Cannot verify a device connection against an empty control store')
        key, text, metadata = sample
        backend = LobuDeviceSQLiteBackend(self.backends[persona])
        if backend.read([key]) != [item(key, text, json.loads(metadata), full=True)]:
            raise ValueError('The device connection did not return the expected memory from the control file')
        path = self._frozen_path(persona)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and json.loads(path.read_text()) != checkpoint:
            raise ValueError('The existing device checkpoint differs from the control store')
        path.write_text(json.dumps(checkpoint))
        return checkpoint

    def verify_checkpoint(self, persona, checkpoint):
        path = self._frozen_path(persona)
        if not path.is_file() or json.loads(path.read_text()) != checkpoint or self._source_store(persona)[1] != checkpoint:
            raise ValueError('The original SQLite control checkpoint changed')

    def identity(self):
        value = self._tools_identity(super().identity(), 'benchmark-device-sqlite-tools-v1')
        connector = REPO / 'fixtures' / 'ontology' / 'connectors' / 'local-sqlite-memory.connector.ts'
        value.update(device_targets=self.options['device_targets'], lobu_runtime=self.options.get('runtime_ref'),
                     connector_sha256=hashlib.sha256(connector.read_bytes()).hexdigest())
        return value
