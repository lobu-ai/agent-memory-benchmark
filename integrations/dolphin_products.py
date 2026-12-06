"""DolphinBench participant whose memory is a product reached through its adapter.

Same agent runtime, prompt, interaction flow and top-k as the SQLite FTS control
(integrations.dolphinbench) and the Lobu arm (integrations.dolphin_lobu); only
the memory store differs. The product is reached through the repository's
JSONL adapter (adapters/<product>_adapter.py), the same code the LongMemEval
product comparison uses, so every product gets the same public-API path:

- write: each history message is one adapter step, in history order, with the
  interaction ID as the step ID and the same text the other arms store. Steps
  go to the adapter in batches; Hindsight and Supermemory extract synchronously,
  so a returned batch is processed.
- read: the adapter's retrieve with the same dated request and top-k.
- freeze: a ledger records every delivered batch; freezing requires every
  message delivered, runs one retrieve (Letta uploads its buffered passages on
  the first one) and records the ledger digest. Tests only retrieve.

Products expose no public content digest, so the checkpoint covers the
delivered input, not the product's stored state. Ingestion resumes from the
ledger: a batch whose delivery is uncertain is sent again and the repeat is
recorded.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import threading

from integrations.command_client import CommandClient
from integrations.dolphinbench import BenchmarkHarness

ROOT = Path(__file__).resolve().parents[1]
PERSONAS = {'morgan', 'alex', 'riley'}
PRODUCTS = {'hindsight', 'letta', 'supermemory'}


class ProductMemoryHarness(BenchmarkHarness):
    resumable_append = True

    def __init__(self, options, work_dir):
        super().__init__(options, work_dir)
        self.product = options['product']
        if self.product not in PRODUCTS:
            raise ValueError(f'Unsupported product: {self.product}')
        if self.mode != 'fts':
            raise ValueError('Product arms always use the product search; leave mode at fts')
        self.root = Path(work_dir) / f'benchmark-{self.product}'
        self.root.mkdir(parents=True, exist_ok=True)
        self.batch_size = int(options.get('ingest_batch', 10))
        self.adapter_timeout = float(options.get('adapter_timeout_seconds', 1800))
        if not 1 <= self.batch_size <= 100:
            raise ValueError('ingest_batch must be between 1 and 100')
        tag_path = self.root / 'scope-tag.txt'
        if not tag_path.exists():
            import secrets
            tag_path.write_text(secrets.token_hex(8))
        self.tag = tag_path.read_text().strip()
        self._clients, self._pending, self._delivered = {}, {}, {}
        self._lock = threading.Lock()

    def identity(self):
        value = super().identity()
        adapter = ROOT / 'adapters' / f'{self.product}_adapter.py'
        value.update(adapter=f'benchmark-{self.product}-v1', product=self.product, ingest_batch=self.batch_size,
                     product_version=self.options.get('product_version'),
                     product_adapter_sha256={path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                             for path in (adapter, ROOT / 'adapters/_bench_protocol.py', Path(__file__))})
        return value

    # --- adapter --------------------------------------------------------------

    def run_id(self, persona):
        if persona not in PERSONAS:
            raise ValueError('Unknown persona')
        return f'dolphin-{self.tag}-{persona}'

    def client(self, persona):
        # One adapter process per persona, so personas never wait on each other.
        with self._lock:
            if persona not in self._clients:
                argv = self.options.get('adapter_argv') or [
                    sys.executable, str(ROOT / 'adapters' / f'{self.product}_adapter.py')]
                self._clients[persona] = CommandClient(argv, timeout=self.adapter_timeout)
                self._clients[persona].call('setup', {'runId': self.run_id(persona)})
            return self._clients[persona]

    def _ledger(self, persona):
        return self.root / persona / 'ledger.jsonl'

    def _frozen_path(self, persona):
        if persona not in PERSONAS:
            raise ValueError('Unknown persona')
        return self.root / persona / 'frozen.json'

    def _read_ledger(self, persona):
        path = self._ledger(persona)
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def delivered(self, persona):
        """Interaction IDs whose batch the product confirmed."""
        if persona not in self._delivered:
            self._delivered[persona] = {item for row in self._read_ledger(persona)
                                        if row['status'] == 'delivered' for item in row['ids']}
        return self._delivered[persona]

    def _write_ledger(self, persona, row):
        path = self._ledger(persona)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as stream:
            stream.write(json.dumps(row, sort_keys=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    # --- memory hooks used by BenchmarkHarness and raw ingestion --------------

    def _append(self, request, text, metadata):
        if self._frozen_path(request.persona).exists():
            raise PermissionError('Memory is frozen')
        if request.interaction_id in self.delivered(request.persona):
            return
        pending = self._pending.setdefault(request.persona, [])
        pending.append({'id': request.interaction_id, 'content': text, 'kind': 'history'})
        if len(pending) >= self.batch_size:
            self.flush(request.persona)

    def flush(self, persona):
        steps = self._pending.pop(persona, [])
        if not steps:
            return
        ids = [step['id'] for step in steps]
        digest = hashlib.sha256(json.dumps(steps, sort_keys=True).encode()).hexdigest()
        self._write_ledger(persona, {'status': 'sending', 'ids': ids, 'sha256': digest})
        result = self.client(persona).call('ingest', {'runId': self.run_id(persona),
                                                      'scenario': {'id': self.run_id(persona), 'steps': steps}})
        self._write_ledger(persona, {'status': 'delivered', 'ids': ids, 'sha256': digest, 'result': result})
        self.delivered(persona).update(ids)

    def _search(self, request, readonly):
        if not readonly and self._frozen_path(request.persona).exists():
            raise PermissionError('Ingestion after freeze is blocked')
        result = self.client(request.persona).call('retrieve', {
            'runId': self.run_id(request.persona), 'prompt': request.dated_message, 'topK': self.top_k})
        context = []
        for item in (result or {}).get('items', [])[:self.top_k]:
            if not item.get('text'):
                continue
            # Identical item shape to the SQLite control's memory_context.
            context.append({'id': str(item['id']), 'text': item['text'],
                            'metadata': {'source_interaction_id': str(item['id'])}})
        return context

    # --- freeze / verification ------------------------------------------------

    def _digest(self, persona):
        rows = [row for row in self._read_ledger(persona) if row['status'] == 'delivered']
        delivered = sorted({item for row in rows for item in row['ids']})
        return {'run_id': self.run_id(persona), 'product': self.product, 'messages': len(delivered),
                'ledger_sha256': hashlib.sha256(json.dumps(sorted(row['sha256'] for row in rows)).encode()).hexdigest()}

    def freeze(self, persona):
        self.flush(persona)
        rows = self._read_ledger(persona)
        sent = {item for row in rows if row['status'] == 'sending' for item in row['ids']}
        if not rows or sent - self.delivered(persona):
            raise ValueError('Every history message must be delivered before freezing')
        # Letta uploads buffered passages on the first retrieve.
        self.client(persona).call('retrieve', {'runId': self.run_id(persona), 'prompt': 'warm up', 'topK': 1})
        checkpoint = self._digest(persona)
        path = self._frozen_path(persona)
        if path.exists() and json.loads(path.read_text()) != checkpoint:
            raise ValueError('Previously frozen memory changed')
        path.write_text(json.dumps(checkpoint))
        return checkpoint

    def verify_checkpoint(self, persona, checkpoint):
        path = self._frozen_path(persona)
        if not path.exists() or json.loads(path.read_text()) != checkpoint or self._digest(persona) != checkpoint:
            raise ValueError('Frozen memory missing or changed')
