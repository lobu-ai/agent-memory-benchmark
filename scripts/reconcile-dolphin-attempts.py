#!/usr/bin/env python3
"""Reconcile uncertain DolphinBench one-shot test attempts so they can run again.

The runner leaves tests/<persona>/<id>.inflight when an interaction did not
return, and the adapter keeps <store>/usage/tests/<persona>/<id>.json. Both
block a resumed run. For each uncertain test:

- no usage record: the failure came before any model call (memory retrieve or
  setup), so the markers are removed and the test runs again;
- usage status "failed": every allowed attempt failed; it stays a counted
  failure and is not retried;
- any other status: the attempt record moves to <store>/reconciled/ with its
  known costs (an unknown cost stays null and its capture is kept), then the
  markers are removed and the test runs again as a new attempt.

Tests phase only: test app state is reset for every attempt, so a repeat
cannot double-apply an action. Dry run unless --apply.

  python3 scripts/reconcile-dolphin-attempts.py results/supermemory --apply
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path


def plan(run):
    actions = []
    for marker in sorted(run.glob('tests/*/*.inflight')):
        persona, case_id = marker.parent.name, marker.stem
        usage = [path for path in run.glob(f'*/usage/tests/{persona}/{case_id}.json')]
        if len(usage) > 1:
            raise ValueError(f'Several usage records for {persona}/{case_id}')
        if not usage:
            actions.append({'test': f'{persona}/{case_id}', 'action': 'retry', 'reason': 'no model call started',
                            'remove': [marker]})
            continue
        record = json.loads(usage[0].read_text())
        if record['status'] == 'failed':
            actions.append({'test': f'{persona}/{case_id}', 'action': 'keep-failed',
                            'reason': f"{len(record.get('failed_attempts') or [])} failed attempts"})
            continue
        if record['status'] == 'complete':
            raise ValueError(f'{persona}/{case_id} completed but its runner marker remains; inspect by hand')
        store = usage[0].parents[3]
        actions.append({'test': f'{persona}/{case_id}', 'action': 'retry', 'reason': f"usage status {record['status']}",
                        'archive': (store / 'reconciled/tests' / persona, record), 'remove': [marker, usage[0]]})
    return actions


def apply(actions, now):
    for action in actions:
        if 'archive' in action:
            directory, record = action['archive']
            directory.mkdir(parents=True, exist_ok=True)
            case_id = action['test'].split('/')[1]
            number = len(list(directory.glob(f'{case_id}-*.json'))) + 1
            known = [a['cost_usd'] for a in record.get('failed_attempts') or [] if a.get('cost_usd') is not None]
            (directory / f'{case_id}-{number}.json').write_text(json.dumps({
                'record': record, 'reason': action['reason'], 'reconciled_at': now,
                'known_cost_usd': sum(known),
                'unknown_cost_attempts': [a.get('capture_dir') for a in record.get('failed_attempts') or []
                                          if a.get('cost_usd') is None]}, indent=2))
        for path in action.get('remove', []):
            path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('run', type=Path, help='Run output directory (contains run.json)')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not (args.run / 'run.json').exists():
        parser.error('Not a run directory')
    actions = plan(args.run)
    for action in actions:
        print(f"{action['test']}: {action['action']} ({action['reason']})")
    if args.apply:
        apply(actions, datetime.now(timezone.utc).isoformat())
        print(f'applied {sum(a["action"] == "retry" for a in actions)} retries')


if __name__ == '__main__':
    main()
