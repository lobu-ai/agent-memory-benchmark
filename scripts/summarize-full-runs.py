#!/usr/bin/env python3
"""Summarize full V2 and DolphinBench runs from their saved evidence. No model calls.

Reads per-question / per-test records, not self-reported summaries, and adds
paired comparisons (exact two-sided McNemar test on discordant pairs) so a
difference between arms comes with its sample size and significance.
"""
import argparse
from collections import Counter, defaultdict
import glob
import json
from math import comb
from pathlib import Path

V2_ARMS = ['none', 'fts', 'lobu', 'ontology', 'hybrid']
DOLPHIN_ARMS = {'fts': 'benchmark-raw-fts', 'lobu': 'benchmark-lobu-events',
                'fts-tools': 'benchmark-raw-fts', 'lobu-tools': 'benchmark-lobu-events',
                'remote-tools': 'benchmark-remote-sql', 'device-sqlite': 'benchmark-device-sqlite'}


def mcnemar(a, b):
    """Paired outcomes dict(id->bool) for two arms -> (a_only, b_only, p)."""
    shared = sorted(set(a) & set(b))
    a_only = sum(1 for k in shared if a[k] and not b[k])
    b_only = sum(1 for k in shared if b[k] and not a[k])
    n = a_only + b_only
    if n == 0:
        return a_only, b_only, 1.0
    tail = sum(comb(n, i) for i in range(0, min(a_only, b_only) + 1)) / 2 ** n
    return a_only, b_only, min(1.0, 2 * tail)


def v2(run_root, prefix='v2-full'):
    result = {'domains': {}, 'combined': {}, 'paired': {}}
    outcomes = defaultdict(dict)
    by_type = defaultdict(lambda: defaultdict(Counter))
    for domain_dir in sorted(Path(run_root).glob(f'{prefix}-*')):
        domain = domain_dir.name.removeprefix(f'{prefix}-')
        arms = {}
        for arm in V2_ARMS:
            path = domain_dir / arm / 'per_question.jsonl'
            if not (domain_dir / arm / 'aggregated_metrics.json').exists() or not path.exists():
                arms[arm] = {'status': 'incomplete'}
                continue
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            correct = sum(bool(r['score_bool']) for r in rows)
            empty = sum(1 for r in rows if r.get('memory_context_token_count', 0) == 0)
            for r in rows:
                outcomes[arm][f"{domain}:{r['question_id']}"] = bool(r['score_bool'])
                by_type[arm][r['question_type']].update(['n', 'correct'] if r['score_bool'] else ['n'])
            calls = [json.loads(l) for l in (domain_dir / arm / 'opencode-reader-calls.jsonl').read_text().splitlines()]
            failed = domain_dir / arm / 'opencode-reader-failed.jsonl'
            failed_rows = [json.loads(l) for l in failed.read_text().splitlines()] if failed.exists() else []
            judge = domain_dir / arm / 'substitute-judge' / 'judge-calls.jsonl'
            judge_rows = [json.loads(l) for l in judge.read_text().splitlines()] if judge.exists() else []
            arms[arm] = {'correct': correct, 'questions': len(rows), 'accuracy': round(correct / len(rows), 4),
                         'llm_graded': sum(1 for r in rows if r['eval_function'].startswith('llm')),
                         'zero_memory_context': empty,
                         'reader_cost_usd': round(sum(c['costUsd'] for c in calls), 4),
                         'reader_failed_attempts': len(failed_rows),
                         'reader_failed_cost_unknown': sum(1 for r in failed_rows if r.get('costUsd') is None),
                         'judge_calls': len(judge_rows), 'judge_cost_usd': round(sum(r.get('costUsd') or 0 for r in judge_rows), 4)}
        result['domains'][domain] = arms
    for arm in V2_ARMS:
        values = outcomes.get(arm, {})
        if values:
            result['combined'][arm] = {'correct': sum(values.values()), 'questions': len(values),
                                       'accuracy': round(sum(values.values()) / len(values), 4),
                                       'by_question_type': {t: dict(c) for t, c in sorted(by_type[arm].items())}}
    for first, second in [('lobu', 'fts'), ('hybrid', 'fts'), ('ontology', 'fts'), ('hybrid', 'lobu'),
                          ('lobu', 'none'), ('fts', 'none'), ('ontology', 'lobu')]:
        if outcomes.get(first) and outcomes.get(second):
            a_only, b_only, p = mcnemar(outcomes[first], outcomes[second])
            result['paired'][f'{first}_vs_{second}'] = {'paired_questions': len(set(outcomes[first]) & set(outcomes[second])),
                f'{first}_only_correct': a_only, f'{second}_only_correct': b_only, 'mcnemar_p': round(p, 4)}
    return result


