#!/usr/bin/env python3
"""Reconcile a complete bounded run and recompute native deterministic grades.

Read-only verification, with optional compact JSON output. No model/service calls.
"""
import argparse
import hashlib
import importlib.util
import json
import re
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from integrations.run_upstream import PINS


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    revision = subprocess.check_output(['git', '-C', str(args.upstream), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(args.upstream), 'status', '--porcelain', '--untracked-files=no'], text=True).strip()
    if revision != PINS['longmemeval-v2'] or dirty:
        raise ValueError('Native grader checkout is not pinned and clean')
    sys.path.insert(0, str(args.upstream.resolve()))
    from evaluation.qa_eval_metrics import eval_from_spec, eval_name, extract_boxed_answer, is_unknown, score_to_bool
    spec = importlib.util.spec_from_file_location('reconcile_captures', ROOT / 'scripts/reconcile-opencode-captures.py')
    reconcile = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reconcile)
    manifest = json.loads((args.inputs / 'manifest.json').read_text())
    for name, expected in manifest['files'].items():
        if sha(args.inputs / name) != expected:
            raise ValueError('Input hash mismatch')
    # Rebuild only the label-free raw source representation, with no retrieval
    # or model calls. Compare pre-budget inventories to the actual published text.
    from integrations.longmemeval_v2 import BenchmarkFTSMemory
    from contextlib import closing
    source_memory = BenchmarkFTSMemory({'include_images': False})
    for line in (args.inputs / 'trajectories.jsonl').read_text().splitlines():
        source_memory.insert(json.loads(line))
    with closing(source_memory.store.connect()) as db:
        source_texts = {key: text
            for key, text in db.execute('SELECT id,text FROM events')
            }
    questions = {q['id']: q for q in json.loads((args.inputs / 'questions.json').read_text())}
    haystacks = json.loads((args.inputs / 'haystack.json').read_text())
    report = {'status': 'verified-bounded-custom-text-only', 'canonical_reader': False,
        'upstream_revision': revision, 'manifest': manifest, 'arms': {}}
    identity_path = args.run / 'run-identity.json'
    if identity_path.exists():
        identity = json.loads(identity_path.read_text())
        report['runtime_ref'] = identity.get('runtime_ref')
        report['source_head_chars'] = identity.get('source_head_chars', 0)
        report['require_indexed'] = identity.get('require_indexed', False)
    for arm in ('none', 'fts', 'lobu', 'ontology', 'hybrid'):
        directory = args.run / arm
        if list(directory.glob('*.inflight')):
            raise ValueError('Unresolved call in ' + arm)
        model = json.loads((directory / 'custom_reader.json').read_text())['model']
        calls = [json.loads(line) for line in (directory / 'opencode-reader-calls.jsonl').read_text().splitlines()]
        indexed = {c['promptSha256']: c for c in calls}
        if len(indexed) != len(calls) or len(calls) != len(questions):
            raise ValueError('Incomplete or duplicate paid-call ledger')
        for key, call in indexed.items():
            actual = reconcile.validate(directory / 'captures' / key, model)
            for field in ('text', 'usage', 'costUsd', 'sessionId', 'model', 'requestSettings', 'httpTrace', 'runtimeVersion'):
                if actual[field] != call[field]:
                    raise ValueError('Capture differs from ledger: ' + field)
        rows = [json.loads(line) for line in (directory / 'per_question.jsonl').read_text().splitlines()]
        if [row['question_id'] for row in rows] != manifest['question_ids']:
            raise ValueError('Question coverage/order differs')
        verdicts, predictions = {}, {}
        source_checks = 0
        audits_present = 0
        config = json.loads((args.run / f'{arm}.config.json').read_text())
        for row in rows:
            q = questions[row['question_id']]
            if (row['answer_gold'] != q['answer'] or row['eval_function'] != q['eval_function']
                    or row['haystack_ids'] != haystacks[q['id']] or row['question_text'] != q['question']):
                raise ValueError('Published grading inputs changed')
            prompt = ('Follow the system and user messages below as a benchmark reader. '
                'Return the answer in the requested boxed format.\n' + json.dumps(row['prompt_messages'], ensure_ascii=False))
            call = indexed[hashlib.sha256(prompt.encode()).hexdigest()]
            if call['text'] != row['response_raw']:
                raise ValueError('Graded response differs from actual model output')
            for native, captured in (('prompt_tokens', 'promptTokens'), ('completion_tokens', 'completionTokens'), ('total_tokens', 'totalTokens')):
                if row['usage'][native] != call['usage'][captured]:
                    raise ValueError('Native usage differs from captured usage')
            if eval_name(q['eval_function']).startswith('llm'):
                raise ValueError('This verifier must not invoke an LLM judge')
            parsed = extract_boxed_answer(row['response_raw'])
            verdict = score_to_bool(eval_from_spec(q['eval_function'], parsed, q['answer'])) and not is_unknown(parsed)
            if verdict != row['score_bool'] or parsed != row['response_parsed_boxed']:
                raise ValueError('Native grade mismatch')
            audit = row.get('memory_post_query_metadata')
            if audit is not None:
                audits_present += 1
                if report.get('require_indexed') and arm in {'lobu', 'hybrid'}:
                    readiness = audit.get('remote_indexing') or {}
                    if (readiness.get('indexing_status') != 'completed'
                            or readiness.get('public_receipts_verified') is not True
                            or readiness.get('events') != len(source_texts)):
                        raise ValueError('Semantic indexing was not certified for every source')
                for entry in audit.get('retrieval_inventory', []):
                    source = source_texts.get(entry['source_id'])
                    limit = audit.get('source_head_chars', 0)
                    if limit != config['memory_params'].get('source_head_chars', 0):
                        raise ValueError('Source representation differs from declared configuration')
                    if source is None:
                        raise ValueError('Unknown retrieved source: ' + arm)
                    value = f"source={entry['source_id']}\n{source[:limit] if limit else source}"
                    expected = {'characters': len(value), 'sha256': hashlib.sha256(value.encode()).hexdigest()}
                    if source is None or any(entry[field] != expected[field] for field in ('characters', 'sha256')):
                        raise ValueError('Retrieved source representation differs from published trajectory: ' + arm)
                    source_checks += 1
            verdicts[q['id']] = verdict
            predictions[q['id']] = {'answer': parsed, 'reference': q['answer'],
                'eval_function': q['eval_function'], 'correct': verdict,
                'response_sha256': hashlib.sha256(row['response_raw'].encode()).hexdigest(),
                'retrieval_audit': row.get('memory_post_query_metadata'),
                'source_prefixes_visible_to_reader': [match[1] for item in row['memory_context']
                    if item['type'] == 'text' and (match := re.match(r'^source=([^\n]+)\n', item['value']))],
                'memory_tokens_before_budget': row['memory_context_original_token_count'],
                'memory_tokens_after_budget': row['memory_context_token_count']}
        metrics = json.loads((directory / 'aggregated_metrics.json').read_text())
        if sum(verdicts.values()) / len(rows) != metrics['overall']['overall_full_set']:
            raise ValueError('Aggregate grade mismatch')
        for field in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
            if sum(r['usage'][field] for r in rows) != metrics['tokens'][field]:
                raise ValueError('Aggregate usage mismatch')
        snapshot_path = directory / 'implementation-before-arm.json'
        report['arms'][arm] = {'correct': sum(verdicts.values()), 'questions': len(rows), 'verdicts': verdicts,
            'predictions': predictions, 'source_inventory_entries_verified': source_checks,
            'retrieval_audit_questions': audits_present,
            'implementation_before_arm': json.loads(snapshot_path.read_text()) if snapshot_path.exists() else None,
            'model': model, 'reader_nominal_cost_usd': sum(c['costUsd'] for c in calls),
            'runtime_versions': sorted({c['runtimeVersion'] for c in calls}),
            'reader_sessions': len(calls), 'model_requests': sum(e['type'] == 'request' for c in calls for e in c['httpTrace']),
            'tokens': metrics['tokens'], 'query_timing': metrics['memory_query'],
            'artifact_sha256': {name: sha(directory / name) for name in
                ('aggregated_metrics.json', 'per_question.jsonl', 'opencode-reader-calls.jsonl', 'custom_reader.json')}}
    report['final_implementation_sha256'] = {str(p.relative_to(ROOT)): sha(p)
        for folder in ('integrations', 'adapters', 'scripts') for p in sorted((ROOT / folder).rglob('*'))
        if p.is_file() and p.suffix in {'.py', '.ts'}}
    encoded = json.dumps(report, indent=2) + '\n'
    if args.output:
        args.output.write_text(encoded)
    else:
        print(encoded, end='')


if __name__ == '__main__':
    main()
