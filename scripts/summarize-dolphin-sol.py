#!/usr/bin/env python3
"""Export benchmark coverage and matched Sol verdicts without publishing transcripts."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


MODEL = 'codex/gpt-6.2-sol'
FULL_RELEASE = '6da84edd86670a2c91476ac732bcaf07e4e7f210c3fee3aed225c54b104a82df'
FULL_HISTORY_COUNTS = {'alex': 5011, 'morgan': 3400, 'riley': 5128}
# --pilot-prefix 600: the first 600 history messages per persona and the 201
# tests that depend only on them.
SLICE_HISTORY_COUNTS = {'alex': 600, 'morgan': 600, 'riley': 600}


def read_json(path):
    return json.loads(path.read_bytes())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def summarize(capture, grade_root):
    run = read_json(capture / 'run.json')
    # Grades are either a separate judge run over saved answers (grade-run.json
    # names the judge and answer run) or written by the answer run itself, in
    # which case every modeled verdict below must name the judge.
    if grade_root.resolve() != capture.resolve():
        grade_run = read_json(grade_root / 'grade-run.json')
        if (grade_run['model'] != MODEL or run['release'] != grade_run['release']
                or digest(run) != grade_run['runSha256']):
            raise ValueError('Judge evidence belongs to a different model or answer run')
    adapter = run['configuration']['adapter']
    if adapter['runtime']['model'] != 'opencode-go/deepseek-v4.1-flash':
        raise ValueError('The answerer was not DeepSeek V4.1 Flash')

    verdicts = {}
    for path in sorted((grade_root / 'grades').glob('*/*.json')):
        persona, case_id = path.parent.name, path.stem
        answer = read_json(capture / 'tests' / persona / path.name)
        if answer['row']['persona'] != persona or answer['row']['test_id'] != case_id:
            raise ValueError('Evidence belongs to a different case')
        grade = read_json(path)
        checks = grade['checks']
        if not checks or any(type(check['passed']) is not bool for check in checks):
            raise ValueError('An incomplete grade cannot become a published verdict')
        if any(check.get('messages') for check in checks) and grade['settings'].get('model') != MODEL:
            raise ValueError('A modeled verdict used a different judge')
        verdicts[f'{persona}/{case_id}'] = all(check['passed'] for check in checks)

    # A test the agent never completed fails, as in upstream's official runs.
    # Only adapter records of at least three failed attempts qualify, counting
    # attempts archived by scripts/reconcile-dolphin-attempts.py; any other
    # missing answer still leaves coverage incomplete.
    agent_failures = []
    for path in sorted(capture.glob('*/usage/tests/*/*.json')):
        persona, case_id = path.parent.name, path.stem
        key = f'{persona}/{case_id}'
        usage = read_json(path)
        archived = path.parents[3] / 'reconciled/tests' / persona
        failed = len(usage.get('failed_attempts') or []) + sum(
            len(read_json(item)['record'].get('failed_attempts') or []) for item in archived.glob(f'{case_id}-*.json'))
        if (key in verdicts or (capture / 'tests' / persona / path.name).exists()
                or usage.get('status') not in ('failed', 'inflight') or failed < 3):
            continue
        verdicts[key] = False
        agent_failures.append(key)

    checkpoints = {}
    for path in sorted((capture / 'checkpoints').glob('*.json')):
        saved = read_json(path)
        # SQLite FTS: events; Lobu: count; products: delivered messages.
        checkpoints[path.stem] = saved.get('events', saved.get('count', saved.get('messages')))
    return {
        'releaseSha256': run['release'],
        'runSha256': digest(run),
        'adapter': adapter['adapter'],
        'product': adapter.get('product'),
        'productVersion': adapter.get('product_version'),
        'runtimeVersion': adapter.get('lobu_runtime'),
        'topK': adapter['top_k'],
        'answered': len(list((capture / 'tests').glob('*/*.json'))),
        'agentFailures': agent_failures,
        'passed': sum(verdicts.values()),
        'gradingCoverage': dict(sorted(Counter(case.split('/')[0] for case in verdicts).items())),
        'historiesByPersona': checkpoints,
        'verdicts': verdicts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case-count', type=int, choices=[40, 201, 600], required=True)
    parser.add_argument('--arm', action='append', nargs=3, required=True, metavar=('ID', 'CAPTURE', 'GRADES'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    arms = {}
    shared = None
    for identifier, capture, grades in args.arm:
        if identifier in arms:
            parser.error(f'Duplicate arm: {identifier}')
        row = summarize(Path(capture), Path(grades))
        verdicts = set(row['verdicts'])
        fingerprint = row['releaseSha256'], verdicts
        if row['answered'] + len(row['agentFailures']) != args.case_count or len(verdicts) != args.case_count:
            parser.error(f'Incomplete matched coverage for {identifier}')
        if args.case_count == 600 and (row['releaseSha256'] != FULL_RELEASE
                                     or row['historiesByPersona'] != FULL_HISTORY_COUNTS):
            parser.error(f'Unexpected release or incomplete raw history for {identifier}')
        if args.case_count == 201 and row['historiesByPersona'] != SLICE_HISTORY_COUNTS:
            parser.error(f'Incomplete 600-message history for {identifier}')
        if shared is not None and shared != fingerprint:
            parser.error('Arms must use the same release and case IDs')
        shared = fingerprint
        arms[identifier] = row
    args.output.write_text(json.dumps({
        'created': datetime.now(timezone.utc).isoformat(),
        'answerer': 'opencode-go/deepseek-v4.1-flash',
        'judge': MODEL,
        'expectedCases': args.case_count,
        'arms': arms,
    }, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
