"""Native LongMemEval-V2 Memory backend: state-level raw FTS + screenshots.

Import after adding the pinned upstream checkout to PYTHONPATH. Upstream owns
question/haystack selection, reader prompting, context limits and all grading.
"""
from __future__ import annotations
import json
from pathlib import Path
import shutil
import tempfile
import threading

from memory_modules.memory import Memory, register_memory
from memory_modules.trajectory_store import prepare_trajectory_insert
from integrations.event_store import EventStore


@register_memory
class BenchmarkFTSMemory(Memory):
    memory_type = 'benchmark_fts'

    def __init__(self, memory_params):
        super().__init__(memory_params)
        self._temporary = tempfile.TemporaryDirectory(prefix='lme-v2-memory-')
        self.root = Path(self._temporary.name)
        self.store = EventStore(self.root / 'events.sqlite')
        self.lock = threading.RLock()
        self.trajectories_root = Path(memory_params['trajectories_root_dir']).resolve() if memory_params.get('trajectories_root_dir') else None
        self.mode = str(memory_params.get('mode', 'fts'))
        self.top_k = int(memory_params.get('top_k', 8))
        self.include_images = memory_params.get('include_images', True)
        self.inserted = set()
        if self.mode not in {'fts', 'full', 'empty'} or not 0 < self.top_k <= 1000:
            raise ValueError('Invalid retrieval mode or top_k')

    def configure_runtime(self, **kwargs):
        if kwargs.get('trajectories_root_dir') is not None:
            self.trajectories_root = Path(kwargs['trajectories_root_dir']).resolve()

    def insert(self, trajectory):
        if not self.include_images:
            # Explicit text-only ablation of the public JSONL schema. Keep the
            # screenshot reference as provenance; never claim it was consumed.
            from memory_modules.trajectory_store import logical_trajectory_fingerprint_from_simplified
            states = [{
                'state_index': i, 'step': state.get('step', i), 'url': state.get('url'),
                'action': state.get('action'), 'thoughts': state.get('thought', state.get('thoughts')),
                'text': state.get('accessibility_tree', state.get('text')),
                'screenshot': state.get('screenshot'),
            } for i, state in enumerate(trajectory['states'])]
            simplified = {k: trajectory.get(k) for k in ('id', 'goal', 'outcome', 'start_url')}
            simplified.update(states=states, actions=[s['action'] for s in states if s['action']])
            logical_trajectory_fingerprint_from_simplified(simplified)  # upstream schema validation
            key = simplified['id']
            with self.lock:
                if key in self.inserted:
                    raise ValueError('Duplicate trajectory')
                for i, state in enumerate(states):
                    text = f"Goal: {simplified['goal']}\nOutcome: {simplified['outcome']}\n{json.dumps(state, ensure_ascii=False)}"
                    self.store.append(f'{key}:{i}', text, {'trajectory_id': key, 'state_index': i,
                        'screenshot_source': state['screenshot'], 'images_consumed': False})
                self.inserted.add(key)
            return
        if self.trajectories_root is None:
            raise ValueError('trajectories_root_dir runtime override required')
        prepared = prepare_trajectory_insert(trajectory, trajectories_root_dir=self.trajectories_root)
        key = prepared.trajectory_id
        with self.lock:
            if key in self.inserted:
                raise ValueError('Duplicate trajectory')
            # No gold annotations or question IDs forwarded. Canonical upstream
            # preparation validates both public trajectory representations.
            for i, (state, source) in enumerate(zip(prepared.simplified['states'], prepared.screenshot_sources, strict=True)):
                image = self.root / 'images' / f'{len(self.inserted)}-{i}{source.suffix}'
                image.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, image)
                text = json.dumps({k: v for k, v in state.items() if k != 'screenshot'}, ensure_ascii=False)
                text = f"Goal: {prepared.simplified['goal']}\nOutcome: {prepared.simplified['outcome']}\n{text}"
                self.store.append(f'{key}:{i}', text, {'image': str(image.relative_to(self.root)), 'trajectory_id': key, 'state_index': i})
            self.inserted.add(key)

    def render_source(self, source_id, text):
        # Declared uniform reader representation, applied AFTER ranking in all
        # arms. Full source storage/expansion remains unchanged.
        limit = int(self.memory_params.get('source_head_chars', 0))
        if limit < 0:
            raise ValueError('source_head_chars must be nonnegative')
        return f"source={source_id}\n{text[:limit] if limit else text}"

    def query(self, query, query_image=None):
        # This declared lexical baseline does not embed the query screenshot.
        # Retrieved state screenshots remain available to the shared reader.
        with self.lock:
            rows = self.store.search(query, self.top_k, mode=self.mode)
        result = []
        for row in rows:
            result.append({'type': 'text', 'value': self.render_source(row['id'], row['text'])})
            if self.include_images:
                result.append({'type': 'image', 'value': str(self.root / row['metadata']['image'])})
        return result

    def post_query_hook(self, *, query, query_image, memory_context):
        # Native hook runs before token truncation. This inventory is grading
        # metadata only: it never enters reader messages or changes retrieval.
        import hashlib
        import re
        sources = []
        for item in memory_context:
            if item['type'] != 'text':
                continue
            text = item['value']
            match = re.match(r'^source=([a-zA-Z0-9_-]+:[0-9]+)\n', text)
            if match:
                sources.append({'source_id': match[1], 'characters': len(text),
                    'sha256': hashlib.sha256(text.encode()).hexdigest()})
        return {'remote_indexing': getattr(self, 'index_ready', None), 'source_head_chars': int(self.memory_params.get('source_head_chars', 0)), 'retrieval_inventory': sources, 'items_before_budget': len(memory_context),
            'retrieval_recall': None, 'recall_note': 'Source relevance labels were not used; answer accuracy is not retrieval recall'}

    def _save_backend(self, output_dir):
        with self.lock:
            shutil.copyfile(self.store.path, output_dir / 'events.sqlite')
            if (self.root / 'images').exists():
                shutil.copytree(self.root / 'images', output_dir / 'images', dirs_exist_ok=True)
            import hashlib
            images = {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in (self.root / 'images').glob('*')}
            (output_dir / 'state.json').write_text(json.dumps({'inserted': sorted(self.inserted), 'checkpoint': self.store.checkpoint(), 'images': images}))

    def _load_backend(self, input_dir):
        state = json.loads((input_dir / 'state.json').read_text())
        shutil.copyfile(input_dir / 'events.sqlite', self.store.path)
        if (input_dir / 'images').exists():
            shutil.copytree(input_dir / 'images', self.root / 'images', dirs_exist_ok=True)
        if self.store.checkpoint() != state['checkpoint']:
            raise ValueError('Saved memory checkpoint changed')
        import hashlib
        for name, fingerprint in state['images'].items():
            image = self.root / name
            if not image.is_file() or hashlib.sha256(image.read_bytes()).hexdigest() != fingerprint:
                raise ValueError('Saved screenshot checkpoint changed')
        self.inserted = set(state['inserted'])


