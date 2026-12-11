"""Score one lane with the pi agent loop in place of Hermes.

Same frozen full-history Lobu store, Lobu memory plugin code (plugin.py), mock
app tools, model, reasoning effort and judge as the paired Hermes run named in
plan.json. The agent is pi-agent-core, set up as Lobu's own agent turn sets it
up (pi_turn.mjs), with only the app tools and lobu_search / lobu_read.
"""
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import subprocess
import sys
from threading import Thread
import time
import types

ROOT = Path(sys.argv[1]).resolve()
EXP = ROOT.parent
RUNS = EXP.parent
LIVE = RUNS / 'lobu-600-chunked-20261208'
LANE = int(ROOT.name.removeprefix('lane-'))
PERSONAS = ('alex', 'morgan', 'riley')
ARM = 'pi'
PI_DIR = Path('/data/pi-runner')
NODE = '/data/node/bin/node'
APP_PREFIX = 'mcp__dolphinbench_apps__'
MEMORY_OPEN = ('\n\n<memory-context>\n[System note: The following is recalled memory context, NOT new user input. '
               "Treat as authoritative reference data — this is the agent's persistent memory and should inform all "
               'responses.]\n\n')
MEMORY_CLOSE = '\n</memory-context>'
DATE_NOTE = "The date in brackets at the start of the user's message is today's date."
BRIEF_SYSTEM = """You prepare a short checklist for an assistant that will carry out the user's request using the memories shown with it. You do not carry out the request yourself. Work only from the memories and do not guess. The date in brackets at the start of the request is today's date.

Write these five parts, in this order, and nothing else:
1. Instance: the memories (ID and date) the request is about. When several similar events, versions or periods appear, say which one the request names (the first, the latest, a dated one, or the one in force today) and which IDs are a different instance.
2. Must include: every specific those memories give that the result has to carry, copied as written: who did, decided or owns it, dates and times, numbers and amounts, names, qualifiers such as "at least", "only" or "per week", conditions, the channel and the outcome. For a review, a correction or a reply, list the full correct record, not only what was wrong.
3. Rules: any standing rule, preference or instruction the user gave earlier that governs this kind of request, quoted with its ID, and what it means here (for example decline, ask first, or use a different format). Write "none" if there is none.
4. Leave out: facts from other memories or other periods that the request did not ask for.
5. Missing: a detail the request needs that no memory shown gives, written as a search query, and the ID of any needed memory that is cut off with "\u2026" so it can be read in full. Write "none" if nothing is missing.

Keep it under 250 words."""
BRIEF_EFFORT = 'low'
BRIEF_HEAD = '\n\n## Checklist for this request\n'
BRIEF_NOTE = ('Prepared from the memories above for this request. The memories remain the source: where the checklist '
              'and a memory differ, go by the memory. Cover every "Must include" item in what you write or send, follow '
              'the rules it lists, search or read what it lists as missing, and when the request asks you to create, '
              'send, schedule or update something, do it with the app tool.\n\n')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_plugin(path):
    """Load the Hermes memory plugin outside Hermes: it needs only its base class name."""
    saved = {name: sys.modules.get(name) for name in ('agent', 'agent.memory_provider')}
    package, base = types.ModuleType('agent'), types.ModuleType('agent.memory_provider')
    base.MemoryProvider = type('MemoryProvider', (), {})
    sys.modules['agent'], sys.modules['agent.memory_provider'] = package, base
    try:
        return load('lobu_plugin', path)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def read(path):
    return json.loads(path.read_bytes())


def normalize(name):
    return name.removeprefix(APP_PREFIX)


class PiFailed(RuntimeError):
    pass


