"""Score one lane of the wide-recall arm against the frozen full-history Lobu checkpoint.

Same frozen history, Hermes actor, app tools and judge as lobu-600-chunked-20261208.
The changes are the Lobu memory plugin (plugin.py), its lobu.json settings and, when
plan.json names one, the Lobu server that answers (same database, patched ranking).
"""
from contextlib import ExitStack
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from threading import Thread
import time

ROOT = Path(sys.argv[1]).resolve()
EXP = ROOT.parent
RUNS = EXP.parent
LIVE = RUNS / 'lobu-600-chunked-20261208'
LANE = int(ROOT.name.removeprefix('lane-'))
PORT = 18980 + LANE
PERSONAS = ('alex', 'morgan', 'riley')
ARM = 'wide'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    return json.loads(path.read_bytes())


def recorded(record, role):
    return next(m['content'] for m in record['row']['messages'] if m['role'] == role)


def normalize(name):
    return name.removeprefix('mcp__dolphinbench_apps__')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    driver = load('driver', RUNS / 'full-paired-20261207' / 'driver.py')
    seed = load('seed', RUNS / 'lobu-600-chunked-seed-20261208.py')
    from harness.adapters.hermes import copy_profile, tree_identity
    plan = read(EXP / 'plan.json')
    if plan.get('lobu_url'):
        driver.FIXED_LOBU = seed.RUNTIME = plan['lobu_url']
    plugin = (EXP / 'plugin.py').read_bytes()
    assert sha256(plugin).hexdigest() == plan['plugin_sha256']
    settings = plan['lobu']
    cases = [row for row in plan['cases'] if row['lane'] == LANE]
    relay_url = f'http://{driver.PROXY_HOST}:{PORT}'
    os.environ['DOLPHIN_LOBU_RELAY'] = relay_url
    release = driver.harness.read_release(driver.UPSTREAM)
    tests, _, _ = driver.checkpoints_and_cases(release)
    baseline_cases = read(LIVE / 'results.json')['cases']
    wide_cases = {}
    for lane in sorted((RUNS / plan['paired_with']).glob('lane-*/results.json')):
        wide_cases.update(read(lane))
    progress = ROOT / 'results.json'
    results = read(progress) if progress.exists() else {}

    def status(stage, **fields):
        seed.save_json(ROOT / 'status.json', {
            'stage': stage, 'graded': len(results), 'passed': sum(r['passed'] for r in results.values()),
            'baseline_passed': sum(r['baseline_passed'] for r in results.values()),
            'total': len(cases), 'updated': time.time(), **fields})

    status('preparing')
    preflight = '--preflight' in sys.argv
    limit = int(sys.argv[sys.argv.index('--limit') + 1]) if '--limit' in sys.argv else None
    try:
        driver.TOOLS['check_upstream'](driver.UPSTREAM,
                                       driver.BENCH / 'integrations/upstream-patches/dolphinbench-lobu-hermes.patch')
        target = read(LIVE / 'evaluation-plan.json')
        reference = read(LIVE / 'evaluation' / 'run.json')['configuration']['adapter']
        for p in PERSONAS:
            index = seed.coverage(p)
            assert index['pending'] == 0 and not index['capped'] and index['status'] == 'complete'
        with ExitStack() as stack:
            directory = ROOT / ARM
            stack.enter_context(driver.harness.run_lock(directory))
            runner = driver.make_runner('lobu', release, directory)
            actual = runner.adapter.identity()
            for key in ('agent_image', 'binary_sha256', 'reference', 'source_root', 'retry_environment',
                        'chatgpt_subscription'):
                assert actual[key] == reference[key], f'Adapter drift for {key}'
            checkpoints = []
            for p in PERSONAS:
                baseline = read(LIVE / 'evaluation' / 'checkpoints' / f'{p}.json')
                original = LIVE / 'evaluation' / 'hermes' / 'profiles' / f'{p}-frozen'
                frozen = runner.adapter.profiles / f'{p}-frozen'
                config = read(original / 'lobu.json')
                runner.adapter.lobu[p] = {**runner.adapter.lobu[p], 'agent_id': seed.scope(p),
                                          'base_url': driver.FIXED_LOBU}
                assert config == {**runner.adapter.lobu[p], 'base_url': config['base_url']}
                assert tree_identity(original) == baseline['files']
                wide_config = {**config, **settings, 'base_url': relay_url}
                if not frozen.exists():
                    runner.adapter._initialize(p)
                    temp = frozen.with_suffix('.preparing')
                    copy_profile(original, temp)
                    yml = (original / 'config.yaml').read_bytes()
                    for leaf in ('state.json', 'calls.jsonl', 'tools.json'):
                        old = str(original.parent / p / leaf).encode()
                        assert yml.count(old) == 1
                        yml = yml.replace(old, str(frozen.parent / p / leaf).encode())
                    assert yml.count(config['base_url'].encode()) == 1
                    (temp / 'config.yaml').write_bytes(yml.replace(config['base_url'].encode(), relay_url.encode()))
                    seed.save_json(temp / 'lobu.json', wide_config)
                    (temp / 'plugins/lobu/__init__.py').write_bytes(plugin)
                    temp.rename(frozen)
                assert (frozen / '.no-bundled-skills').exists()
                assert not any(path.name in ('auth.json', '.env') for path in frozen.rglob('*'))
                assert read(frozen / 'lobu.json') == wide_config
                assert (frozen / 'plugins/lobu/__init__.py').read_bytes() == plugin
                assert (frozen / 'SOUL.md').read_bytes() == (original / 'SOUL.md').read_bytes()
                hashes = tree_identity(frozen)
                allowed = {'config.yaml', 'lobu.json', 'plugins/lobu/__init__.py'}
                assert {k: v for k, v in hashes.items() if k not in allowed} == {
                    k: v for k, v in baseline['files'].items() if k not in allowed}
                cp = {'files': hashes, 'lobu': baseline['lobu']}
                runner.adapter.verify_checkpoint(p, cp)
                checkpoints.append((p, cp))
            if preflight:
                status('preflight_passed', verified=len(checkpoints))
                return
            server = driver.ThreadingHTTPServer((driver.PROXY_HOST, PORT), driver.ScopeRelay)
            Thread(target=server.serve_forever, daemon=True).start()
            judge = driver.install_dolphin(driver.harness, driver.JUDGE, ROOT / 'substitute-judge')
            judge.attempts = 2
            forwarded = driver.urlopen
            requests = []

            def observe(req, timeout):
                if req.full_url.endswith('/search_memory'):
                    params = json.loads(req.data)
                    requests.append((params['query'], params['content_limit']))
                return forwarded(req, timeout=timeout)

            driver.urlopen = observe
            done = 0
            for planned in cases:
                key = planned['case']
                if key in results:
                    continue
                if limit is not None and done >= limit:
                    break
                p, c = key.split('/')
                spec = tests[p, c]
                status('scoring', active_case=key)
                path = runner.directory / 'tests' / p / f'{c}.json'
                cached = path.is_file()
                requests.clear()
                start = time.monotonic()
                record = driver.execute(runner, 'tests', p, spec)
                if not record['attempts'][-1]['driver_ok']:
                    # Leave the case ungraded so a rerun retries it; one transport failure must not end the lane.
                    print(json.dumps({'case': key, 'skipped': 'actor transport failure'}), flush=True)
                    path.unlink(missing_ok=True)
                    continue
                system = recorded(record, 'system')
                assert target['instruction'] in system and 'Lobu is your long-term memory of the user' in system
                assert record['settings']['model'] == target['model']
                names = {t['name'] for t in record['settings']['tools']}
                assert 'tool_search' not in names and {'lobu_search', 'lobu_read'} <= names
                assert any(n.startswith('mcp__dolphinbench_apps__') for n in names)
                user = recorded(record, 'user')
                raw, _, context = user.partition('<memory-context>')
                context = context.partition('</memory-context>')[0].strip()
                preview_ids = [int(v) for v in re.findall(r'^- \[(\d+)\]', context, re.M)]
                assert len(preview_ids) <= settings['max_recall_results']
                if not cached:
                    assert requests and requests[0] == (raw.strip()[:2000], settings['max_recall_results']), key
                gpath = runner.directory / 'grades' / p / f'{c}.json'
                grade = read(gpath) if gpath.is_file() else runner._grade(spec, driver.TOOLS['align_app_calls'](record))
                assert grade['checks'] and all(type(x['passed']) is bool for x in grade['checks'])
                assert grade['settings'] == target['judge'], f'Judge drift on {key}'
                driver.save_json(gpath, grade)
                expected = normalize(spec['expected_tool_calls'][-1])
                app = [normalize(call['tool']) for call in record['row'].get('app_calls', [])]
                memory = {}
                before_action = set(preview_ids)
                for m in record['row']['messages']:
                    for call in m.get('tool_calls') or ():
                        memory[call['id']] = normalize(call['name'])
                    tool = memory.get(m.get('tool_call_id'))
                    if tool == expected:
                        break
                    if tool not in ('lobu_search', 'lobu_read'):
                        continue
                    try:
                        response = json.loads(m['content'])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(response, dict):
                        before_action.update(e['id'] for e in response.get('results', response.get('memories', [])) or []
                                             if type(e.get('id')) is int)
                needed = set(planned['evidence_ids'])
                results[key] = {
                    'passed': all(x['passed'] for x in grade['checks']),
                    'baseline_passed': baseline_cases[key]['passed'],
                    'wide_passed': wide_cases[key]['passed'],
                    'preview_items': len(preview_ids), 'preview_chars': len(context),
                    'all_source_ids_in_preview': needed <= set(preview_ids),
                    'all_source_ids_before_action': needed <= before_action,
                    'expected_action_made': expected in app, 'app_calls': len(app),
                    'search_calls': list(memory.values()).count('lobu_search'),
                    'read_calls': list(memory.values()).count('lobu_read'),
                    'actor_seconds': round(record['row']['duration_ms'] / 1000, 2),
                    'wall_seconds': round(time.monotonic() - start, 2)}
                seed.save_json(progress, results)
                done += 1
                print(json.dumps({'case': key, **results[key]}), flush=True)
            for p, cp in checkpoints:
                runner.adapter.verify_checkpoint(p, cp)
            remaining = len([c for c in cases if c['case'] not in results])
            status('completed' if not remaining else 'partial', remaining=remaining)
    except Exception as exc:
        status('failed', reason=f'{type(exc).__name__}: {str(exc)[:400]}')
        raise


if __name__ == '__main__':
    main()
