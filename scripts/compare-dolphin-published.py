#!/usr/bin/env python3
"""Compare DolphinBench runs test by test: local runs against an official run
upstream published, or against other local runs.

A local test passes when all of its graded checks pass. Only tests graded on
both sides are compared, so pilots compare the same tests. Pass several --run
directories (for example one per persona) to pool them. Differences in history
length, model endpoint and judge still apply when comparing with an official run.

  python3 scripts/compare-dolphin-published.py --upstream /data/dolphinbench \
    --run /data/runs/builtin-morgan-600/run --published hermes/gpt-5.6-luna/builtin
  python3 scripts/compare-dolphin-published.py \
    --run /data/runs/lobu-morgan-600/run --against-run /data/runs/builtin-morgan-600/run
"""
import argparse
import json
from math import comb
from pathlib import Path


def mcnemar_exact(only_first, only_second):
    """Two-sided exact McNemar p-value on the discordant pairs."""
    n = only_first + only_second
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(min(only_first, only_second) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def local_verdicts(runs):
    verdicts = {}
    for run in runs:
        for grade in sorted(Path(run).glob('grades/*/*.json')):
            checks = json.loads(grade.read_text())['checks']
            key = f'{grade.parent.name}/{grade.stem.zfill(3)}'
            if key in verdicts:
                raise ValueError(f'{key} is graded in more than one run')
            verdicts[key] = bool(checks) and all(check.get('passed') is True for check in checks)
    return verdicts


def published_verdicts(published_root, personas):
    verdicts = {}
    for persona in sorted(personas):
        for test in json.loads((Path(published_root) / persona / 'tests.json').read_text())['tests']:
            verdicts[f'{persona}/{str(test["id"]).zfill(3)}'] = bool(test['passed'])
    return verdicts


def compare(first, second, names=('local', 'published')):
    missing = sorted(set(first) - set(second))
    if missing:
        raise ValueError(f'{len(missing)} tests have no {names[1]} result, e.g. {missing[0]}')
    keys = sorted(first)
    only_first = [k for k in keys if first[k] and not second[k]]
    only_second = [k for k in keys if second[k] and not first[k]]
    by_persona = {}
    for key in keys:
        row = by_persona.setdefault(key.split('/')[0], {'tests': 0, f'{names[0]}_passed': 0, f'{names[1]}_passed': 0})
        row['tests'] += 1
        row[f'{names[0]}_passed'] += first[key]
        row[f'{names[1]}_passed'] += second[key]
    return {
        'tests': len(keys),
        f'{names[0]}_passed': sum(first[k] for k in keys),
        f'{names[1]}_passed': sum(second[k] for k in keys),
        'both_passed': sum(first[k] and second[k] for k in keys),
        f'only_{names[0]}_passed': len(only_first),
        f'only_{names[1]}_passed': len(only_second),
        'mcnemar_p': round(mcnemar_exact(len(only_first), len(only_second)), 4),
        'by_persona': by_persona,
        f'only_{names[0]}': only_first,
        f'only_{names[1]}': only_second,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', type=Path, action='append', required=True,
                        help='Run directory holding grades/<persona>/<id>.json; repeat to pool runs')
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--published', help='Path under <upstream>/results/, e.g. hermes/gpt-5.6-luna/builtin')
    target.add_argument('--against-run', type=Path, action='append', help='Local run(s) to compare with')
    parser.add_argument('--upstream', type=Path, help='DolphinBench checkout, required with --published')
    args = parser.parse_args()
    first = local_verdicts(args.run)
    if args.published:
        if not args.upstream:
            parser.error('--published needs --upstream')
        second = published_verdicts(args.upstream / 'results' / args.published, {k.split('/')[0] for k in first})
        names = ('local', 'published')
    else:
        second = local_verdicts(args.against_run)
        first = {k: v for k, v in first.items() if k in second}
        names = ('run', 'against')
    print(json.dumps(compare(first, second, names), indent=2))


if __name__ == '__main__':
    main()
