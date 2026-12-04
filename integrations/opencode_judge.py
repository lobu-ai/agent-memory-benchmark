"""Declared substitute LLM judge, run through OpenCode or ChatGPT via Codex.

The canonical judges (Azure gpt-5.6-sol for DolphinBench, gpt-5.2 for
LongMemEval-V2) were not available. Grades from this module are labeled with
the substitute model and are never valid official submissions. Every call is
captured (HTTP bodies and exported session) and kept in a ledger keyed by
prompt SHA-256, so resumed grading reuses completed judgements instead of
paying again.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import threading
import time

from integrations.opencode_reader import run_reader
from integrations.codex_judge import REASONING_EFFORT, run_codex_judge

_LOCK = threading.Lock()
SUBSTITUTE_NOTE = 'noncanonical substitute judge; not an official grade'


class Judge:
    def __init__(self, model: str, output: Path, timeout: float = 300, attempts: int = 3):
        self.model, self.output, self.timeout, self.attempts = model, Path(output), timeout, attempts
        self.ledger = self.output / 'judge-calls.jsonl'
        self.transport = 'ChatGPT via Codex' if model.startswith('codex/') else 'OpenCode'

    def settings(self):
        if self.transport == 'ChatGPT via Codex':
            return {'model': self.model, 'reasoning_effort': REASONING_EFFORT}
        return {'model': self.model, 'temperature': 0}

    def _cached(self, fingerprint):
        if not self.ledger.exists():
            return None
        for line in self.ledger.read_text().splitlines():
            row = json.loads(line)
            if row['promptSha256'] == fingerprint and row['model'] == self.model and row['status'] == 'ok':
                return row
        return None

    def ask(self, system_prompt: str, user_prompt: str, parse):
        """Return (parsed, raw_text, usage, duration_ms). Parse failures are retried and recorded."""
        prompt = ('You are acting as a benchmark grader. Follow these grader instructions exactly.\n\n'
                  f'<grader_instructions>\n{system_prompt}\n</grader_instructions>\n\n{user_prompt}')
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        with _LOCK:
            cached = self._cached(fingerprint)
        if cached:
            return parse(cached['text']), cached['text'], cached['usage'], cached['durationMs']
        last_error = None
        self.output.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, self.attempts + 1):
            started = time.monotonic()
            capture = self.output / 'captures' / f'{fingerprint}-{attempt}-{time.time_ns()}'
            row = {'promptSha256': fingerprint, 'model': self.model, 'attempt': attempt, 'capture': str(capture),
                   'system': system_prompt, 'user': user_prompt}  # kept for judge-agreement calibration
            try:
                if self.transport == 'ChatGPT via Codex':
                    result = run_codex_judge(prompt, self.model.removeprefix('codex/'), self.timeout, artifact_dir=capture)
                else:
                    result = run_reader(prompt, self.model, self.timeout, artifact_dir=capture)
                row.update(text=result['text'], usage=result['usage'], costUsd=result['costUsd'],
                           durationMs=(time.monotonic() - started) * 1000)
                parsed = parse(result['text'])
                row['status'] = 'ok'
                return parsed, result['text'], result['usage'], row['durationMs']
            except Exception as exc:  # noqa: BLE001 - recorded, retried, then raised
                last_error = exc
                row.update(status='failed', error=repr(exc)[:500])
            finally:
                with _LOCK:
                    with self.ledger.open('a') as stream:
                        stream.write(json.dumps(row) + '\n')
        raise RuntimeError(f'Substitute judge failed after {self.attempts} attempts: {last_error!r}')


def install_dolphin(runner_module, model: str, output: Path):
    """Route DolphinBench's judge transport to the substitute; keep its prompts and parsing."""
    from graders import llm_judge
    from graders.judge_recording import record_response
    judge = Judge(model, output)
    # Only fields the upstream settings schema allows; the substitution itself is
    # declared in substitute-judge.json next to the judge ledger.
    settings = judge.settings()
    declaration = {**settings, 'replaces': 'Azure gpt-5.6-sol, medium reasoning',
                   'transport': judge.transport, 'note': SUBSTITUTE_NOTE}

    def call_judge(system_prompt, user_prompt, config, timeout=None):
        if config.get('backend') not in (None, 'azure'):
            raise ValueError('Unexpected judge backend override')
        # Written on first use: the runner rejects evidence created before its run identity.
        judge.output.mkdir(parents=True, exist_ok=True)
        (judge.output / 'substitute-judge.json').write_text(json.dumps(declaration, indent=2) + '\n')
        parsed, text, usage, duration = judge.ask(system_prompt, user_prompt, llm_judge._extract_json)
        raw = {'choices': [{'message': {'role': 'assistant', 'content': text}}],
               'usage': {'prompt_tokens': usage['promptTokens'], 'completion_tokens': usage['completionTokens'],
                         'total_tokens': usage['totalTokens']}}
        record_response(settings, [{'role': 'system', 'content': system_prompt},
                                   {'role': 'user', 'content': user_prompt}], raw, duration)
        return parsed
    llm_judge._call_judge = call_judge
    runner_module.JUDGE = dict(settings)
    return judge


def install_v2(metrics_module, model: str, output: Path):
    """Route LongMemEval-V2's evaluator chat call to the substitute; keep prompts and parsers."""
    judge = Judge(model, output)
    judge.output.mkdir(parents=True, exist_ok=True)
    (judge.output / 'substitute-judge.json').write_text(json.dumps(
        {**judge.settings(), 'replaces': 'gpt-5.2, medium reasoning (upstream default)',
         'transport': judge.transport, 'note': SUBSTITUTE_NOTE}, indent=2) + '\n')

    def call_chat_completion(*, client, model: str, messages, **_ignored):
        if client is not _SUBSTITUTE_CLIENT or model != judge.model:
            raise ValueError('Evaluator call was not routed to the declared substitute judge')
        system = '\n\n'.join(m['content'] for m in messages if m['role'] == 'system')
        user = '\n\n'.join(m['content'] for m in messages if m['role'] != 'system')
        _parsed, text, _usage, _duration = judge.ask(system, user, lambda value: value)
        if not text.strip():
            raise ValueError('Evaluator model returned empty response content.')
        return text.strip()
    metrics_module._create_openai_client = lambda **_kwargs: _SUBSTITUTE_CLIENT
    metrics_module._call_chat_completion = call_chat_completion
    return judge


_SUBSTITUTE_CLIENT = object()
