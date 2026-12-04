#!/usr/bin/env python3
"""Disclosed native DolphinBench action smoke; never a full benchmark score.

Use the first chronological Morgan ingestion message and first published test.
Native runner builds mock workspaces and validates every interaction. Grade
deterministic assertions only; preserve ungraded fixed-judge criteria explicitly.
"""
import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default='opencode-go/deepseek-v4.1-flash')
    parser.add_argument('--confirm-paid-calls', action='store_true')
    args = parser.parse_args()
    if not args.confirm_paid_calls:
        parser.error('Two model interactions require --confirm-paid-calls')
    upstream = args.upstream.resolve()
    revision = subprocess.check_output(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], text=True).strip()
    from integrations.run_upstream import PINS
    if revision != PINS['dolphinbench'] or subprocess.check_output(
            ['git', '-C', str(upstream), 'status', '--porcelain', '--untracked-files=no'], text=True).strip():
        parser.error('Use the pinned clean DolphinBench checkout')
    sys.path.insert(0, str(upstream))
    from harness.runner import Runner
    from harness.submission import read_release
    from graders.mechanical import grade_tool_trace
    from integrations.dolphinbench import BenchmarkHarness
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ['DOLPHIN_MODEL'] = args.model
    os.environ['DOLPHIN_CAPTURE_DIR'] = str(output / 'captures')
    version = subprocess.check_output(['opencode', '--version'], text=True).strip()
    options = {'runtime_argv': [sys.executable, str(ROOT / 'integrations/opencode_dolphin_runtime.py')],
        'runtime_identity': {'model': args.model, 'opencode': version}, 'mode': 'fts', 'top_k': 8, 'timeout_seconds': 360}
    adapter = BenchmarkHarness(options, output)
    release = read_release(upstream)
    runner = Runner(release, output, adapter, identity=adapter.identity(), release_root=upstream)
    persona = 'morgan'
    runner._execute('ingestion', persona, release[persona]['sessions'][0])
    checkpoint = adapter.freeze(persona)
    spec = release[persona]['tests'][0]
    evidence = runner._execute('tests', persona, spec)
    adapter.verify_checkpoint(persona, checkpoint)
    config = copy.deepcopy(spec['grade']['config'])
    ungraded = [a for a in config['assertions'] if 'llm' in a['type']]
    config['assertions'] = [a for a in config['assertions'] if 'llm' not in a['type']]
    mechanical = grade_tool_trace(evidence['row'].get('app_calls', []), config, spec['test'])
    report = {'status': 'native-action-smoke-partially-graded', 'full_benchmark': False, 'score': None,
        'selection': 'first chronological Morgan source; first published test; no gold-based source selection',
        'upstream_revision': revision, 'model': args.model, 'runtime': version,
        'source_interactions': 1, 'test_interactions': 1, 'memory_checkpoint': checkpoint,
        'mechanical_checks': mechanical, 'ungraded_fixed_judge_assertions': ungraded,
        'ingestion_cost_usd': adapter.total_cost_usd('ingestion'), 'test_cost_usd': adapter.total_cost_usd('tests'),
        'limitations': ['Truncated ingestion history; not comparable to full benchmark',
            'Fixed Azure gpt-5.6-sol medium judge was not called', 'Raw SQLite memory control; not a Lobu-memory result']}
    (output / 'smoke-report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in ('status', 'score', 'source_interactions', 'test_interactions')}))


if __name__ == '__main__':
    # Executing a script sets sys.path to scripts/, not the repository root.
    sys.path.insert(0, str(ROOT))
    main()
