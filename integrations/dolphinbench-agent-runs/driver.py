"""Run a serial, paired DolphinBench checkpoint on the existing dedicated worker."""

from collections import deque
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import sys
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

UPSTREAM = Path('/data/dolphinbench-r2')
BENCH = Path('/data/amb-r2')
ROOT = Path(sys.argv[1]).resolve()
PERSONAS = ('alex', 'morgan', 'riley')
ARMS = ('builtin', 'lobu')
JUDGE = 'codex/gpt-5.6-sol'
SOURCE_RUNS = {
    'alex': ('builtin-alex-600r3', 'lobu-alex-600', 63),
    'morgan': ('builtin-morgan-600r2', 'lobu-morgan-600r2', 77),
    'riley': ('builtin-riley-600r2', 'lobu-riley-600r2', 61),
}
IMAGE = 'ghcr.io/lobu-ai/lobu-app@sha256:b806789332fb9ae09dbfcbb25c835b574ea3c85c44497d1513e61fd342e4ea7b'
FIXED_LOBU = 'http://127.0.0.1:18870'
PROXY_HOST = '172.17.0.1'
PROXY = f'http://{PROXY_HOST}:18879'
WORKSPACE = os.environ['LOBU_WORKSPACE']
RELAY_TOKEN = secrets.token_urlsafe(32)
REAL_TOKEN = os.environ['LOBU_API_TOKEN']
sys.path[:0] = [str(UPSTREAM), str(BENCH)]

import harness.runner as harness
from harness import hermes_driver
from harness.durable_json import save_json
from integrations import hermes_chatgpt as chatgpt
from integrations.opencode_judge import install_dolphin

TOOLS = runpy.run_path(str(BENCH / 'scripts/run-dolphin-full.py'))
ACTIVE = None
RUN_HERMES = hermes_driver.run_hermes


def bounded_hermes(*args, timeout=None, **kwargs):
    return RUN_HERMES(*args, timeout=timeout or 360, **kwargs)


hermes_driver.run_hermes = bounded_hermes


