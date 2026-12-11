from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from harness.runner import read_release

ROOT = Path('/data/runs/lobu-600-chunked-20261208')
UPSTREAM = Path('/data/dolphinbench-r2')
DOCS = Path('/data/tmp/full-hybrid-20261206/fixture/docs.json')
PERSONAS = ('alex', 'morgan', 'riley')
FIRST = 20
CHUNK = 150
READ_SIZE = 40
RUNTIME = 'http://127.0.0.1:18870'
SCOPE_TAG = sha256(b'dolphinbench-lobu-raw-600-chunked-v1-20261208').hexdigest()[:16]
STAMP = re.compile(r'^\[\d{4}-\d{2}-\d{2}[^\]]+\]\s*')
ROOT.mkdir(mode=0o700, exist_ok=True)

def save_json(path, data):
    temp = path.with_suffix('.tmp')
    with temp.open('w') as f:
        json.dump(data, f)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)

def scope(p):
    return f'dolphinbench-{SCOPE_TAG}-{p}'

def call(tool, params):
    workspace = quote(os.environ['LOBU_WORKSPACE'], safe='')
    url = f'{RUNTIME}/api/{workspace}/{tool}'
    headers = {'Authorization': 'Bearer ' + os.environ['LOBU_API_TOKEN'],
               'Content-Type': 'application/json', 'X-Lobu-Client': 'lobu-cli'}
    for attempt in range(4):
        try:
            request = Request(url, json.dumps(params).encode(), headers)
            with urlopen(request, timeout=25) as response:
                data = json.load(response)
            if data.get('error'):
                raise ValueError(f'{tool} returned an error')
            return data
        except HTTPError as exc:
            if (exc.code != 429 and exc.code < 500) or attempt == 3:
                raise RuntimeError(f'{tool} HTTP {exc.code}') from None
            time.sleep(2 ** attempt)
        except (TimeoutError, URLError):
            if attempt == 3:
                raise RuntimeError(f'{tool} transport failed') from None
            time.sleep(2 ** attempt)

def load_sources():
    release = read_release(UPSTREAM)
    docs = json.loads(DOCS.read_bytes())
    data = {doc['k']: json.loads(doc['t']) for doc in docs}
    sources = {}
    for p in PERSONAS:
        items = []
        for session in release[p]['sessions']:
            key = str(session['id']).zfill(6)
            turns = data[f'{p}/{key}']
            assert len(turns) == 1 and turns[0]['role'] == 'user'
            text = turns[0]['content']
            assert STAMP.sub('', text).strip() == session['messages'][0].strip()
            items.append((key, text, session['narrative_date']))
        sources[p] = items
    assert sum(map(len,sources.values())) == len(data) == len(docs) == 13539
    assert sum(len(release[p]['tests']) for p in PERSONAS) == 600
    return sources

def args_for(p, item):
    item_id, text, when = item
    return {'content': text, 'occurred_at': when, 'semantic_type': 'note',
            'metadata': {'agent_id': scope(p), 'seed_item_id': item_id, 'source': 'hermes', 'kind': 'turn'},
            'idempotency_key': sha256(f'{scope(p)}/{item_id}'.encode()).hexdigest()}

def seed(p, item):
    args = args_for(p,item)
    reply = call('save_memory',args)
    event = reply.get('id')
    assert type(event) is int and type(reply.get('created')) is bool
    return item[0], event, sha256(item[1].encode()).hexdigest(), reply.get('indexing_status')

def digest(p):
    cond = f"metadata->>'agent_id' = '{scope(p)}'"
    sql = ("SELECT count(*) AS events, max(id) AS max_id, "
           "md5(coalesce(string_agg(id::text || ':' || md5(coalesce(payload_text, '')) || ':' || "
           "coalesce(supersedes_event_id::text, ''), ',' ORDER BY id), '')) AS digest "
           f"FROM events WHERE {cond}")
    result = call('query_sql', {'sql':sql,'limit':1})
    assert len(result['rows']) == 1 and not result.get('has_more')
    row = result['rows'][0]
    return {'scope':scope(p),'events':int(row['events']),'max_id':row['max_id'],'provider_digest':row['digest']}