@register_memory
class BenchmarkCommandMemory(BenchmarkFTSMemory):
    """Invoke public-API Lobu/raw/facts/hybrid JSONL adapters.

    External state snapshots are deliberately unsupported: a label or replayed
    ingest is not a verified checkpoint of the remote memory service.
    """
    memory_type = 'benchmark_command'

    def __init__(self, memory_params):
        super().__init__(memory_params)
        self.client = None
        import uuid
        self.scope = uuid.uuid4().hex
        self.index_ready = None

    def _client(self):
        if self.client is None:
            from integrations.command_client import CommandClient
            self.client = CommandClient(self.memory_params['argv'], float(self.memory_params.get('timeout_seconds', 300)))
            import atexit
            atexit.register(self.client.close)
            self.client.call('reset', self._context())
            self.client.call('setup', self._context())
        return self.client

    def _context(self):
        return {'runId': self.scope, 'trialIndex': 0, 'suite': {
            'id': 'longmemeval-v2', 'version': 'native', 'entityTypes': [
                {'slug': 'bench_memory_subject', 'name': 'Benchmark Memory Subject',
                 'eventKinds': {'conversation_session': {'description': 'Trajectory state'}}}]}}

    def insert(self, trajectory):
        with self.lock:
            super().insert(trajectory)
            key = trajectory['id']
            from contextlib import closing
            with closing(self.store.connect()) as db:
                rows = db.execute('SELECT id,text,metadata FROM events ORDER BY rowid').fetchall()
            steps = [{'id': event_id, 'kind': 'memory', 'entityRefs': ['subject'],
                      'semanticType': 'conversation_session', 'content': text,
                      'metadata': {'trajectory_id': key, 'state_index': json.loads(metadata)['state_index']}}
                     for event_id, text, metadata in rows if json.loads(metadata)['trajectory_id'] == key]
            self._client().call('ingest', {**self._context(), 'scenario': {
                'id': 'haystack', 'category': 'trajectory-memory',
                'entities': [{'ref': 'subject', 'entityType': 'bench_memory_subject', 'name': 'Trajectory environment'}],
                'steps': steps}})

    def query(self, query, query_image=None):
        with self.lock:
            result = self._client().call('retrieve', {'runId': self.scope, 'trialIndex': 0,
                'scenarioId': 'haystack', 'questionId': 'opaque', 'prompt': query, 'topK': self.top_k})
            self.index_ready = result.get('indexing')
            context = []
            if result.get('contextPrefix'):
                context.append({'type': 'text', 'value': result['contextPrefix']})
            for item in result['items']:
                context.append({'type': 'text', 'value': self.render_source(item['id'], item['text'])})
                from contextlib import closing
                with closing(self.store.connect()) as db:
                    row = db.execute('SELECT metadata FROM events WHERE id=?', (item['id'],)).fetchone()
                if self.include_images and row:
                    context.append({'type': 'image', 'value': str(self.root / json.loads(row[0])['image'])})
            return context

    def save_memory(self, output_dir):
        raise NotImplementedError('External memory snapshots require provider verification')

    def _save_backend(self, output_dir):
        raise NotImplementedError('External memory snapshots need a provider-verified checkpoint; omit --save-memory')

    def _load_backend(self, input_dir):
        raise NotImplementedError('External memory snapshots are not supported')
