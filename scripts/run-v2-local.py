#!/usr/bin/env python3
"""Run matched five-arm text-only V2 evaluation on an explicit disposable Lobu.

Does not start servers, download data, install packages or select cloud contexts.
The native harness retains prompting, context budgeting and deterministic grading.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True, help='Output from prepare-v2-subset.py')
    parser.add_argument('--output', type=Path, required=True, help='New, empty run directory')
    parser.add_argument('--model', default='opencode-go/deepseek-v4.1-flash')
    parser.add_argument('--context-tokens', type=int, default=16000)
    parser.add_argument('--source-head-chars', type=int, default=0,
        help='Uniform prefix per retrieved source after ranking; 0 preserves complete states')
    parser.add_argument('--require-indexed', action='store_true', help='Refuse raw/hybrid reader calls until every source has a completed public indexing receipt')
    parser.add_argument('--index-wait-seconds', type=float, default=300)
    parser.add_argument('--runtime-ref', help='Exact verified Lobu runtime version for this run')
    parser.add_argument('--arms', nargs='+', choices=['none', 'fts', 'lobu', 'ontology', 'hybrid'],
        help='Run only selected arms; omitted arms are not claimed as complete')
    parser.add_argument('--resume', action='store_true', help='Reuse reconciled call ledgers; uncertain calls still fail closed')
    parser.add_argument('--reader-concurrency', type=int, default=1, help='Concurrent reader sessions per arm')
    parser.add_argument('--judge-model', help='Declared noncanonical substitute evaluator for LLM-graded questions (OpenCode)')
    parser.add_argument('--parallel-arms', action='store_true', help='Run selected arms concurrently')
    args = parser.parse_args()
    if not math.isfinite(args.index_wait_seconds) or args.index_wait_seconds <= 0:
        parser.error("index-wait-seconds must be finite and positive")
    args.inputs = args.inputs.resolve()
    args.output = args.output.resolve()
    manifest = json.loads((args.inputs / 'manifest.json').read_text())
    for name, digest in manifest['files'].items():
        if hashlib.sha256((args.inputs / name).read_bytes()).hexdigest() != digest:
            parser.error('Input changed after subset preparation')
    # Same audited loopback-only bootstrap as the existing conformance suite.
    spec = importlib.util.spec_from_file_location('ontology_client', ROOT / 'scripts/ontology-benchmark.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = module.Client(args.base_url)
    args.output.mkdir(parents=True, exist_ok=args.resume)
    identity = {'manifest': manifest, 'model': args.model, 'context_tokens': args.context_tokens,
        'sampling': {'temperature': 0, 'max_tokens_per_response': 8000,
            'length_continuation': 'OpenCode automatic continuation, fully captured and charged'}}
    if args.source_head_chars:
        if args.source_head_chars < 0:
            parser.error('source-head-chars must be nonnegative')
        identity['source_head_chars'] = args.source_head_chars
    if args.require_indexed:
        identity['require_indexed'] = True
        identity['index_wait_seconds'] = args.index_wait_seconds
    if args.runtime_ref:
        identity['runtime_ref'] = args.runtime_ref
    if args.judge_model:
        identity['substitute_judge'] = args.judge_model
    identity_path = args.output / 'run-identity.json'
    if identity_path.exists() and json.loads(identity_path.read_text()) != identity:
        raise ValueError('Resume inputs or reader settings differ')
    identity_path.write_text(json.dumps(identity, indent=2) + '\n')
    env = {**os.environ, 'LOBU_BASE_URL': args.base_url, 'LOBU_ORG_SLUG': client.org,
        'LOBU_API_TOKEN': client.token, 'LOBU_OVERFETCH': '8', 'LOBU_QUERY_REWRITE': '0',
        'LOBU_REQUIRE_INDEXED': '1' if args.require_indexed else '0',
        'LOBU_INDEX_WAIT': str(args.index_wait_seconds), 'LOBU_CHUNK_TURNS': '0', 'LOBU_ENHANCED': '0', 'LOBU_EMBED_WAIT': '60'}
    configurations = {
        'none': {'memory_type': 'benchmark_fts', 'memory_params': {'mode': 'empty'}},
        'fts': {'memory_type': 'benchmark_fts', 'memory_params': {'mode': 'fts'}},
        'lobu': {'memory_type': 'benchmark_command', 'memory_params': {'argv': [sys.executable, str(ROOT / 'adapters/lobu_adapter.py')]}},
        **{k: {'memory_type': 'benchmark_lobu_ontology', 'memory_params': {'base_url': args.base_url, 'retrieval': k}}
           for k in ('ontology', 'hybrid')}}
    summary = {'status': 'bounded-custom-text-only-comparison', 'canonical_reader': False,
        'manifest': manifest, 'model': args.model, 'context_tokens': args.context_tokens,
        'ontology': 'deterministic typed trajectory/state records and edges; no LLM extraction or inference', 'arms': {}}
    summary['implementation_sha256'] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for folder in ('integrations', 'adapters') for path in sorted((ROOT / folder).rglob('*'))
        if path.is_file() and path.suffix in {'.py', '.ts'}}
    summary['python'] = sys.version
    summary['runtime_ref'] = args.runtime_ref
    previous = args.output / 'comparison.json'
    if args.resume and previous.exists():
        # Staged invocations (--arms) accumulate; completed arms are re-read below.
        summary['arms'] = {name: value for name, value in json.loads(previous.read_text())['arms'].items()
                           if value.get('status') != 'failed'}
    def run_arm(name, config):
        config['memory_params'].update(include_images=False, top_k=8)
        if args.require_indexed:
            config['memory_params'].update(require_indexed=True, index_wait_seconds=args.index_wait_seconds,
                timeout_seconds=max(300, args.index_wait_seconds + 60))
        if args.source_head_chars:
            config['memory_params']['source_head_chars'] = args.source_head_chars
        path = args.output / f'{name}.config.json'
        if path.exists() and json.loads(path.read_text()) != config:
            raise ValueError('Resume configuration differs')
        path.write_text(json.dumps(config, indent=2))
        directory = args.output / name
        command = [sys.executable, '-m', 'integrations.run_upstream', 'longmemeval-v2', '--upstream', str(args.upstream.resolve()),
            '--opencode-reader', args.model, *(['--opencode-judge', args.judge_model] if args.judge_model else []),
            '--', '--domain', manifest['domain'],
            '--questions-path', str(args.inputs / 'questions.json'), '--haystack-path', str(args.inputs / 'haystack.json'),
            '--trajectories-path', str(args.inputs / 'trajectories.jsonl'), '--memory-config-path', str(path),
            '--output-dir', str(directory), '--memory-context-max-tokens', str(args.context_tokens),
            '--reader-max-concurrent-requests', str(args.reader_concurrency)]
        print('Running', name, flush=True)
        if not (args.resume and (directory / 'aggregated_metrics.json').exists()):
            directory.mkdir(parents=True, exist_ok=True)
            snapshot_path = directory / 'implementation-before-arm.json'
            if not snapshot_path.exists():
                snapshot_path.write_text(json.dumps({str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for folder in ('integrations', 'adapters', 'scripts')
                    for path in sorted((ROOT / folder).rglob('*')) if path.is_file() and path.suffix in {'.py', '.ts'}}, indent=2) + '\n')
            with (args.output / f'{name}.log').open('a') as log:
                subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        print('Finished', name, flush=True)
        metrics = json.loads((directory / 'aggregated_metrics.json').read_text())
        calls = [json.loads(line) for line in (directory / 'opencode-reader-calls.jsonl').read_text().splitlines()]
        judge_ledger = directory / 'substitute-judge' / 'judge-calls.jsonl'
        judge_calls = [json.loads(line) for line in judge_ledger.read_text().splitlines()] if judge_ledger.exists() else []
        return {'overall': metrics['overall'], 'reader_cost_usd': sum(c['costUsd'] for c in calls),
            'reader_calls': len(calls), 'reader_model_requests': sum(
                e['type'] == 'request' for c in calls for e in c['httpTrace']),
            'judge_model': args.judge_model, 'judge_calls': len(judge_calls),
            'judge_cost_usd': sum(c.get('costUsd') or 0 for c in judge_calls),
            'tokens': metrics['tokens'], 'memory_query': metrics['memory_query'],
            'runtime_versions': sorted({c['runtimeVersion'] for c in calls}), 'command': command}

    selected = [(name, config) for name, config in configurations.items() if not args.arms or name in args.arms]
    from concurrent.futures import ThreadPoolExecutor
    failures = []
    with ThreadPoolExecutor(max_workers=len(selected) if args.parallel_arms else 1) as pool:
        futures = {name: pool.submit(run_arm, name, config) for name, config in selected}
        for name, future in futures.items():
            try:
                summary['arms'][name] = future.result()
            except Exception as exc:  # noqa: BLE001 - other arms keep their results
                failures.append(name)
                summary['arms'][name] = {'status': 'failed', 'error': repr(exc)[:500]}
            (args.output / 'comparison.json').write_text(json.dumps(summary, indent=2) + '\n')
    if failures:
        print(json.dumps(summary['arms'], indent=2))
        raise SystemExit(f'Arms failed: {failures}')
    print(json.dumps(summary['arms'], indent=2))


if __name__ == '__main__':
    main()
