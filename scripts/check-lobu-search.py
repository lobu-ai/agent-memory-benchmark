#!/usr/bin/env python3
"""Exercise actual scoped public search and full-ID expansion on disposable Lobu."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from adapters.lobu_search import search_events, require_indexed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--runtime-ref', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('ontology_client', ROOT / 'scripts/ontology-benchmark.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = module.Client(args.base_url)  # validates explicit HTTP loopback
    call = lambda tool, data: client.post('/api/' + client.org + '/' + tool, data)
    scope = 'retrieval-contract-' + uuid.uuid4().hex
    examples = {'orchid': 'Orchid flowering botanical greenhouse cultivation.\n' + 'Detailed garden observation.\n' * 2000,
                'invoice': 'Invoice billing accounts payable outstanding payment balance.'}
    for key, text in examples.items():
        call('save_memory', {'content': text, 'semantic_type': 'fact',
            'metadata': {'agent_id': scope, 'benchmark_run_id': scope, 'benchmark_step_id': key}})
    # Identical-keyword foreign memory must never enter scoped results.
    call('save_memory', {'content': examples['invoice'], 'semantic_type': 'fact',
        'metadata': {'agent_id': scope + '-foreign', 'benchmark_step_id': 'foreign'}})
    evidence = []
    for expected, query in [('orchid', 'orchid flowering greenhouse'), ('invoice', 'invoice billing payment')]:
        deadline = time.monotonic() + 60
        while True:
            rows = search_events(call, query, scope, 1)
            if rows and rows[0]['metadata']['benchmark_step_id'] == expected:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Query did not return the expected scoped match')
            time.sleep(1)
        direct = call('read_knowledge', {'query': query, 'agent_id': scope, 'limit': 1})['content']
        if not direct or direct[0]['metadata']['benchmark_step_id'] != expected:
            raise RuntimeError('Direct query-read did not rank the expected scoped match')
        text = rows[0]['payload_text']
        if text != examples[expected]:
            raise RuntimeError('Full ID expansion changed or truncated source text')
        evidence.append({'query': query, 'matched_source': expected,
            'direct_query_read_characters': len(direct[0].get('payload_text') or ''),
            'direct_query_read_payload_truncated': direct[0].get('payload_truncated', False),
            'characters': len(text), 'sha256': hashlib.sha256(text.encode()).hexdigest()})
    readiness_args = {'content': 'A newly saved indexing-readiness check.', 'semantic_type': 'fact',
        'idempotency_key': scope + '-readiness', 'metadata': {'agent_id': scope + '-readiness'}}
    receipt = call('save_memory', readiness_args)
    replay = call('save_memory', readiness_args)
    if replay['id'] != receipt['id'] or replay.get('created') is not False:
        raise RuntimeError('Public idempotent replay did not retain the event')
    pending_rejected = None
    if replay.get('indexing_status') == 'pending':
        try:
            require_indexed(call, [(readiness_args, receipt['id'])], timeout=.01)
        except RuntimeError as exc:
            if 'not certified' not in str(exc):
                raise
            pending_rejected = True
        else:
            raise RuntimeError('Pending embedding was certified as ready')
    args.output.write_text(json.dumps({'status': 'passed', 'runtime_ref': args.runtime_ref,
        'scope_isolation': True, 'query_changes_top_result': True,
        'read_knowledge_query_also_ranks': True,
        'full_payload_verified': True, 'evidence': evidence,
        'public_readiness_receipt': {key: replay.get(key) for key in ('created', 'indexing_status', 'searchable')},
        'pending_indexing_gate_rejected': pending_rejected,
        'note': 'Search visibility verified; this does not certify that every async vector is indexed.'}, indent=2) + '\n')
    print('Public search, scope isolation and full-payload expansion passed.')


if __name__ == '__main__':
    main()
