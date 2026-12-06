#!/usr/bin/env python3
"""DolphinBench runtime using isolated OpenCode v2 and native HTTP capture.

Only the supplied mock MCP server is enabled. Trace files contain actual model
bodies, without HTTP headers. Unsupported transports/shapes fail closed.
"""
from __future__ import annotations
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if not __package__:
    # Launched by absolute path from an empty working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _response_chunks(body):
    if body.lstrip().startswith('{'):
        return [json.loads(body)]
    return [json.loads(line[5:]) for line in body.splitlines()
            if line.startswith('data:') and line[5:].strip() != '[DONE]']


def decode_response(body, *, allow_length=False):
    finishes = {'stop', 'tool_calls'} | ({'length'} if allow_length else set())
    if body.lstrip().startswith('{'):
        doc = json.loads(body)
        if 'choices' not in doc:
            raise ValueError('Recorder supports OpenAI Chat Completions only')
        if len(doc['choices']) != 1 or doc['choices'][0].get('finish_reason') not in finishes:
            raise ValueError('Incomplete or multiple response candidates')
        return doc['choices'][0]['message'], doc['usage']
    content, tools, usage, finished = '', {}, None, False
    for line in body.splitlines():
        if not line.startswith('data:') or line[5:].strip() == '[DONE]':
            continue
        chunk = json.loads(line[5:])
        if chunk.get('usage'):
            usage = chunk['usage']
        for choice in chunk.get('choices', []):
            if choice.get('index', 0) != 0:
                raise ValueError('Multiple candidates are unsupported')
            delta = choice.get('delta', {})
            content += delta.get('content') or ''
            for call in delta.get('tool_calls') or []:
                target = tools.setdefault(call['index'], {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                target['id'] += call.get('id') or ''
                for key in ('name', 'arguments'):
                    target['function'][key] += call.get('function', {}).get(key) or ''
            if choice.get('finish_reason'):
                if choice['finish_reason'] not in finishes:
                    raise ValueError('Incomplete response')
                finished = True
    if not finished or usage is None:
        raise ValueError('Missing complete response or actual per-response usage')
    message = {'role': 'assistant', 'content': content}
    if tools:
        message['tool_calls'] = [tools[k] for k in sorted(tools)]
    return message, usage


def clean_message(message):
    result = {k: message[k] for k in ('role', 'content', 'tool_call_id') if k in message}
    if result.get('content') is None:
        result['content'] = ''
    if message.get('tool_calls'):
        result['tool_calls'] = [{'id': c['id'], 'name': c['function']['name'],
            'arguments': json.loads(c['function']['arguments'])} for c in message['tool_calls']]
    return result


def captured_record(events, exported, requested_model, dated_message, *, allow_length=False):
    requests = [e for e in events if e['type'] == 'request']
    responses = [e for e in events if e['type'] == 'response']
    if not requests or len(requests) != len(responses):
        raise ValueError('Missing request/response capture')
    info = exported['info']
    if info.get('outcome') != 'succeeded':
        raise ValueError('Agent did not complete')
    actual = info['model']
    if f"{actual['providerID']}/{actual['id']}" != requested_model:
        raise ValueError('Requested model differs from actual model')
    messages, settings, previous_inputs = [], None, []
    totals = [0, 0]
    previous_length = False
    continuation = 'Your last response hit the output token limit (stop reason: length). Do not apologize, recap, or repeat yourself. Break the remaining work into smaller pieces.'
    for request, response in zip(requests, responses, strict=True):
        if (request['sessionID'] != info['id'] or response['sessionID'] != info['id'] or response['status'] != 200
                or request.get('kind') != 'primary' or response.get('kind') != 'primary'):
            raise ValueError('Capture includes failed or unrelated request')
        body = json.loads(request['body'])
        inputs = body['messages']
        if not previous_inputs and sum(m['role'] == 'user' for m in inputs) != 1:
            raise ValueError('Initial request must contain exactly one user message')
        # Persisted request contexts are authoritative; never reconstruct hidden
        # system prompts or silently discard a context rewrite.
        if [clean_message(m) for m in inputs[:len(previous_inputs)]] != [clean_message(m) for m in previous_inputs]:
            raise ValueError('Model input context is not append-only')
        added = inputs[len(previous_inputs):]
        for added_message in added:
            if added_message['role'] == 'user' and messages:
                if not (allow_length and previous_length and added_message.get('content') == continuation):
                    raise ValueError('Unexpected additional user input')
        if any(m['role'] == 'assistant' for m in added):
            raise ValueError('Uncaptured assistant input')
        messages.extend(clean_message(m) for m in added)
        call_settings = {k: body[k] for k in ('model', 'tools', 'temperature', 'top_p', 'max_tokens', 'max_completion_tokens', 'reasoning_effort') if k in body}
        assistant, usage = decode_response(response['body'], allow_length=allow_length)
        previous_length = any(choice.get('finish_reason') == 'length'
            for chunk in _response_chunks(response['body']) for choice in chunk.get('choices', []))
        record = clean_message(assistant)
        record['usage'] = usage
        record['settings'] = call_settings
        messages.append(record)
        previous_inputs = inputs + [assistant]
        totals[0] += usage['prompt_tokens']
        totals[1] += usage['completion_tokens']
        if settings is None:
            settings = call_settings
    users = [m['content'] for m in messages if m['role'] == 'user']
    if not users or users[0] != dated_message or any(user != continuation for user in users[1:]) or (len(users) > 1 and not allow_length):
        raise ValueError('User input changed or additional user content injected')
    tokens = info['tokens']
    cache = tokens.get('cache', {})
    if totals != [tokens['input'] + cache.get('read', 0) + cache.get('write', 0), tokens['output'] + tokens.get('reasoning', 0)]:
        raise ValueError('Captured response usage differs from complete session usage')
    return {'capture_complete': True, 'settings': settings, 'messages': messages, 'cost_usd': info['cost']}


def _run(payload, model, output, bridge):
    output.mkdir(parents=True, exist_ok=True)
    trace = output / 'http.jsonl'
    if trace.exists():
        raise FileExistsError('Capture already exists; uncertain calls cannot be repeated')
    with tempfile.TemporaryDirectory(prefix='dolphin-opencode-') as directory:
        root = Path(directory)
        (root / 'config').mkdir()
        system = ('You are a personal assistant. Use the supplied app tools to complete the user request. '
                  'Use only remembered evidence and current tool results; do not invent personal details.\n'
                  'Remembered prior interactions:\n' + json.dumps(payload['memory_context'], ensure_ascii=False))
        config = {'agents': {'benchmark': {'mode': 'primary', 'system': system}},
            'default_agent': 'benchmark', 'instructions': [], 'snapshot': False,
            'permissions': [{'action': '*', 'resource': '*', 'effect': 'allow'},
                *[{'action': name, 'resource': '*', 'effect': 'deny'} for name in
                  ('execute', 'shell', 'read', 'write', 'edit', 'glob', 'grep', 'webfetch',
                   'websearch', 'question', 'skill', 'subagent', 'browser')]],
            'plugins': [{'package': str(Path(__file__).with_name('opencode-recorder')), 'options': {
                'trace': str(trace), 'message': payload['message'], 'system': system, 'bridge': bridge}}],
            'mcp': {'servers': {}}}
        path = root / 'opencode.json'
        env = {**os.environ, 'PWD': str(root), 'XDG_CONFIG_HOME': str(root / 'config'), 'OPENCODE_CONFIG_DIR': str(root / 'config'),
            'OPENCODE_CONFIG': str(path), 'OPENCODE_DISABLE_PROJECT_CONFIG': 'true',
            'OPENCODE_DISABLE_CLAUDE_CODE': 'true', 'OPENCODE_DISABLE_AUTOUPDATE': 'true'}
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
            # Partial output still names the session, so its actual cost can be exported.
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
        exported_text, export_error = None, 'Session export failed'
        if len(ids) == 1:
            try:
                exported = subprocess.run(['opencode', 'session', 'export', '--standalone', next(iter(ids))],
                    cwd=root, env=env, text=True, capture_output=True, timeout=180)
                if exported.returncode == 0:
                    exported_text = exported.stdout
                    (output / 'session.json').write_text(exported_text)
            except subprocess.TimeoutExpired:
                export_error = 'Session export timed out after 180s'
        try:
            if failure:
                raise RuntimeError(failure)
            if len(ids) != 1:
                raise ValueError('Ambiguous session')
            if exported_text is None:
                raise RuntimeError(export_error)
            return captured_record([json.loads(line) for line in trace.read_text().splitlines()],
                json.loads(exported_text), model, payload['message'])
        except Exception as exc:
            cost = _failed_cost(exported_text, trace)
            if cost is None and failure is None:
                # The run finished, so every step reported its cost.
                cost = _step_cost(stdout)
            raise AttemptFailed(str(exc), output, cost) from exc


class AttemptFailed(Exception):
    def __init__(self, message, capture_dir, cost_usd):
        super().__init__(message)
        self.capture_dir = capture_dir
        self.cost_usd = cost_usd


def _failed_cost(exported_text, trace):
    """Actual reported cost of a failed attempt; None only when it is unknowable."""
    if exported_text:
        try:
            cost = json.loads(exported_text)['info']['cost']
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                return float(cost)
        except (ValueError, KeyError, TypeError):
            pass
    if not trace.exists() or not any(json.loads(line).get('type') == 'response'
                                     for line in trace.read_text().splitlines() if line.strip()):
        return 0.0  # No model response was received, so no completion was charged.
    return None


def _step_cost(stdout):
    """Sum of the per-step costs OpenCode printed for a run that exited normally."""
    total = 0.0
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get('type') == 'step_finish':
            cost = (event.get('part') or {}).get('cost')
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
                return None
            total += cost
    return total


def run(payload, model, output):
    import selectors
    # Controller owns one persistent connection to exactly the supplied MCP.
    # The model sees only tool schemas, never controller paths or bridge token.
    bridge = subprocess.Popen([sys.executable, str(Path(__file__).with_name('mcp_bridge.py'))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        bridge.stdin.write(json.dumps(payload['apps']) + '\n')
        bridge.stdin.flush()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(bridge.stdout, selectors.EVENT_READ)
                if not selector.select(30):
                    raise TimeoutError('Mock MCP failed to initialize')
            settings = json.loads(bridge.stdout.readline())
        except (TimeoutError, ValueError) as exc:
            raise AttemptFailed(f'Mock MCP bridge: {exc}', output, 0.0) from exc  # before any model call
        return _run(payload, model, output, settings)
    finally:
        bridge.stdin.close()
        try:
            bridge.wait(timeout=10)
        except subprocess.TimeoutExpired:
            bridge.kill()
            bridge.wait()
        bridge.stdout.close()


if __name__ == '__main__':
    # A unique durable directory keeps paid-call evidence even on validation failure.
    import uuid
    target = Path(os.environ['DOLPHIN_CAPTURE_DIR']).resolve() / uuid.uuid4().hex
    try:
        print(json.dumps(run(json.load(sys.stdin), os.environ['DOLPHIN_MODEL'], target)))
    except AttemptFailed as exc:
        # The adapter records this attempt (evidence and actual cost) before any retry.
        print(json.dumps({'attempt_failed': True, 'error': str(exc)[:2000],
                          'capture_dir': str(exc.capture_dir), 'cost_usd': exc.cost_usd}))
        raise SystemExit(3)
