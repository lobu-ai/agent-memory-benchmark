"""DolphinBench native participant adapter with a durable raw-event FTS control.

The supplied runtime command owns its agent loop and the supplied app MCP
connection. It receives no controller paths, grading specs or test labels. It
must return full actual model messages/tools/settings and API usage, plus a
reported cost covering retries and auxiliary calls. OpenCode CLI session exports
alone are insufficient for an official submission; see docs/upstream-benchmarks.md.
"""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import Path
import subprocess
import time

from harness.adapter import InteractionRecord
from harness.submission import check_messages, check_settings
from integrations.event_store import EventStore


class BenchmarkHarness:
    def __init__(self, options, work_dir):
        self.options = dict(options)
        self.root = Path(work_dir) / 'benchmark-raw-fts'
        argv = options['runtime_argv']
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise ValueError('runtime_argv must be a non-empty string array')
        repo = Path(__file__).resolve().parents[1]
        self.argv = [str(repo / value) if value.startswith('./') else value for value in argv]
        executable = Path(self.argv[0])
        if not executable.is_absolute() or not executable.is_file():
            raise ValueError('Use an absolute runtime executable path or a ./ path relative to the benchmark repository')
        if not isinstance(options.get('runtime_identity'), dict) or not options['runtime_identity']:
            raise ValueError('Pin model/runtime versions in runtime_identity')
        if any(Path(value).resolve() == Path(__file__).with_name('opencode_dolphin_runtime.py').resolve() for value in self.argv):
            import os
            if os.environ.get('DOLPHIN_MODEL') != options['runtime_identity'].get('model'):
                raise ValueError('DOLPHIN_MODEL differs from the advertised runtime identity')
            version = subprocess.check_output(['opencode', '--version'], text=True).strip()
            if version != options['runtime_identity'].get('opencode'):
                raise ValueError('OpenCode version differs from the advertised runtime identity')
        self.mode = options.get('mode', 'fts')
        self.top_k = int(options.get('top_k', 8))
        if self.mode not in {'fts', 'empty', 'full'} or not 0 < self.top_k <= 1000:
            raise ValueError('Invalid retrieval mode or top_k')

    def identity(self):
        return {'adapter': 'benchmark-raw-fts-v1', 'runtime': self.options['runtime_identity'],
                'runtime_executable_sha256': hashlib.sha256(Path(self.argv[0]).read_bytes()).hexdigest(),
                'mode': self.mode, 'top_k': self.top_k,
                'adapter_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'store_sha256': hashlib.sha256(Path(__file__).with_name('event_store.py').read_bytes()).hexdigest(),
                'opencode_dependencies_sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in [Path(__file__).with_name('mcp_bridge.py'), Path(__file__).with_name('opencode-recorder') / 'index.ts',
                              Path(__file__).with_name('opencode_env.py')]},
                'opencode_isolated': __import__('integrations.opencode_env', fromlist=['isolated']).isolated(),
                'runtime_file_sha256': {str(i): hashlib.sha256(Path(value).read_bytes()).hexdigest()
                    for i, value in enumerate(self.argv) if Path(value).is_absolute() and Path(value).is_file()}}


    def _store(self, persona, readonly=False):
        if persona not in {'morgan', 'alex', 'riley'}:
            raise ValueError('Unknown persona')
        return EventStore(self.root / persona / 'events.sqlite', readonly=readonly)

    def freeze(self, persona):
        attempts = list((self.root / 'usage' / 'ingestion' / persona).glob('*.json'))
        if any(json.loads(path.read_text()).get('status') != 'complete' for path in attempts):
            raise ValueError('Cannot freeze memory with unresolved ingestion attempts')
        store = self._store(persona)
        checkpoint = store.checkpoint()
        path = store.path.parent / 'frozen.json'
        if path.exists() and json.loads(path.read_text()) != checkpoint:
            raise ValueError('Previously frozen memory changed')
        path.write_text(json.dumps(checkpoint))
        return checkpoint

    def verify_checkpoint(self, persona, checkpoint):
        store = self._store(persona, readonly=True)
        path = store.path.parent / 'frozen.json'
        if not path.exists() or json.loads(path.read_text()) != checkpoint or store.checkpoint() != checkpoint:
            raise ValueError('Frozen memory missing or changed')

    def _frozen_path(self, persona):
        if persona not in {'morgan', 'alex', 'riley'}:
            raise ValueError('Unknown persona')
        return self.root / persona / 'frozen.json'

    def _search(self, request, readonly):
        return self._store(request.persona, readonly=readonly).search(
            request.dated_message, self.top_k, mode=self.mode)

    def _append(self, request, text, metadata):
        self._store(request.persona).append(request.interaction_id, text, metadata)

    @staticmethod
    def _snapshot_apps(apps):
        # Harness-owned retry: each attempt starts from the app state the runner prepared.
        env = apps.get('env', {})
        return {env[key]: (Path(env[key]).read_bytes() if Path(env[key]).exists() else None)
                for key in ('DOLPHINBENCH_STATE_PATH', 'DOLPHINBENCH_LOG_PATH') if key in env}

    @staticmethod
    def _restore_apps(apps, snapshot):
        for name, content in snapshot.items():
            path = Path(name)
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)

    def run_interaction(self, request):
        if not request.fresh_session:
            raise ValueError('DolphinBench requires a fresh session')
        readonly = request.phase == 'tests'
        if request.phase not in {'ingestion', 'tests'}:
            raise ValueError('Unknown phase')
        frozen = self._frozen_path(request.persona)
        if readonly:
            self.verify_checkpoint(request.persona, json.loads(frozen.read_text()))
        elif frozen.exists():
            raise PermissionError('Ingestion after freeze is blocked')
        context = self._search(request, readonly)
        payload = {'version': 1, 'message': request.dated_message, 'fresh_session': True,
                   'memory_context': context, 'apps': request.apps}
        import re
        if not re.fullmatch(r'[A-Za-z0-9_-]+', request.interaction_id):
            raise ValueError('Unsafe interaction identifier')
        attempt = self.root / 'usage' / request.phase / request.persona / f'{request.interaction_id}.json'
        attempt.parent.mkdir(parents=True, exist_ok=True)
        # An uncertain call may have incurred cost or actions. Never auto-repeat
        # across processes: a leftover record must be reconciled by hand.
        with attempt.open('x') as stream:
            json.dump({'status': 'inflight', 'cost_usd': None}, stream)
        started = time.perf_counter()
        failed, spent = [], 0.0
        max_attempts = int(self.options.get('max_attempts', 1))
        import tempfile
        for number in range(1, max_attempts + 1):
            snapshot = self._snapshot_apps(request.apps)
            # cwd contains no controller evidence; runtime may only expose the
            # supplied app tools and retrieved context to its model.
            with tempfile.TemporaryDirectory(prefix='dolphin-agent-') as cwd:
                result = subprocess.run(self.argv, input=json.dumps(payload), text=True,
                    capture_output=True, cwd=cwd, timeout=self.options.get('timeout_seconds', 180))
            if result.returncode == 3:
                report = json.loads(result.stdout)
                failed.append({'attempt': number, 'error': report['error'],
                               'capture_dir': report['capture_dir'], 'cost_usd': report['cost_usd']})
                attempt.write_text(json.dumps({'status': 'inflight', 'cost_usd': None, 'failed_attempts': failed}))
                if report['cost_usd'] is None:
                    raise ValueError('A failed attempt has unknown cost; reconcile before retrying')
                spent += report['cost_usd']
                self._restore_apps(request.apps, snapshot)
                continue
            if result.returncode != 0:
                raise subprocess.CalledProcessError(result.returncode, self.argv, result.stdout, result.stderr)
            break
        else:
            attempt.write_text(json.dumps({'status': 'failed', 'cost_usd': spent, 'failed_attempts': failed}))
            raise RuntimeError(f'All {max_attempts} runtime attempts failed: {failed[-1]["error"][:300]}')
        response = json.loads(result.stdout)
        cost = response.get('cost_usd')
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            raise ValueError('Runtime must report complete finite nonnegative cost_usd')
        cost += spent
        # Preserve cost even if later trace validation fails.
        attempt.write_text(json.dumps({'status': 'returned', 'cost_usd': cost, 'failed_attempts': failed}))
        if response.get('capture_complete') is not True:
            raise ValueError('Runtime lacks complete model-input capture; not submission ready')
        settings, messages = response['settings'], response['messages']
        check_settings(settings, 'runtime settings')
        check_messages(messages, 'runtime messages')
        if readonly:
            self.verify_checkpoint(request.persona, json.loads(frozen.read_text()))
        else:
            # Raw memory includes observations and actions from ingestion, not
            # merely the user's request. Exclude system/retrieved context to
            # avoid recursively copying prior memory into every event.
            # Per-call request settings (full tool schemas) and usage are
            # accounting evidence, not conversation content: storing them made
            # every memory carry ~30k characters of identical schema text.
            transcript = [{key: value for key, value in message.items() if key not in ('settings', 'usage')}
                          for message in messages if message['role'] != 'system']
            self._append(request, json.dumps(transcript, ensure_ascii=False),
                         {'narrative_time': request.narrative_time,
                          'source_interaction_id': request.interaction_id, 'phase': 'ingestion'})
        attempt.write_text(json.dumps({'status': 'complete', 'cost_usd': cost, 'failed_attempts': failed}))
        return InteractionRecord(settings=settings, messages=messages, attempts=failed,
            duration_ms=(time.perf_counter() - started) * 1000)

    def total_cost_usd(self, phase):
        if phase not in {'ingestion', 'tests'}:
            raise ValueError('Unknown phase')
        files = list((self.root / 'usage' / phase).glob('*/*.json'))
        if not files:
            raise ValueError('No completed runtime accounting for phase')
        records = [json.loads(path.read_text()) for path in files]
        if any(row['status'] != 'complete' for row in records):
            raise ValueError('Incomplete runtime attempts require reconciliation; costs cannot be totaled')
        return math.fsum(row['cost_usd'] for row in records)
