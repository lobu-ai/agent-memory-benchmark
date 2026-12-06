#!/usr/bin/env python3
"""Replay a finished one-shot DolphinBench run's searches without model calls.

For every test, sends the same dated request the run used to the frozen SQLite
FTS5 store and to the frozen Lobu scope, keeps the top 50 of each, then scores
rankings by whether all history messages behind the test's load-bearing facts
were retrieved. Use it to compare rankings, fusions and item budgets.

  python3 scripts/replay-dolphin-retrieval.py --upstream ../dolphinbench \
    --fts results/fts --lobu results/lobu-v26 --lobu-url http://127.0.0.1:8918 \
    --output retrieval-replay.json
  python3 scripts/replay-dolphin-retrieval.py --score retrieval-replay.json
"""
import argparse
import functools
import importlib.util
import json
from pathlib import Path
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def needed_sources(facts, test):
    return sorted({str(s).zfill(6) for fact in test['load_bearing_facts']
                   for field in ('source_session_ids', 'related_history_session_ids')
                   for s in facts[fact].get(field, [])})


def rrf(lists, weights=None, k=60, limit=8):
    scores = {}
    for weight, ranked in zip(weights or [1] * len(lists), lists):
        for rank, item in enumerate(ranked):
            scores[item] = scores.get(item, 0) + weight / (k + rank + 1)
    return [item for item, _ in sorted(scores.items(), key=lambda kv: -kv[1])][:limit]


def interleave(first, second, from_first, limit):
    return list(dict.fromkeys(first[:from_first] + second))[:limit]


VARIANTS = {
    'fts top 8': lambda r: r['fts'][:8],
    'lobu top 8': lambda r: r['lobu'][:8],
    'rrf top 8': lambda r: rrf([r['fts'], r['lobu']]),
    'fts 4 + lobu 4': lambda r: interleave(r['fts'], r['lobu'], 4, 8),
    'fts top 16': lambda r: r['fts'][:16],
    'lobu top 16': lambda r: r['lobu'][:16],
    'fts 8 + lobu 8': lambda r: list(dict.fromkeys(r['fts'][:8] + r['lobu'][:8])),
    'fts top 24': lambda r: r['fts'][:24],
}


def score(replay):
    rows = [row for row in replay.values() if row['need']]
    result = {}
    for name, rank in VARIANTS.items():
        complete = sum(1 for row in rows if set(row['need']) <= set(rank(row)))
        mean = sum(len(set(row['need']) & set(rank(row))) / len(row['need']) for row in rows) / len(rows)
        result[name] = {'all_needed_retrieved': complete, 'tests': len(rows), 'mean_recall': round(mean, 3)}
    return result


def collect(upstream, fts_root, lobu_root, lobu_url):
    import yaml
    sys.path[:0] = [str(ROOT)]
    from integrations.event_store import EventStore
    from adapters.lobu_search import search_events
    spec = importlib.util.spec_from_file_location('ontology_client', ROOT / 'scripts/ontology-benchmark.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lobu = module.Client(lobu_url)

    def call(tool, args):
        request = urllib.request.Request(f'{lobu.base}/api/{lobu.org}/{tool}', data=json.dumps(args).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + lobu.token,
                     'X-Lobu-Client': 'lobu-cli'})
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)

    @functools.lru_cache(maxsize=None)
    def facts(persona):
        data = yaml.safe_load((upstream / 'registry/personas' / persona / 'facts.yaml').read_text())
        return {fact['id']: fact for fact in data['facts']}

    tag = (lobu_root / 'benchmark-lobu-events/scope-tag.txt').read_text().strip()
    replay = {}
    for path in sorted(upstream.glob('tests/*/*.yaml')):
        persona = path.parent.name
        store = fts_root / 'benchmark-raw-fts' / persona / 'events.sqlite'
        if not store.exists():
            continue
        test = yaml.safe_load(path.read_text())
        query = f"[{test['narrative_anchor_date']}] {test['test']}"  # the run's dated request
        replay[f'{persona}/{path.stem}'] = {
            'need': needed_sources(facts(persona), test),
            'fts': [str(row['id']).zfill(6) for row in EventStore(store, readonly=True).search(query, 50, mode='fts')],
            'lobu': [str(row['metadata']['source_interaction_id']).zfill(6)
                     for row in search_events(call, query, f'dolphin-{tag}-{persona}', 50)],
        }
    return replay


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--score', type=Path, help='Score a saved replay instead of collecting one')
    parser.add_argument('--upstream', type=Path)
    parser.add_argument('--fts', type=Path, help='Run directory of the SQLite FTS5 arm')
    parser.add_argument('--lobu', type=Path, help='Run directory of the Lobu arm')
    parser.add_argument('--lobu-url', default='http://127.0.0.1:8918')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.score:
        replay = json.loads(args.score.read_text())
    else:
        if not (args.upstream and args.fts and args.lobu and args.output):
            parser.error('collecting needs --upstream, --fts, --lobu and --output')
        replay = collect(args.upstream, args.fts, args.lobu, args.lobu_url)
        args.output.write_text(json.dumps(replay))
    print(json.dumps(score(replay), indent=2))


if __name__ == '__main__':
    main()