def needed_sources(release, persona, test_id):
    """History message IDs establishing a test's load-bearing facts (scoring only)."""
    import yaml
    test = yaml.safe_load((release / 'tests' / persona / f'{int(test_id):03d}.yaml').read_text())
    facts = {f['id']: f for f in yaml.safe_load((release / 'registry/personas' / persona / 'facts.yaml').read_text())['facts']}
    return {str(s).zfill(6) for fid in test['load_bearing_facts']
            for field in ('source_session_ids', 'related_history_session_ids') for s in facts[fid].get(field, [])}


def retrieved_sources(messages):
    """Memory IDs that reached the agent: pre-injected context, or results of its own memory tool calls."""
    marker = 'Remembered prior interactions:'
    system = next((m['content'] for m in messages if m['role'] == 'system' and marker in m.get('content', '')), None)
    if system is not None:
        return [str(item['id']).zfill(6) for item in json.loads(system[system.index(marker) + len(marker):].strip())]
    calls = {c['id']: c['name'] for m in messages if m['role'] == 'assistant' for c in m.get('tool_calls', [])}
    found = []
    for message in messages:
        if message['role'] != 'tool' or not calls.get(message.get('tool_call_id'), '').startswith('memory_'):
            continue
        try:
            payload = json.loads(message['content'])
            payload = json.loads(payload['content']) if isinstance(payload.get('content'), str) else payload
        except (ValueError, TypeError, KeyError):
            continue
        found += [str(item['id']).zfill(6) for item in payload.get('memories', [])]
    return found if calls else None


def memory_calls(messages):
    return sum(1 for m in messages if m['role'] == 'assistant' for c in m.get('tool_calls', []) if c['name'].startswith('memory_'))