class ScopeRelay(BaseHTTPRequestHandler):
    def log_request(self, code='-', size='-'):
        print('Lobu relay', self.path.rsplit('/', 1)[-1], code, flush=True)

    def do_POST(self):
        prefix = '/api/' + quote(WORKSPACE, safe='') + '/'
        method = self.path.removeprefix(prefix)
        if (self.path != prefix + method or not ACTIVE
                or self.headers.get('Authorization') != 'Bearer ' + RELAY_TOKEN
                or method not in ('search_memory', 'read_knowledge', 'save_memory')):
            self.send_error(403)
            return
        scope, phase = ACTIVE
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 262144:
                self.send_error(413)
                return
            body = json.loads(self.rfile.read(size))
            allowed = (phase == 'ingestion' and body['metadata']['agent_id'] == scope
                       if method == 'save_memory' else body['agent_id'] == scope)
            if not allowed:
                self.send_error(403)
                return
        except (TypeError, ValueError, KeyError):
            self.send_error(400)
            return
        req = Request(FIXED_LOBU + self.path, json.dumps(body).encode(), headers={
            'Authorization': 'Bearer ' + REAL_TOKEN, 'Content-Type': 'application/json',
            'X-Lobu-Client': 'lobu-cli',
        })
        try:
            with urlopen(req, timeout=40) as response:
                code, payload = response.status, response.read()
        except HTTPError as error:
            code, payload = error.code, error.read()
        except OSError:
            self.send_error(502)
            return
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def copy_actor_profile(source, target):
    chatgpt._original_copy(source, target)
    if target.parts[-5:-1] != ('payload', 'output', 'home', 'profiles'):
        return
    auth_home = chatgpt.auth_home()
    with chatgpt.locked(auth_home, chatgpt.fcntl.LOCK_SH):
        original = json.loads((auth_home / 'auth.json').read_text())
    current = original['providers']['openai-codex']
    leased = {'tokens': {'access_token': current['tokens']['access_token'],
                         'refresh_token': 'refresh-in-controller-only'},
              'last_refresh': current.get('last_refresh')}
    view = {'version': original['version'], 'providers': {'openai-codex': leased}}
    fd = os.open(target / 'auth.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(view, stream)


chatgpt.copy_with_login = copy_actor_profile


class NoBundledSkills:
    def _use_chatgpt(self):
        super()._use_chatgpt()
        self._ingestion_tool_cache = {}
        for template in self.generated_templates.values():
            template['.no-bundled-skills'] = ''

    def _attempt(self, request, number):
        # The driver keys this cache by persona profile name. Each arm uses
        # the same profile names, so they must never share cached tool lists.
        previous = hermes_driver._TOOL_SURFACE_BY_PROFILE
        hermes_driver._TOOL_SURFACE_BY_PROFILE = self._ingestion_tool_cache if request.phase == 'ingestion' else {}
        try:
            return super()._attempt(request, number)
        finally:
            hermes_driver._TOOL_SURFACE_BY_PROFILE = previous


class Builtin(NoBundledSkills, chatgpt.HermesChatGPTAdapter):
    pass


class Lobu(NoBundledSkills, chatgpt.HermesLobuChatGPTAdapter):
    def __init__(self, options, directory):
        super().__init__(options, directory)
        # Only the controller uses the real service for checkpoint verification.
        for settings in self.lobu.values():
            settings['base_url'] = FIXED_LOBU

    def _attempt_environment(self, request, directory):
        return {**super()._attempt_environment(request, directory), 'LOBU_API_TOKEN': RELAY_TOKEN}


def snapshot(stage, **details):
    save_json(ROOT / 'state.json', {'stage': stage, 'timestamp': time.time(), **details})


def existing_ids(run, persona):
    return {p.stem for p in (Path('/data/runs') / run / 'run/grades' / persona).glob('*.json')}


def checkpoints_and_cases(release):
    prior = set()
    for persona, (builtin_run, lobu_run, count) in SOURCE_RUNS.items():
        builtin_ids = existing_ids(builtin_run, persona)
        lobu_ids = existing_ids(lobu_run, persona)
        if builtin_ids != lobu_ids or len(lobu_ids) != count:
            raise ValueError(f'Prior grades changed for {persona}')
        prior.update((persona, case) for case in lobu_ids)
    tests = {(persona, str(test['id']).zfill(3)): test for persona, data in release.items()
             for test in data['tests']}
    if len(tests) != 600 or len(prior) != 201 or not prior <= tests.keys():
        raise ValueError('Expected all 600 tests and the original matched 201 IDs')
    return tests, sorted(prior), sorted(tests.keys() - prior)


def make_runner(arm, release, directory):
    options = {'reference': f'hermes-{arm}-luna', 'source_env': 'DOLPHINBENCH_HERMES_SOURCE',
               'python_env': 'DOLPHINBENCH_HERMES_PYTHON', 'app_python_env': 'DOLPHINBENCH_APP_PYTHON',
               'base_url_env': 'AZURE_OPENAI_BASE_URL'}
    if arm == 'lobu':
        options.update(lobu_url_env='DOLPHIN_LOBU_RELAY', lobu_workspace_env='LOBU_WORKSPACE')
    adapter = (Lobu if arm == 'lobu' else Builtin)(options, directory)
    identity = {'protocol': 'paired subscription evaluation', 'judge': JUDGE,
                'upstream': '558439cd75c400caf4806faa6fb57fa0f3be5280',
                'driver_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
                'lobu_image': IMAGE if arm == 'lobu' else None, 'skills': 'reference essentials only',
                'adapter': adapter.identity()}
    runner = harness.Runner(release, directory, adapter, identity=identity,
                            release_root=UPSTREAM, allow_paid=True)
    if arm == 'lobu':
        path = runner.adapter.home / 'lobu-costs.json'
        if not path.exists():
            save_json(path, {'ingestion': 0, 'tests': 0})
    return runner


def execute(runner, phase, persona, spec):
    global ACTIVE
    if isinstance(runner.adapter, Lobu):
        ACTIVE = (runner.adapter.lobu[persona]['agent_id'], phase)
    try:
        return runner._execute(phase, persona, spec)
    finally:
        ACTIVE = None


def ingest_pair(runners, release):
    counts = {arm: {persona: 0 for persona in release} for arm in ARMS}
    # Preserve chronology within each persona while making steady progress in all three.
    queue = deque((persona, iter(data['sessions'])) for persona, data in release.items())
    while queue:
        persona, source = queue.popleft()
        spec = next(source, None)
        if spec is None:
            continue
        queue.append((persona, source))
        for arm in ARMS:
            execute(runners[arm], 'ingestion', persona, spec)
            counts[arm][persona] += 1
        if sum(counts['lobu'].values()) % 10 == 0:
            print('Ingested paired turns', json.dumps(counts), flush=True)
    checkpoint_summary = {arm: {} for arm in ARMS}
    for arm, runner in runners.items():
        for persona, data in release.items():
            path = runner.directory / 'checkpoints' / f'{persona}.json'
            actual = {p.stem for p in (runner.directory / 'ingestion' / persona).glob('*.json')}
            expected = {str(item['id']).zfill(6) for item in data['sessions']}
            if actual != expected:
                raise ValueError(f'{arm}/{persona}: ingested history does not match the release')
            checkpoint = json.loads(path.read_text()) if path.exists() else runner.adapter.freeze(persona)
            runner.adapter.verify_checkpoint(persona, checkpoint)
            save_json(path, checkpoint)
            checkpoint_summary[arm][persona] = {'history_messages': len(actual)}
            if arm == 'lobu':
                receipts = runner.adapter._delivered(persona)
                if set(receipts) != expected:
                    raise ValueError(f'Lobu/{persona}: expected a write receipt per message')
                checkpoint_summary[arm][persona]['lobu'] = checkpoint['lobu']
        runner._collect_cost('ingestion')
    save_json(next(iter(runners.values())).directory.parent / 'verified-history.json', checkpoint_summary)


def comparable_actor_settings(settings):
    # Different providers expose different native memory tools. The paired
    # comparison requires the same model settings and benchmark app tools.
    application_tools = set()
    for tool in settings['tools']:
        if tool['name'].startswith('mcp__dolphinbench_apps__'):
            application_tools.add(tool['name'])
        if tool['name'] == 'tool_search':
            application_tools.update(re.findall(r'mcp__dolphinbench_apps__\w+(?=:)', tool['description']))
    if not application_tools:
        raise ValueError('The actor received no benchmark app tools')
    return {key: settings[key] for key in ('model', 'reasoning_effort', 'parallel_tool_calls')}, application_tools


def evaluate_pair(runners, tests, cases):
    output = {arm: {} for arm in ARMS}
    for number, (persona, case) in enumerate(cases, 1):
        spec = tests[persona, case]
        for arm in ARMS if number % 2 else ARMS[::-1]:
            runner = runners[arm]
            path = runner.directory / 'grades' / persona / f'{case}.json'
            recording = execute(runner, 'tests', persona, spec)
            install_dolphin(harness, JUDGE, runner.directory / 'substitute-judge')
            grade = json.loads(path.read_text()) if path.exists() else runner._grade(
                spec, TOOLS['align_app_calls'](recording))
            if not grade['checks']:
                raise ValueError(f'Empty grade for {arm}/{persona}/{case}')
            save_json(path, grade)
            row = recording['row']
            delay = row['duration_ms']
            value = {'pass': all(x['passed'] for x in grade['checks']), 'app_calls': len(row.get('app_calls') or []),
                     'duration_ms': delay, 'actor_settings': recording['settings'], 'judge_settings': grade['settings']}
            output[arm][f'{persona}/{case}'] = value
            if number <= 3 or number % 10 == 0:
                print('Graded', arm, persona, case, value['pass'], value['app_calls'], flush=True)
        case_key = f'{persona}/{case}'
        builtin = comparable_actor_settings(output['builtin'][case_key]['actor_settings'])
        lobu = comparable_actor_settings(output['lobu'][case_key]['actor_settings'])
        if builtin != lobu:
            raise ValueError(f'Actor settings differ on {case_key}')
        if output['builtin'][case_key]['judge_settings'] != output['lobu'][case_key]['judge_settings']:
            raise ValueError(f'Judge settings differ on {case_key}')
    return output


def run():
    snapshot('preflight', status='running')
    TOOLS['check_upstream'](UPSTREAM, BENCH / 'integrations/upstream-patches/dolphinbench-lobu-hermes.patch')
    os.environ['DOLPHIN_LOBU_RELAY'] = PROXY
    relay = ThreadingHTTPServer((PROXY_HOST, 18879), ScopeRelay)
    Thread(target=relay.serve_forever, daemon=True).start()
    release = harness.read_release(UPSTREAM)
    if set(release) != set(PERSONAS) or sum(len(p['sessions']) for p in release.values()) != 13539:
        raise ValueError('Unexpected release history size')
    tests, prior, remainder = checkpoints_and_cases(release)
    save_json(ROOT / 'case-manifest.json', {'history': {p: len(x['sessions']) for p, x in release.items()},
                                           'checkpoint': prior, 'remaining': remainder})
    smoke_cases = [('morgan', case) for case in ('001', '019', '177')]
    smoke = {'morgan': {**release['morgan'], 'sessions': release['morgan']['sessions'][:2],
                        'tests': [tests[key] for key in smoke_cases]}}
    for stage, data, cases in (('smoke', smoke, smoke_cases), ('full', release, prior)):
        parent = ROOT / stage
        with ExitStack() as stack:
            for arm in ARMS:
                stack.enter_context(harness.run_lock(parent / arm))
            runners = {arm: make_runner(arm, data, parent / arm) for arm in ARMS}
            snapshot(stage + '-ingestion', status='running')
            ingest_pair(runners, data)
            snapshot(stage + '-evaluation', status='running')
            results = evaluate_pair(runners, tests, cases)
            save_json(parent / 'checkpoint-grades.json', results)
            if stage == 'smoke':
                for runner in runners.values():
                    profile = runner.adapter.profiles / 'morgan-frozen'
                    if not (profile / '.no-bundled-skills').is_file():
                        raise ValueError('The reference no-bundled-skills marker is missing')
                    if any(path.parent.name != 'hermes-agent' for path in (profile / 'skills').rglob('SKILL.md')):
                        raise ValueError('The smoke profile includes a non-essential bundled skill')
                if any(not v['app_calls'] for arm in ARMS for v in results[arm].values()):
                    raise ValueError('Smoke gate: expected an app call in every case in both arms')
                if any(not any(v['pass'] for v in results[arm].values()) for arm in ARMS):
                    raise ValueError('Smoke gate: expected a passing task in both arms')
                print('Smoke gate passed', flush=True)
                continue
            counts = {arm: sum(v['pass'] for v in results[arm].values()) for arm in ARMS}
            snapshot('remaining-evaluation', status='running', checkpoint_201=counts)
            rest = evaluate_pair(runners, tests, remainder)
            final = {arm: {**results[arm], **rest[arm]} for arm in ARMS}
            for arm, runner in runners.items():
                if len(final[arm]) != 600:
                    raise ValueError(f'{arm}: expected exactly 600 graded task IDs')
                for persona in PERSONAS:
                    path = runner.directory / 'checkpoints' / f'{persona}.json'
                    runner.adapter.verify_checkpoint(persona, json.loads(path.read_text()))
                runner._collect_cost('tests')
            save_json(parent / 'full-grades.json', final)
            snapshot('complete', status='completed', checkpoint_201=counts,
                     full_600={arm: sum(v['pass'] for v in final[arm].values()) for arm in ARMS})


if __name__ == '__main__':
    try:
        run()
    except (Exception, SystemExit) as error:
        prev = ROOT / 'state.json'
        stage = json.loads(prev.read_text())['stage'] if prev.exists() else 'preflight'
        snapshot(stage, status='failed', error=str(error)[:1100])
        raise
