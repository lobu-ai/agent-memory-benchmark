"""Explicit custom, text-only OpenCode reader for the native V2 harness.

Keeps upstream prompts and graders. Rejects image inputs, rather than silently
removing them. Use include_images:false only for a declared text-only experiment.
"""
import asyncio
import hashlib
import json
from pathlib import Path
import threading
from integrations.opencode_reader import run_reader


def install(harness, model, output_dir):
    lock = threading.Lock()
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    if list(output.glob('*.inflight')):
        raise ValueError('Uncertain paid calls exist; reconcile captures before resuming')
    metadata = {'status': 'custom-reader-text-only', 'model': model,
                'canonical_reader': False, 'tools': 'denied',
                'usage': 'Actual HTTP usage reconciled to session totals; title calls disabled; includes reasoning',
                'sampling': 'temperature=0, max output tokens=8000 via native context hook; upstream sampling flags do not apply'}
    metadata_path = output / 'custom_reader.json'
    if metadata_path.exists() and json.loads(metadata_path.read_text()) != metadata:
        raise ValueError('Custom reader configuration changed; use a fresh output directory')
    metadata_path.write_text(json.dumps(metadata, indent=2) + '\n')

    class ReaderClient:
        async def close(self):
            pass  # OpenCode subprocesses close their private servers themselves.

    async def call_reader(_client, args, messages):
        for message in messages:
            content = message.get('content')
            if not isinstance(content, str) and (not isinstance(content, list) or
                any(part.get('type') != 'text' for part in content)):
                raise ValueError('OpenCode text-only reader cannot consume image inputs; choose a vision reader')
        prompt = ('Follow the system and user messages below as a benchmark reader. '
                  'Return the answer in the requested boxed format.\n' + json.dumps(messages, ensure_ascii=False))
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        ledger = output / 'opencode-reader-calls.jsonl'
        marker = output / f'{fingerprint}.inflight'
        result = None
        with lock:
            if ledger.exists():
                for line in ledger.read_text().splitlines():
                    recorded = json.loads(line)
                    recorded_model = recorded.get('model', {})
                    recorded_label = f"{recorded_model.get('providerID')}/{recorded_model.get('id')}"
                    if recorded.get('promptSha256') == fingerprint and recorded_label == model:
                        result = recorded
                        break
            if result is None:
                with marker.open('x') as stream:
                    stream.write('Uncertain paid call: reconcile before retrying.\n')
        if result is None:
            result = await asyncio.to_thread(_attempts, prompt, model, min(args.timeout_seconds, 300), fingerprint)
            with lock:
                with ledger.open('a') as stream:
                    stream.write(json.dumps({**result, 'promptSha256': fingerprint}) + '\n')
                    stream.flush()
                    import os
                    os.fsync(stream.fileno())
                marker.unlink()
        usage = result['usage']
        return result['text'], {'prompt_tokens': usage['promptTokens'],
            'completion_tokens': usage['completionTokens'], 'total_tokens': usage['totalTokens']}
    def _attempts(prompt, model, timeout, fingerprint, attempts=3):
        """Retry transient OpenCode failures; every failed attempt is retained with its cost."""
        import shutil
        import time
        target = output / 'captures' / fingerprint
        for number in range(1, attempts + 1):
            try:
                return run_reader(prompt, model, timeout, artifact_dir=target)
            except Exception as exc:  # noqa: BLE001 - recorded below, re-raised after the last attempt
                failed = output / 'failed-captures' / f'{fingerprint}-{number}-{time.time_ns()}'
                failed.parent.mkdir(exist_ok=True)
                if target.exists():
                    shutil.move(str(target), failed)
                cost = None
                if (failed / 'session.json').exists():
                    cost = json.loads((failed / 'session.json').read_text()).get('info', {}).get('cost')
                elif not (failed / 'http.jsonl').exists() or not any(
                        json.loads(line).get('type') == 'response' for line in (failed / 'http.jsonl').read_text().splitlines() if line.strip()):
                    cost = 0.0  # no model response was received
                with lock:
                    with (output / 'opencode-reader-failed.jsonl').open('a') as stream:
                        stream.write(json.dumps({'promptSha256': fingerprint, 'attempt': number, 'error': repr(exc)[:500],
                                                 'capture': str(failed), 'costUsd': cost}) + '\n')
                if number == attempts:
                    raise
                time.sleep(5 * number)
    harness.call_reader_model_async = call_reader
    harness.create_async_client = lambda *_args, **_kwargs: ReaderClient()  # reader authorization belongs to OpenCode