def dolphin(run_root, prefix='dolphin-full', release=None):
    result = {'arms': {}, 'paired': {}, 'retrieval_paired': {}}
    outcomes, recall_hits = {}, {}
    for arm, store in DOLPHIN_ARMS.items():
        root = Path(run_root) / f'{prefix}-{arm}'
        grades = sorted(glob.glob(str(root / 'grades' / '*' / '*.json')))
        passed, per_persona = {}, defaultdict(Counter)
        for path in grades:
            persona, test = Path(path).parent.name, Path(path).stem
            checks = json.loads(Path(path).read_text())['checks']
            ok = bool(checks) and all(c['passed'] for c in checks)
            passed[f'{persona}:{test}'] = ok
            per_persona[persona].update(['n', 'passed'] if ok else ['n'])
        usage = [json.loads(Path(p).read_text()) for p in glob.glob(str(root / store / 'usage' / '*' / '*' / '*.json'))]
        cost = defaultdict(float)
        for path in glob.glob(str(root / store / 'usage' / '*' / '*' / '*.json')):
            row = json.loads(Path(path).read_text())
            cost[Path(path).parent.parent.name] += row.get('cost_usd') or 0
        ingested = len(glob.glob(str(root / 'ingestion' / '*' / '*.json')))
        judge = root / 'substitute-judge' / 'judge-calls.jsonl'
        judge_rows = [json.loads(l) for l in judge.read_text().splitlines()] if judge.exists() else []
        outcomes[arm] = passed
        retrieval, searches, seen = {}, [], []
        if release:
            for path in sorted(glob.glob(str(root / 'tests' / '*' / '*.json'))):
                persona, test = Path(path).parent.name, Path(path).stem
                row_messages = json.loads(Path(path).read_text())['row']['messages']
                searches.append(memory_calls(row_messages))
                got = retrieved_sources(row_messages)
                need = needed_sources(Path(release), persona, test)
                if got is not None and need:
                    retrieval[f'{persona}:{test}'] = (len(need & set(got)) / len(need), need <= set(got))
                    seen.append(len(set(got)))
        recall_hits[arm] = {k: full for k, (_, full) in retrieval.items()}
        result['arms'][arm] = {'tests_graded': len(passed), 'passed': sum(passed.values()),
            'retrieval_tests': len(retrieval),
            'mean_source_recall_at_k': round(sum(r for r, _ in retrieval.values()) / len(retrieval), 4) if retrieval else None,
            'all_sources_retrieved': sum(1 for _, full in retrieval.values() if full),
            'mean_memory_tool_calls': round(sum(searches) / len(searches), 2) if searches else None,
            'mean_unique_memories_seen': round(sum(seen) / len(seen), 2) if seen else None,
            'accuracy': round(sum(passed.values()) / len(passed), 4) if passed else None,
            'per_persona': {p: dict(c) for p, c in sorted(per_persona.items())},
            'ingested_interactions': ingested, 'checkpoints': len(list((root / 'checkpoints').glob('*.json'))),
            'retried_interactions': sum(1 for u in usage if u.get('failed_attempts')),
            'agent_cost_usd': {k: round(v, 3) for k, v in cost.items()},
            'judge_calls': len(judge_rows), 'judge_cost_usd': round(sum(r.get('costUsd') or 0 for r in judge_rows), 4)}
    pairs = [('lobu', 'fts'), ('fts-tools', 'fts'), ('lobu-tools', 'lobu'), ('lobu-tools', 'fts-tools'), ('lobu-tools', 'fts'),
             ('remote-tools', 'fts-tools'), ('remote-tools', 'lobu-tools'), ('device-sqlite', 'fts-tools')]
    for first, second in pairs:
        if outcomes.get(first) and outcomes.get(second):
            a_only, b_only, p = mcnemar(outcomes[first], outcomes[second])
            result['paired'][f'{first}_vs_{second}'] = {'paired_tests': len(set(outcomes[first]) & set(outcomes[second])),
                f'{first}_only_passed': a_only, f'{second}_only_passed': b_only, 'mcnemar_p': round(p, 4)}
        if recall_hits.get(first) and recall_hits.get(second):
            a_only, b_only, p = mcnemar(recall_hits[first], recall_hits[second])
            result['retrieval_paired'][f'{first}_vs_{second}_all_sources_retrieved'] = {
                'paired_tests': len(set(recall_hits[first]) & set(recall_hits[second])),
                f'{first}_only': a_only, f'{second}_only': b_only, 'mcnemar_p': round(p, 4)}
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs', required=True, type=Path, help='Directory holding v2-full-* and dolphin-full-* runs')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--v2-prefix', default='v2-full')
    parser.add_argument('--dolphin-prefix', default='dolphin-full')
    parser.add_argument('--dolphin-release', type=Path, help='DolphinBench checkout, enables reader-independent retrieval recall')
    args = parser.parse_args()
    summary = {'longmemeval_v2': v2(args.runs, args.v2_prefix),
               'dolphinbench': dolphin(args.runs, args.dolphin_prefix, args.dolphin_release)}
    text = json.dumps(summary, indent=2) + '\n'
    if args.output:
        args.output.write_text(text)
    print(text)
