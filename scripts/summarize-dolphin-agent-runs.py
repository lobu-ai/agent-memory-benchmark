#!/usr/bin/env python3
"""Write docs/dolphinbench-agent-runs.json from copied agent run directories.

Each run directory holds lane-*/results.json (one row per test) and plan.json,
as the scorers in integrations/dolphinbench-agent-runs write them. The first
arm has no directory of its own: every later row carries its verdict as
`baseline_passed`.

usage: summarize-dolphin-agent-runs.py <directory holding the run directories>
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import comb
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'docs/dolphinbench-agent-runs.json'
PATCH = ROOT / 'integrations/upstream-patches/dolphinbench-lobu-hermes.patch'
PERSONAS = {'alex': 200, 'morgan': 200, 'riley': 200}
HERMES = 'Hermes'
PI = 'pi agent loop'
WIDE = '40-memory preview'
RANKED = WIDE + ', rarity-weighted keyword rank'
# (id, agent, setup, run directory, the arms it is compared with)
ARMS = [
    ('hermes-8', HERMES, '8-memory preview', None, ()),
    ('hermes-40', HERMES, WIDE, 'lobu-wide-recall-20261210', ('hermes-8',)),
    ('hermes-40-ranked', HERMES, RANKED, 'lobu-wide-idf-20261210', ('hermes-40',)),
    ('hermes-40-ranked-specifics', HERMES, RANKED + ', guidance to carry over specifics',
     'lobu-wide-idf-specifics-20261210', ('hermes-40-ranked',)),
    ('pi-40-ranked', PI, RANKED, 'lobu-pi-agent-merged-20261211', ('hermes-40-ranked-specifics',)),
    ('pi-40-ranked-run-2', PI, RANKED + ', second run', 'lobu-pi-agent-r2-20261211',
     ('hermes-40-ranked-specifics', 'pi-40-ranked')),
    ('pi-40-ranked-checklist', PI, RANKED + ', checklist written before the turn', 'lobu-pi-brief-20261211',
     ('pi-40-ranked', 'pi-40-ranked-run-2')),
    ('pi-6-ranked', PI, '6-memory preview, rarity-weighted keyword rank', 'lobu-pi-recall6-20261211',
     ('pi-40-ranked', 'pi-40-ranked-run-2')),
]
BASELINE_RUN = 'lobu-600-chunked-20261208'
DETAIL = ('all_source_ids_in_preview', 'all_source_ids_before_action', 'expected_action_made', 'preview_items',
          'preview_chars', 'app_calls', 'search_calls', 'read_calls', 'model_turns', 'attempts', 'actor_seconds',
          'brief_seconds')


def rows_of(directory):
    rows = {}
    for path in sorted(directory.glob('lane-*/results.json')):
        rows.update(json.loads(path.read_text()))
    return rows


def exact_p(gained, lost):
    """Two-sided exact McNemar p for the tests whose verdict changed."""
    changed = gained + lost
    if not changed:
        return 1.0
    tail = sum(comb(changed, k) for k in range(min(gained, lost) + 1)) / 2 ** changed
    return min(1.0, 2 * tail)


def main():
    source = Path(sys.argv[1])
    arms, order = {}, None
    for arm, agent, setup, run, _ in ARMS:
        if run is None:
            continue
        directory = source / run
        if not directory.is_dir():
            continue
        rows = rows_of(directory)
        cases = sorted(rows)
        counts = {persona: sum(case.startswith(persona + '/') for case in cases) for persona in PERSONAS}
        if counts != PERSONAS:
            raise SystemExit(f'{run}: expected 200 tests per persona, found {counts}')
        if order is None:
            order = cases
            baseline = {case: rows[case]['baseline_passed'] for case in cases}
            arms['hermes-8'] = {'agent': HERMES, 'setup': '8-memory preview', 'run': BASELINE_RUN,
                                'passed': sum(baseline.values()), 'verdicts': baseline}
        elif cases != order:
            raise SystemExit(f'{run}: test ids differ from the first run')
        elif any(rows[case]['baseline_passed'] != arms['hermes-8']['verdicts'][case] for case in cases):
            raise SystemExit(f'{run}: baseline verdicts differ from the first run')
        plan = json.loads((directory / 'plan.json').read_text()) if (directory / 'plan.json').exists() else {}
        verdicts = {case: rows[case]['passed'] for case in cases}
        arms[arm] = {
            'agent': agent, 'setup': setup, 'run': run,
            'description': plan.get('arm'),
            'pluginSha256': plan.get('plugin_sha256'),
            'serverBundleSha256': plan.get('server_bundle_sha256'),
            'recall': plan.get('lobu'),
            'agentSettings': plan.get('agent'),
            'passed': sum(verdicts.values()),
            'passedByPersona': {persona: sum(verdicts[case] for case in cases if case.startswith(persona + '/'))
                                for persona in PERSONAS},
            'evidenceInPreview': sum(bool(rows[case].get('all_source_ids_in_preview')) for case in cases),
            'evidenceBeforeAction': sum(bool(rows[case].get('all_source_ids_before_action')) for case in cases),
            'expectedActionMade': sum(bool(rows[case].get('expected_action_made')) for case in cases),
            'medianActorSeconds': sorted(rows[case]['actor_seconds'] for case in cases)[len(cases) // 2],
            'verdicts': verdicts,
            'cases': {case: {key: rows[case][key] for key in DETAIL if key in rows[case]} for case in cases},
        }
    if order is None:
        raise SystemExit('no run directories found')
    comparisons = []
    for arm, _, _, _, others in ARMS:
        for against in others:
            if arm not in arms or against not in arms:
                continue
            new, old = arms[arm]['verdicts'], arms[against]['verdicts']
            gained = sum(new[case] and not old[case] for case in order)
            lost = sum(old[case] and not new[case] for case in order)
            comparisons.append({'arm': arm, 'against': against, 'gained': gained, 'lost': lost,
                                'pTwoSided': round(exact_p(gained, lost), 4)})
    OUT.write_text(json.dumps({
        'created': datetime.now(timezone.utc).isoformat(),
        'memory': 'Lobu',
        'actor': 'openai-codex/gpt-5.6-luna',
        'actorEffort': 'high',
        'actorRoute': 'ChatGPT subscription (Codex backend, 272,000-token context)',
        'judge': 'codex/gpt-5.6-sol',
        'expectedCases': len(order),
        'historyEvents': 13539,
        'upstream': {'repository': 'https://github.com/mem0ai/dolphinbench',
                     'commit': '81cb6f8405b40a9e76089cef650806a80af06ea2',
                     'patchSha256': sha256(PATCH.read_bytes()).hexdigest()},
        'caseIds': order,
        'arms': arms,
        'comparisons': comparisons,
    }, indent=1) + '\n')
    for arm, row in arms.items():
        print(f"{arm:28s} {row['passed']}/{len(order)}")
    for row in comparisons:
        print(row)


if __name__ == '__main__':
    main()
