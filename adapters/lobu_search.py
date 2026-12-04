"""Rank events through public search, then expand exact IDs without truncation."""


def search_events(call, query, scope, limit=8):
    limit = max(1, min(int(limit), 50))
    result = call('search_memory', {'query': query, 'agent_id': scope,
        'include_content': True, 'include_public_catalogs': False,
        'content_limit': limit, 'limit': limit})
    hits = result.get('content', [])
    ids = [row['id'] for row in hits]
    if not ids:
        return []
    if len(set(ids)) != len(ids):
        raise RuntimeError('Search returned duplicate event IDs')
    expanded = call('read_knowledge', {'content_ids': ids, 'agent_id': scope, 'limit': limit})
    rows = {row['id']: row for row in expanded.get('content', [])}
    if set(rows) != set(ids):
        raise RuntimeError('Search expansion omitted or added event IDs')
    ordered = []
    for hit in hits:
        row = dict(rows[hit['id']])
        if row.get('metadata', {}).get('agent_id') != scope:
            raise RuntimeError('Search returned an event outside the benchmark scope')
        if row.get('payload_truncated') or row.get('attachments_truncated'):
            raise RuntimeError('Exact event expansion was truncated')
        row['combined_score'] = hit.get('match_score', hit.get('similarity', 0))
        ordered.append(row)
    return ordered


def require_indexed(call, writes, timeout=60):
    """Poll public idempotent save receipts; never confuse FTS hits with vectors."""
    import time
    import math
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError('Index wait must be finite and nonnegative')
    deadline = time.monotonic() + timeout
    pending = list(writes)
    while pending:
        remaining = []
        for args, event_id in pending:
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Semantic indexing is not certified: {len(pending)} events remain unchecked/pending')
            if not args.get('idempotency_key'):
                raise RuntimeError('Index readiness requires an original idempotency key')
            receipt = call('save_memory', args)
            if receipt.get('id') != event_id or receipt.get('created') is not False:
                raise RuntimeError('Index readiness replay changed the durable event')
            if receipt.get('indexing_status') != 'completed' or receipt.get('searchable') is not True:
                remaining.append((args, event_id))
        pending = remaining
        if pending:
            time.sleep(min(2, max(0, deadline - time.monotonic())))
    return {'events': len(writes), 'indexing_status': 'completed', 'public_receipts_verified': True}
