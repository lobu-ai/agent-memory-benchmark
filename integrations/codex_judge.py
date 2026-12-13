"""Run a public benchmark rubric through an authenticated ChatGPT Sol session."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading


# Concurrent Codex calls; the ChatGPT session's rate limit bounds how high this can go.
_SLOTS = threading.BoundedSemaphore(int(os.environ.get('BENCH_CODEX_SLOTS', '3')))
REASONING_EFFORT = 'medium'


def run_codex_judge(prompt: str, model: str, timeout: float, *, artifact_dir: Path):
    artifact_dir.mkdir(parents=True, exist_ok=True)
    command = os.environ.get('BENCH_CODEX_BIN', 'codex')
    with _SLOTS, TemporaryDirectory(prefix='benchmark-sol-') as cwd:
        result = subprocess.run(
            [command, 'exec', '--model', model, '--ignore-user-config',
             '--disable', 'shell_tool', '--disable', 'plugins', '--ephemeral',
             '--skip-git-repo-check', '--sandbox', 'read-only', '--cd', cwd,
             '-c', f'model_reasoning_effort="{REASONING_EFFORT}"', '--json', '-'],
            input=prompt, capture_output=True, text=True, timeout=timeout, check=False,
        )
    (artifact_dir / 'codex-events.jsonl').write_text(result.stdout, encoding='utf-8')
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    completed = next((event for event in reversed(events) if event['type'] == 'turn.completed'), None)
    if result.returncode or not completed:
        error = next((event['error']['message'] for event in reversed(events)
                      if event['type'] == 'turn.failed'), None)
        raise RuntimeError(f'Codex judge failed ({result.returncode}): {error or result.stderr[-500:]}')
    items = [event['item'] for event in events if event['type'] == 'item.completed']
    if any(item['type'] not in ('reasoning', 'agent_message') for item in items):
        raise RuntimeError('Codex judge used an unexpected tool')
    messages = [item['text'] for item in items if item['type'] == 'agent_message']
    if len(messages) != 1 or not messages[0].strip():
        raise RuntimeError('Codex judge did not return exactly one verdict')
    usage = completed['usage']
    prompt_tokens, completion_tokens = usage['input_tokens'], usage['output_tokens']
    return {
        'text': messages[0],
        'usage': {
            'promptTokens': prompt_tokens,
            'completionTokens': completion_tokens,
            'totalTokens': prompt_tokens + completion_tokens,
        },
        'costUsd': None,
    }