class PiAdapter:
    def __init__(self, directory, *, driver, chatgpt, plugin, plugin_sha, settings, scopes, souls, agent):
        from harness.adapter import InteractionRecord
        self.record = InteractionRecord
        self.home = directory / 'pi'
        self.home.mkdir(parents=True, exist_ok=True)
        self.driver, self.chatgpt, self.plugin, self.agent = driver, chatgpt, plugin, agent
        self.app_python = os.environ['DOLPHINBENCH_APP_PYTHON']
        self.hermes_python = os.environ['DOLPHINBENCH_HERMES_PYTHON']
        self.retries = int(os.environ.get('DOLPHINBENCH_TEST_RETRIES', '1'))
        self.script = PI_DIR / agent['script']
        plugin.PREFETCH_TIMEOUT = 30.0
        self.providers, self.systems = {}, {}
        for persona in PERSONAS:
            provider = plugin.LobuMemoryProvider()
            config = {**plugin.DEFAULTS, **settings, 'base_url': driver.FIXED_LOBU, 'workspace': driver.WORKSPACE,
                      'agent_id': scopes[persona], 'read_only': True}
            config['max_recall_results'] = max(1, min(int(config['max_recall_results']), plugin.MAX_RESULTS))
            config['search_results'] = max(1, min(int(config['search_results']), plugin.MAX_RESULTS))
            provider._config = config
            provider._client = plugin.LobuClient(driver.FIXED_LOBU, driver.WORKSPACE, driver.REAL_TOKEN, 30.0)
            self.providers[persona] = provider
            soul = souls[persona].strip()
            assert soul.count('You are Hermes Agent, a direct') == 1
            self.systems[persona] = '\n\n'.join([
                soul.replace('You are Hermes Agent, a direct', 'You are a direct'), DATE_NOTE,
                provider.system_prompt_block()])
        self.active = None
        self.memory_token = secrets.token_urlsafe(32)
        adapter = self

        class Memory(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.headers.get('Authorization') != 'Bearer ' + adapter.memory_token or adapter.active is None:
                    self.send_error(403)
                    return
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if body['name'] not in ('lobu_search', 'lobu_read'):
                        raise ValueError('not a read tool')
                    text = adapter.active.handle_tool_call(body['name'], body['arguments'])
                except Exception:
                    self.send_error(500, 'Memory call failed')
                    return
                payload = json.dumps({'content': [{'type': 'text', 'text': text}], 'isError': False}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.memory = ThreadingHTTPServer(('127.0.0.1', 0), Memory)
        self.memory.daemon_threads = True
        Thread(target=self.memory.serve_forever, daemon=True).start()
        self.memory_url = f'http://127.0.0.1:{self.memory.server_port}'
        self._identity = {
            'agent': 'pi-agent-core Agent, set up as in Lobu agent turns', **agent,
            'packages': {name: read(PI_DIR / 'node_modules/@mariozechner' / name / 'package.json')['version']
                         for name in ('pi-agent-core', 'pi-ai')},
            'script_sha256': sha256(self.script.read_bytes()).hexdigest(), 'plugin_sha256': plugin_sha,
            'system_sha256': {p: sha256(text.encode()).hexdigest() for p, text in self.systems.items()},
            'lobu': settings, 'tools': 'supplied mock apps, lobu_search, lobu_read',
            'brief': {'system_sha256': sha256(BRIEF_SYSTEM.encode()).hexdigest(),
                      'note_sha256': sha256((BRIEF_HEAD + BRIEF_NOTE).encode()).hexdigest(),
                      'effort': BRIEF_EFFORT,
                      'call': 'one model call with no tools, same model, before the agent turn'},
            'chatgpt_subscription': {'provider': 'openai-codex', 'base_url': chatgpt.CODEX_BASE_URL,
                                     'login': 'Hermes device login, refreshed by the controller', 'official': False}}

    def identity(self):
        return self._identity

    def total_cost_usd(self, phase):
        return 0.0

    def freeze(self, persona):
        raise RuntimeError('The pi arm reads a frozen store and never ingests')

    def verify_checkpoint(self, persona, checkpoint):
        return None

    def _token(self):
        self.chatgpt.refresh_login(self.hermes_python)
        home = self.chatgpt.auth_home()
        with self.chatgpt.locked(home, self.chatgpt.fcntl.LOCK_SH):
            return read(home / 'auth.json')['providers']['openai-codex']['tokens']['access_token']

    def _brief(self, request, block):
        """One model call with no tools that writes the checklist for this request."""
        path = self.home / 'briefs' / request.persona / f'{request.interaction_id}.json'
        if path.is_file():
            return read(path)['text']
        payload = {**{key: self.agent[key] for key in ('model', 'contextWindow', 'maxTokens')},
                   'effort': BRIEF_EFFORT, 'maxTurns': 2, 'baseUrl': self.chatgpt.CODEX_BASE_URL, 'system': BRIEF_SYSTEM,
                   'prompt': request.dated_message + MEMORY_OPEN + block + MEMORY_CLOSE, 'tools': []}
        error = None
        for number in range(1, self.retries + 2):
            if number > 1:
                time.sleep(15)
            started = time.monotonic()
            try:
                result = subprocess.run([NODE, str(self.script)], input=json.dumps(payload), text=True,
                                        capture_output=True, timeout=self.agent['timeout'], cwd=PI_DIR,
                                        env={'PATH': os.environ.get('PATH', ''), 'HOME': str(self.home),
                                             'PI_TURN_API_KEY': self._token()})
            except subprocess.TimeoutExpired:
                error = 'brief call timed out'
                continue
            lines = result.stdout.strip().splitlines()
            if result.returncode or not lines:
                error = f'brief call exited {result.returncode}: {result.stderr.strip()[-300:]}'
                continue
            try:
                outcome = json.loads(lines[-1])
            except ValueError:
                error = 'brief call printed an incomplete transcript'
                continue
            if outcome.get('error'):
                error = 'brief call: ' + str(outcome['error'])
                continue
            last = outcome['messages'][-1]
            text = ''.join(p['text'] for p in last['content'] if p['type'] == 'text').strip()
            if not text:
                error = 'brief call returned no text'
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'text': text, 'seconds': time.monotonic() - started, 'attempt': number,
                                        'usage': last.get('usage')}))
            return text
        raise PiFailed(error)

    def _attempt(self, request, system, prompt, number):
        bridge = subprocess.Popen([sys.executable, str(self.driver.BENCH / 'integrations/mcp_bridge.py')],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            bridge.stdin.write(json.dumps(request.apps) + '\n')
            bridge.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(bridge.stdout, selectors.EVENT_READ)
                if not selector.select(30):
                    return {'error': 'mock apps did not start'}, []
            apps = json.loads(bridge.stdout.readline())
            tools = [{'name': APP_PREFIX + tool['name'], 'target': tool['name'],
                      'description': tool.get('description') or '', 'parameters': tool['inputSchema'],
                      'url': apps['url'], 'token': apps['token']} for tool in apps['tools']]
            tools += [{'name': schema['name'], 'target': schema['name'], 'description': schema['description'],
                       'parameters': schema['parameters'], 'url': self.memory_url, 'token': self.memory_token}
                      for schema in self.providers[request.persona].get_tool_schemas()]
            surface = [{'type': 'function', 'name': tool['name'], 'description': tool['description'],
                        'parameters': tool['parameters']} for tool in tools]
            payload = {**{key: self.agent[key] for key in ('model', 'effort', 'maxTurns', 'contextWindow', 'maxTokens')},
                       'baseUrl': self.chatgpt.CODEX_BASE_URL, 'system': system, 'prompt': prompt, 'tools': tools}
            trace = self.home / 'traces' / request.persona / f'{request.interaction_id}-a{number:02d}.json'
            trace.parent.mkdir(parents=True, exist_ok=True)
            try:
                result = subprocess.run([NODE, str(self.script)], input=json.dumps(payload), text=True,
                                        capture_output=True, timeout=self.agent['timeout'], cwd=PI_DIR,
                                        env={'PATH': os.environ.get('PATH', ''), 'HOME': str(self.home),
                                             'PI_TURN_API_KEY': self._token()})
            except subprocess.TimeoutExpired:
                return {'error': f"pi turn timed out after {self.agent['timeout']}s"}, surface
            lines = result.stdout.strip().splitlines()
            if result.returncode or not lines:
                (trace.with_suffix('.stderr')).write_text(result.stderr[-4000:])
                return {'error': f'pi turn exited {result.returncode}: {result.stderr.strip()[-300:]}'}, surface
            trace.write_text(lines[-1])
            try:
                return json.loads(lines[-1]), surface
            except ValueError:
                return {'error': 'pi turn printed an incomplete transcript'}, surface
        finally:
            bridge.stdin.close()
            try:
                bridge.wait(timeout=10)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait()
            bridge.stdout.close()

    def run_interaction(self, request):
        if request.phase != 'tests':
            raise RuntimeError('The pi arm only runs tests')
        provider = self.providers[request.persona]
        system = self.systems[request.persona]
        block = provider.prefetch(request.dated_message[:2000])
        if not block:
            raise PiFailed('Lobu recall returned nothing')
        brief = self._brief(request, block)
        # The harness accepts the request followed by one recalled-memory block, so the checklist goes inside it.
        brief = brief.replace('memory-context>', 'memory context>')
        prompt = request.dated_message + MEMORY_OPEN + block + BRIEF_HEAD + BRIEF_NOTE + brief + MEMORY_CLOSE
        state = Path(request.apps['env']['DOLPHINBENCH_STATE_PATH'])
        log = Path(request.apps['env']['DOLPHINBENCH_LOG_PATH'])
        initial = state.read_bytes()
        attempts = []
        journal = self.home / 'attempts' / request.persona / f'{request.interaction_id}.json'
        journal.parent.mkdir(parents=True, exist_ok=True)
        self.active = provider
        try:
            for number in range(1, self.retries + 2):
                if number > 1:
                    state.write_bytes(initial)
                    log.write_text('')
                    time.sleep(min(60, 15 * (number - 1)))
                started = time.monotonic()
                outcome, surface = self._attempt(request, system, prompt, number)
                duration = (time.monotonic() - started) * 1000
                attempts.append({'attempt': number, 'driver_ok': not outcome.get('error'),
                                 'driver_error': outcome.get('error'), 'latency_seconds': duration / 1000,
                                 'turns': outcome.get('turns')})
                journal.write_text(json.dumps(attempts))
                if not outcome.get('error'):
                    break
        finally:
            self.active = None
        if outcome.get('error'):
            raise PiFailed(outcome['error'])
        first, *rest = outcome['messages']
        sent = first['content'] if isinstance(first['content'], str) else ''.join(
            part['text'] for part in first['content'] if part['type'] == 'text')
        assert first['role'] == 'user' and sent == prompt
        messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}]
        durations = iter(outcome.get('durations') or [])
        for message in rest:
            if message['role'] == 'assistant':
                usage = message['usage']
                converted = {'role': 'assistant',
                             'content': ''.join(p['text'] for p in message['content'] if p['type'] == 'text'),
                             'usage': {'input_tokens': usage['input'], 'output_tokens': usage['output'],
                                       'cache_read_tokens': usage['cacheRead'],
                                       'cache_write_tokens': usage['cacheWrite']}}
                calls = [{'id': p['id'], 'name': p['name'], 'arguments': p['arguments']}
                         for p in message['content'] if p['type'] == 'toolCall']
                if calls:
                    converted['tool_calls'] = calls
                spent = next(durations, None)
                if spent:
                    converted['duration_ms'] = spent
                messages.append(converted)
            elif message['role'] == 'toolResult':
                messages.append({'role': 'tool', 'tool_call_id': message['toolCallId'],
                                 'content': '\n'.join(p['text'] for p in message['content'] if p['type'] == 'text')})
            else:
                raise PiFailed(f"unexpected {message['role']} message in the pi transcript")
        settings = {'model': self.agent['model'], 'reasoning_effort': self.agent['effort'],
                    'parallel_tool_calls': True, 'tools': surface}
        return self.record(settings, messages, duration, attempts)


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    driver = load('driver', RUNS / 'full-paired-20261207' / 'driver.py')
    seed = load('seed', RUNS / 'lobu-600-chunked-seed-20261208.py')
    plan = read(EXP / 'plan.json')
    driver.FIXED_LOBU = seed.RUNTIME = plan['lobu_url']
    plugin_bytes = (EXP / 'plugin.py').read_bytes()
    assert sha256(plugin_bytes).hexdigest() == plan['plugin_sha256']
    plugin = load_plugin(EXP / 'plugin.py')
    settings = plan['lobu']
    cases = [row for row in plan['cases'] if row['lane'] == LANE]
    release = driver.harness.read_release(driver.UPSTREAM)
    tests, _, _ = driver.checkpoints_and_cases(release)
    baseline_cases = read(LIVE / 'results.json')['cases']
    paired_cases = {}
    for lane in sorted((RUNS / plan['paired_with']).glob('lane-*/results.json')):
        paired_cases.update(read(lane))
    progress = ROOT / 'results.json'
    results = read(progress) if progress.exists() else {}

    def status(stage, **fields):
        seed.save_json(ROOT / 'status.json', {
            'stage': stage, 'graded': len(results), 'passed': sum(r['passed'] for r in results.values()),
            'paired_passed': sum(r['wide_passed'] for r in results.values()),
            'total': len(cases), 'updated': time.time(), **fields})

    status('preparing')
    limit = int(sys.argv[sys.argv.index('--limit') + 1]) if '--limit' in sys.argv else None
    try:
        driver.TOOLS['check_upstream'](driver.UPSTREAM,
                                       driver.BENCH / 'integrations/upstream-patches/dolphinbench-lobu-hermes.patch')
        target = read(LIVE / 'evaluation-plan.json')
        assert plan['agent']['model'] == target['model']
        souls = {}
        for p in PERSONAS:
            index = seed.coverage(p)
            assert index['pending'] == 0 and not index['capped'] and index['status'] == 'complete'
            souls[p] = (LIVE / 'evaluation' / 'hermes' / 'profiles' / f'{p}-frozen' / 'SOUL.md').read_text()
            assert target['instruction'] in souls[p]
        with ExitStack() as stack:
            directory = ROOT / ARM
            stack.enter_context(driver.harness.run_lock(directory))
            adapter = PiAdapter(directory, driver=driver, chatgpt=driver.chatgpt, plugin=plugin,
                                plugin_sha=plan['plugin_sha256'], settings=settings,
                                scopes={p: seed.scope(p) for p in PERSONAS}, souls=souls, agent=plan['agent'])
            identity = {'protocol': 'paired subscription evaluation, pi agent loop', 'judge': driver.JUDGE,
                        'upstream': '558439cd75c400caf4806faa6fb57fa0f3be5280',
                        'scorer_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
                        'lobu_url': plan['lobu_url'], 'server_bundle_sha256': plan.get('server_bundle_sha256'),
                        'adapter': adapter.identity()}
            runner = driver.harness.Runner(release, directory, adapter, identity=identity,
                                           release_root=driver.UPSTREAM, allow_paid=True)
            judge = driver.install_dolphin(driver.harness, driver.JUDGE, ROOT / 'substitute-judge')
            judge.attempts = 2
            done = failures = 0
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
                start = time.monotonic()
                try:
                    record = runner._execute('tests', p, spec)
                except PiFailed as exc:
                    # Leave the case ungraded so a rerun retries it; one transport failure must not end the lane.
                    print(json.dumps({'case': key, 'skipped': str(exc)[:300]}), flush=True)
                    for suffix in ('.inflight', '.returned'):
                        path.with_suffix(suffix).unlink(missing_ok=True)
                    failures += 1
                    if failures >= 6:
                        raise
                    continue
                failures = 0
                system = record['row']['messages'][0]['content']
                assert target['instruction'] in system and 'Lobu is your long-term memory of the user' in system
                assert record['settings']['model'] == target['model']
                names = {t['name'] for t in record['settings']['tools']}
                assert names - {'lobu_search', 'lobu_read'} and all(
                    n.startswith(APP_PREFIX) for n in names - {'lobu_search', 'lobu_read'})
                user = record['row']['messages'][1]['content']
                _, _, context = user.partition('<memory-context>')
                context = context.partition('</memory-context>')[0]
                assert context.count(BRIEF_HEAD) == 1
                context = context.partition(BRIEF_HEAD)[0].strip()
                preview_ids = [int(v) for v in re.findall(r'^- \[(\d+)\]', context, re.M)]
                assert 0 < len(preview_ids) <= settings['max_recall_results']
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
                    'wide_passed': paired_cases[key]['passed'],
                    'preview_items': len(preview_ids), 'preview_chars': len(context),
                    'all_source_ids_in_preview': needed <= set(preview_ids),
                    'all_source_ids_before_action': needed <= before_action,
                    'expected_action_made': expected in app, 'app_calls': len(app),
                    'search_calls': list(memory.values()).count('lobu_search'),
                    'read_calls': list(memory.values()).count('lobu_read'),
                    'model_turns': record['attempts'][-1]['turns'], 'attempts': len(record['attempts']),
                    'actor_seconds': round(record['row']['duration_ms'] / 1000, 2),
                    'brief_seconds': round(read(adapter.home / 'briefs' / p / f'{c}.json')['seconds'], 2) if (adapter.home / 'briefs' / p / f'{c}.json').is_file() else None,
                    'wall_seconds': round(time.monotonic() - start, 2)}
                seed.save_json(progress, results)
                done += 1
                print(json.dumps({'case': key, **results[key]}), flush=True)
            remaining = len([c for c in cases if c['case'] not in results])
            status('completed' if not remaining else 'partial', remaining=remaining)
    except Exception as exc:
        status('failed', reason=f'{type(exc).__name__}: {str(exc)[:400]}')
        raise


if __name__ == '__main__':
    main()
