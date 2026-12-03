#!/usr/bin/env python3
"""Complete a Lobu DolphinBench freeze with the low-load readiness check.

Produces the same checkpoint as LobuMemoryHarness.freeze (indexing receipts
for every recorded write, then the provider-side SQL digest), but confirms each
event once (adapters/lobu_ready.py) instead of replaying the whole backlog in a
tight loop. Writes the adapter's frozen.json, the runner checkpoint and, for
raw-history pilots, the zero ingestion cost. Refuses if writes and the scope
disagree or a checkpoint already exists.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--persona', required=True)
    parser.add_argument('--expected-writes', type=int, required=True)
    parser.add_argument('--timeout', type=float, default=21600)
    args = parser.parse_args()
    sys.path[:0] = [str(args.upstream.resolve()), str(ROOT), str(ROOT / 'adapters')]
    import yaml
    from harness.adapter import load_adapter
    from harness.durable_json import save_json
    from lobu_ready import wait_indexed
    config = yaml.safe_load(args.config.read_text())
    output = (args.config.resolve().parent / config['output']).resolve()
    adapter = load_adapter(config['adapter'], config['options'], output)
    checkpoint_path = output / 'checkpoints' / f'{args.persona}.json'
    if checkpoint_path.exists() or adapter._frozen_path(args.persona).exists():
        parser.error('Already frozen')
    writes = [json.loads(line) for line in adapter._ledger(args.persona).read_text().splitlines()]
    if len(writes) != args.expected_writes:
        parser.error(f'Ledger has {len(writes)} writes, expected {args.expected_writes}')
    indexing = wait_indexed(adapter.call, [(row['args'], row['event_id']) for row in writes], args.timeout)
    checkpoint = {**adapter._digest(args.persona), 'indexing': indexing}
    if checkpoint['events'] != len(writes):
        parser.error('Lobu scope does not match the recorded writes')
    adapter._frozen_path(args.persona).write_text(json.dumps(checkpoint))
    save_json(checkpoint_path, checkpoint)
    cost_path = output / 'costs' / 'ingestion.json'
    if not cost_path.exists():
        save_json(cost_path, {'total_cost_usd': 0.0})  # raw-history ingestion makes no model calls
    adapter.verify_checkpoint(args.persona, checkpoint)
    print(json.dumps({'frozen': args.persona, **{k: checkpoint[k] for k in ('events', 'max_id')}}))


if __name__ == '__main__':
    main()
