#!/usr/bin/env python3
"""DolphinBench runtime where the agent reaches memory only through read-only tools.

Same OpenCode v2 build, model, settings, HTTP capture and validation as
opencode_dolphin_runtime.py. Differences: no memories are pre-injected into
the system prompt; instead the agent gets `memory_search` / `memory_read`
tools served by memory_bridge.py over the frozen store for this persona. The
backend config comes from BENCH_MEMORY_BACKENDS (set by the adapter) and stays
in the bridge process.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integrations.opencode_dolphin_runtime import AttemptFailed, _failed_cost, captured_record  # noqa: E402

SYSTEM = ('You are a personal assistant. Use the supplied app tools to complete the user request. '
          "You also have read-only memory tools (memory_search, memory_read) over the user's earlier messages. "
          'Before acting, search them for any personal detail the request depends on (people, places, accounts, '
          'preferences, earlier decisions); if a search misses, try other keywords. '
          'Use only remembered evidence and current tool results; do not invent personal details.')


def _start_bridge(script, config):
    bridge = subprocess.Popen([sys.executable, str(Path(__file__).with_name(script))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    bridge.stdin.write(json.dumps(config) + '\n')
    bridge.stdin.flush()
    with selectors.DefaultSelector() as selector:
        selector.register(bridge.stdout, selectors.EVENT_READ)
        if not selector.select(30):
            bridge.kill()
            raise TimeoutError(f'{script} failed to initialize')
    return bridge, json.loads(bridge.stdout.readline())


def _stop(bridge):
    bridge.stdin.close()
    try:
        bridge.wait(timeout=10)
    except subprocess.TimeoutExpired:
        bridge.kill()
        bridge.wait()
    bridge.stdout.close()


def _run(payload, model, output, apps, memory):
    output.mkdir(parents=True, exist_ok=True)
    trace = output / 'http.jsonl'
    if trace.exists():
        raise FileExistsError('Capture already exists; uncertain calls cannot be repeated')
    if payload.get('memory_context'):
        raise ValueError('The tools runtime never pre-injects memories')
    with tempfile.TemporaryDirectory(prefix='dolphin-opencode-') as directory:
        root = Path(directory)
        (root / 'config').mkdir()
        config = {'agents': {'benchmark': {'mode': 'primary', 'system': SYSTEM}},
            'default_agent': 'benchmark', 'instructions': [], 'snapshot': False,
            'permissions': [{'action': '*', 'resource': '*', 'effect': 'allow'},
                *[{'action': name, 'resource': '*', 'effect': 'deny'} for name in
                  ('execute', 'shell', 'read', 'write', 'edit', 'glob', 'grep', 'webfetch',
                   'websearch', 'question', 'skill', 'subagent', 'browser')]],
            'plugins': [{'package': str(Path(__file__).with_name('opencode-recorder-tools')), 'options': {
                'trace': str(trace), 'message': payload['message'], 'system': SYSTEM, 'bridge': apps, 'memory': memory}}],
            'mcp': {'servers': {}}}
        path = root / 'opencode.json'
        env = {**os.environ, 'PWD': str(root), 'XDG_CONFIG_HOME': str(root / 'config'), 'OPENCODE_CONFIG_DIR': str(root / 'config'),
            'OPENCODE_CONFIG': str(path), 'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
            'OPENCODE_DISABLE_CLAUDE_CODE': 'true', 'OPENCODE_DISABLE_AUTOUPDATE': 'true'}
        env.pop('BENCH_MEMORY_BACKENDS', None)  # memory credentials never reach OpenCode
        from integrations.opencode_env import apply
        apply(env, config, root)
        path.write_text(json.dumps(config))
        for key in ('OPENCODE_CONFIG_CONTENT', 'OPENCODE_CLI_CONFIG_CONTENT', 'OPENCODE_SESSION_ID'):
            env.pop(key, None)
        try:
            result = subprocess.run(['opencode', 'run', '--standalone', '--agent', 'benchmark', '--model', model,
                '--format', 'json'], input=payload['message'], text=True, capture_output=True, cwd=root, env=env, timeout=300)
            stdout, stderr, failure = result.stdout, result.stderr, None if result.returncode == 0 else f'opencode exit {result.returncode}'
        except subprocess.TimeoutExpired as exc:
            decode = lambda value: value.decode(errors='replace') if isinstance(value, bytes) else (value or '')
            stdout, stderr, failure = decode(exc.stdout), decode(exc.stderr), 'opencode timed out after 300s'
        (output / 'stdout.jsonl').write_text(stdout)
        (output / 'stderr.txt').write_text(stderr)
        ids = set()
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('sessionID'):
                ids.add(event['sessionID'])
        exported_text = None
        if len(ids) == 1:
            exported = subprocess.run(['opencode', 'session', 'export', '--standalone', next(iter(ids))],
                cwd=root, env=env, text=True, capture_output=True, timeout=60)
            if exported.returncode == 0:
                exported_text = exported.stdout
                (output / 'session.json').write_text(exported_text)
        try:
            if failure:
                raise RuntimeError(failure)
            if len(ids) != 1:
                raise ValueError('Ambiguous session')
            if exported_text is None:
                raise RuntimeError('Session export failed')
            return captured_record([json.loads(line) for line in trace.read_text().splitlines()],
                json.loads(exported_text), model, payload['message'])
        except Exception as exc:
            raise AttemptFailed(str(exc), output, _failed_cost(exported_text, trace)) from exc


def run(payload, model, output):
    persona = payload['apps']['env']['DOLPHINBENCH_PERSONA']
    backends = json.loads(os.environ['BENCH_MEMORY_BACKENDS'])
    bridges = []
    try:
        try:
            app_bridge, apps = _start_bridge('mcp_bridge.py', payload['apps'])
            bridges.append(app_bridge)
            memory_bridge, memory = _start_bridge('memory_bridge.py', backends[persona])
            bridges.append(memory_bridge)
        except (TimeoutError, ValueError, KeyError) as exc:
            raise AttemptFailed(f'Bridge startup: {exc}', output, 0.0) from exc  # before any model call
        return _run(payload, model, output, apps, memory)
    finally:
        for bridge in bridges:
            _stop(bridge)


if __name__ == '__main__':
    import uuid
    target = Path(os.environ['DOLPHIN_CAPTURE_DIR']).resolve() / uuid.uuid4().hex
    try:
        print(json.dumps(run(json.load(sys.stdin), os.environ['DOLPHIN_MODEL'], target)))
    except AttemptFailed as exc:
        print(json.dumps({'attempt_failed': True, 'error': str(exc)[:2000],
                          'capture_dir': str(exc.capture_dir), 'cost_usd': exc.cost_usd}))
        raise SystemExit(3)