def verify_readback(p, records):
    by_id={row[1]:row for row in records}
    assert len(by_id)==len(records)
    ids=list(by_id)
    for i in range(0,len(ids),READ_SIZE):
        current=ids[i:i+READ_SIZE]
        reply=call('read_knowledge', {'agent_id':scope(p),'content_ids':current,'limit':len(current)})
        actual={}
        for doc in reply['content']:
            meta=doc['metadata']
            assert meta['agent_id'] == scope(p)
            actual[doc['id']]=(meta['seed_item_id'],sha256(doc['payload_text'].encode()).hexdigest())
        assert actual == {event:(by_id[event][0],by_id[event][2]) for event in current}, f'Readback mismatch in {p}'

def coverage(p):
    response=call('search_memory', {'query':'project history','agent_id':scope(p),'include_content':True,
        'include_connections':False,'include_public_catalogs':False,'content_limit':1,'limit':1})
    c=response.get('coverage',{})
    return {'pending':c.get('semantic_pending'),'capped':c.get('semantic_pending_capped'),
            'reason':c.get('reason'),'status':c.get('status'),
            'returned':len(response.get('content',[]))}

def main():
    sources = load_sources()
    manifest = {'corpus_sha256':sha256(DOCS.read_bytes()).hexdigest(),
        'protocol':'direct history import over save_memory, eight-item search and read-only Hermes',
        'source_counts':{p:len(v) for p,v in sources.items()},'total_questions':600,
        'scopes':{p:scope(p) for p in PERSONAS}}
    m=ROOT/'seed-manifest.json'
    if m.is_file():
        assert json.loads(m.read_bytes())==manifest
    else:
        assert all(digest(p)['events']==0 for p in PERSONAS), 'Seed targets already contain records'
        save_json(m,manifest)
    db=sqlite3.connect(ROOT/'seed-receipts.sqlite')
    db.execute('CREATE TABLE IF NOT EXISTS receipts (persona TEXT, source_id TEXT, event_id INTEGER UNIQUE, content_hash TEXT, index_status TEXT, PRIMARY KEY (persona,source_id))')
    db.commit()
    def checkpoint(stage,**extra):
        counts={p:db.execute('SELECT count(*) FROM receipts WHERE persona=?',(p,)).fetchone()[0] for p in PERSONAS}
        save_json(ROOT/'seed-status.json', {'stage':stage,'saved':counts,
            'expected':manifest['source_counts'],'updated':time.time(),**extra})
    mode=sys.argv[1]
    if mode not in {'smoke','seed'}:
        raise ValueError('Choose smoke or seed')
    if mode=='seed':
        assert (ROOT/'seed-smoke.json').is_file(), 'Run and verify the first small import before the full import'
    checkpoint('smoke' if mode=='smoke' else 'seeding')
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            limit=FIRST if mode=='smoke' else max(map(len,sources.values()))
            for i in range(0,limit,CHUNK):
                for p in PERSONAS:
                    have={r[0] for r in db.execute('SELECT source_id FROM receipts WHERE persona=?',(p,))}
                    chunk=[item for item in sources[p][i:min(i+CHUNK,limit)] if item[0] not in have]
                    if not chunk:
                        continue
                    records=[]
                    futures=[pool.submit(seed,p,item) for item in chunk]
                    for f in futures:
                        record=f.result()
                        db.execute('INSERT INTO receipts VALUES (?,?,?,?,?)',(p,*record))
                        db.commit()
                        records.append(record)
                    verify_readback(p,records)
                    checkpoint('smoke' if mode=='smoke' else 'seeding',latest_persona=p)
        verification={}
        for p in PERSONAS:
            rows=db.execute('SELECT source_id,event_id,content_hash,index_status FROM receipts WHERE persona=?',(p,)).fetchall()
            expected={item[0] for item in sources[p][:limit]}
            assert {r[0] for r in rows}==expected
            verify_readback(p,rows)
            bank=digest(p)
            assert bank['events']==len(rows)
            verification[p]={'bank':bank,'readback':len(rows),'coverage':coverage(p),
                              'write_index_states':dict(Counter(row[3] for row in rows))}
        save_json(ROOT/('seed-smoke.json' if mode=='smoke' else 'seed-checkpoints.json'),verification)
        checkpoint('smoke_verified' if mode=='smoke' else 'history_verified',
                   index_coverage={p:verification[p]['coverage'] for p in PERSONAS})
    except Exception as exc:
        checkpoint('failed',error=f'{type(exc).__name__}: {str(exc)[:170]}')
        raise

if __name__=='__main__':
    main()

