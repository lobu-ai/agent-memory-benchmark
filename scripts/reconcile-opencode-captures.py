#!/usr/bin/env python3
"""Verify completed reader ledgers or recover fully captured calls without inference.

Stop the runner before using --recover. Missing/partial captures remain uncertain
and are never retried, deleted, or assigned an invented cost.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from integrations.opencode_dolphin_runtime import captured_record
from integrations.opencode_reader import parse_export


def validate(directory, model):
    events = [json.loads(line) for line in (directory / 'http.jsonl').read_text().splitlines()]
    exported = json.loads((directory / 'session.json').read_text())
    first = next(e for e in events if e['type'] == 'request')
    prompt = next(m['content'] for m in json.loads(first['body'])['messages'] if m['role'] == 'user')
    fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
    if fingerprint != directory.name:
        raise ValueError('Capture directory does not match prompt hash')
    record = captured_record(events, exported, model.split('#')[0], prompt, allow_length=True)
    result = parse_export(exported, allow_truncated=True)
    versions = {e['version'] for e in events if e['type'] == 'loaded'}
    if len(versions) != 1:
        raise ValueError('Missing or ambiguous runtime version')
    version = versions.pop()
    result.update(promptSha256=fingerprint, requestSettings=record['settings'], httpTrace=events,
        runtimeVersion=version if version.startswith('opencode ') else 'opencode v' + version.lstrip('v'),
        accounting='Actual HTTP usage reconciled; automatic length continuations included')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path, help='One arm output directory')
    parser.add_argument('--model', required=True)
    parser.add_argument('--recover', action='store_true')
    args = parser.parse_args()
    ledger = args.output / 'opencode-reader-calls.jsonl'
    rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
    seen = set()
    for row in rows:
        key = row['promptSha256']
        if key in seen:
            raise ValueError('Duplicate paid-call ledger entry')
        seen.add(key)
        actual = validate(args.output / 'captures' / key, args.model)
        for field in ('text', 'usage', 'costUsd', 'sessionId', 'model', 'requestSettings', 'httpTrace', 'runtimeVersion'):
            if row[field] != actual[field]:
                raise ValueError('Ledger differs from captured response: ' + field)
    recovered = 0
    for marker in sorted(args.output.glob('*.inflight')):
        if not args.recover:
            raise ValueError('Unresolved paid call; stop runner and reconcile before retrying')
        key = marker.stem
        actual = validate(args.output / 'captures' / key, args.model)
        if key not in seen:
            with ledger.open('a') as stream:
                stream.write(json.dumps(actual) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            seen.add(key)
            recovered += 1
        marker.unlink()
    print(json.dumps({'verified_calls': len(seen), 'recovered_calls': recovered}))


if __name__ == '__main__':
    main()
