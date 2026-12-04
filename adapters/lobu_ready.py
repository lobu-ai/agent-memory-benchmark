"""Wait until every written Lobu event has a completed public indexing receipt.

Same evidence as lobu_search.require_indexed (an idempotent save_memory replay
must return the original event id, created=false, indexing_status=completed,
searchable=true), with far less load: completion is monotonic, so each event
is confirmed once, in write order, and a still-pending event is re-checked on
a slow interval instead of replaying the whole backlog in a tight loop. The
tight loop drove sustained save_memory replays for hours and preceded a Lobu
server heap exhaustion on 2026-12-03.
"""
import math
import time


def wait_indexed(call, writes, timeout=3600, recheck_seconds=30):
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError('Index wait must be finite and nonnegative')
    deadline = time.monotonic() + timeout
    confirmed = 0
    for args, event_id in writes:
        if not args.get('idempotency_key'):
            raise RuntimeError('Index readiness requires an original idempotency key')
        while True:
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Semantic indexing is not certified: {len(writes) - confirmed} events unconfirmed')
            receipt = call('save_memory', args)
            if receipt.get('id') != event_id or receipt.get('created') is not False:
                raise RuntimeError('Index readiness replay changed the durable event')
            if receipt.get('indexing_status') == 'completed' and receipt.get('searchable') is True:
                confirmed += 1
                break
            if time.monotonic() + recheck_seconds > deadline:
                raise RuntimeError(f'Semantic indexing is not certified: {len(writes) - confirmed} events unconfirmed')
            time.sleep(recheck_seconds)
    return {'events': len(writes), 'indexing_status': 'completed', 'public_receipts_verified': True}
