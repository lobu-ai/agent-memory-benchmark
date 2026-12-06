#!/usr/bin/env python3
"""Compare a local DolphinBench run with an official run upstream published, test by test.

A local test passes when all of its graded checks pass. Only tests graded in
the local run are compared, so a pilot covers the same tests on both sides.
Differences in history length, model endpoint and judge still apply: read the
result as a setup check, not a score comparison.

  python3 scripts/compare-dolphin-published.py --run /data/runs/builtin-morgan-600/run \
    --upstream /data/dolphinbench --published hermes/gpt-5.6-luna/builtin
"""
import argparse
import json
from math import comb
from pathlib import Path


def mcnemar_exact(only_local, only_published):
    """Two-sided exact McNemar p-value on the discordant pairs."""
    n = only_local + only_published
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(min(only_local, only_published) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def compare(run: Path, published_root: Path):
    rows = []
    for persona_dir in sorted((run / 'grades').iterdir()):
        published = {str(t['id']).zfill(3): bool(t['passed']) for t in
                     json.loads((published_root / persona_dir.name / 'tests.json').read_text())['tests']}
        for grade in sorted(persona_dir.glob('*.json')):
            checks = json.loads(grade.read_text())['checks']
            local = bool(checks) and all(check.get('passed') is True for check in checks)
            test_id = grade.stem.zfill(3)
            if test_id not in published:
                raise ValueError(f'{persona_dir.name}/{test_id} has no published result')
            rows.append({'persona': persona_dir.name, 'id': test_id, 'local': local, 'published': published[test_id]})
    only_local = sum(r['local'] and not r['published'] for r in rows)
    only_published = sum(r['published'] and not r['local'] for r in rows)
    return {
        'tests': len(rows),
        'local_passed': sum(r['local'] for r in rows),
        'published_passed': sum(r['published'] for r in rows),
        'both_passed': sum(r['local'] and r['published'] for r in rows),
        'only_local_passed': only_local,
        'only_published_passed': only_published,
        'mcnemar_p': round(mcnemar_exact(only_local, only_published), 4),
        'disagreements': [f"{r['persona']}/{r['id']}: {'local' if r['local'] else 'published'} passed"
                          for r in rows if r['local'] != r['published']],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', type=Path, required=True, help='Run directory holding grades/<persona>/<id>.json')
    parser.add_argument('--upstream', type=Path, required=True, help='DolphinBench checkout')
    parser.add_argument('--published', required=True, help='Path under results/, e.g. hermes/gpt-5.6-luna/builtin')
    args = parser.parse_args()
    print(json.dumps(compare(args.run, args.upstream / 'results' / args.published), indent=2))


if __name__ == '__main__':
    main()
