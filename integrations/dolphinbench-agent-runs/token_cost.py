"""Token use of a row's test phase, priced at the leaderboard's price snapshot.

    python3 token_cost.py <run directory> [<run directory> ...]

Several directories make one row: a later directory's traces of a test replace an
earlier directory's, which is how the first pi row was assembled from its rerun.
Every attempt a directory kept for a test is counted.
"""
import collections
import glob
import json
import sys

PRICES = '/data/dolphinbench/pricing/latest.json'
MODEL = 'gpt-5.6-luna'
# price field, its key in a Hermes trace, its key in a pi trace
FIELDS = (
    ('input_cost_per_token', 'input_tokens', 'input'),
    ('output_cost_per_token', 'output_tokens', 'output'),
    ('cache_read_input_token_cost', 'cache_read_tokens', 'cacheRead'),
    ('cache_creation_input_token_cost', 'cache_write_tokens', 'cacheWrite'),
)


def hermes_calls(path):
    with open(path) as lines:
        for line in lines:
            if line.strip():
                yield (json.loads(line).get('assistant') or {}).get('usage') or {}


def pi_calls(path):
    with open(path) as trace:
        for message in json.load(trace).get('messages', []):
            if message.get('role') == 'assistant' and message.get('usage'):
                yield message['usage']


def checklist_calls(path):
    with open(path) as brief:
        yield json.load(brief).get('usage') or {}


SOURCES = (
    ('agent', '**/hermes/test-traces/*/*.jsonl', hermes_calls, 1),
    ('agent', 'lane-*/pi/pi/traces/*/*.json', pi_calls, 2),
    ('checklist', 'lane-*/pi/pi/briefs/*/*.json', checklist_calls, 2),
)


def main(directories):
    with open(PRICES) as snapshot:
        prices = json.load(snapshot)['snapshot']['models'][MODEL]
    tests = collections.defaultdict(dict)
    for directory in directories:
        found = collections.defaultdict(lambda: collections.defaultdict(list))
        for kind, pattern, calls, column in SOURCES:
            for path in glob.glob(f'{directory}/{pattern}', recursive=True):
                persona, name = path.split('/')[-2:]
                # pi names a trace <test>-a<attempt>.json
                found[kind][persona, name.split('.')[0].split('-')[0]].append((path, calls, column))
        for kind, traces in found.items():
            tests[kind].update(traces)
    for kind, traces in tests.items():
        tokens = collections.Counter()
        count = 0
        for path, calls, column in (trace for attempts in traces.values() for trace in attempts):
            for usage in calls(path):
                count += 1
                for field in FIELDS:
                    tokens[field[0]] += usage.get(field[column]) or 0
        dollars = sum(tokens[field[0]] * prices[field[0]] for field in FIELDS)
        print(json.dumps({
            'calls_by': kind,
            'tests': len(traces),
            'model_calls': count,
            'input_tokens': tokens['input_cost_per_token'],
            'cache_read_tokens': tokens['cache_read_input_token_cost'],
            'cache_write_tokens': tokens['cache_creation_input_token_cost'],
            'output_tokens': tokens['output_cost_per_token'],
            'usd': round(dollars, 2),
        }))


if __name__ == '__main__':
    main(sys.argv[1:])
