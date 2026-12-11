"""Model-free check: for each test, search both Lobu servers once with the request
the agent was given and record where each needed source message ranks."""
import json, os, re, sys, glob, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
RUN = '/data/runs/lobu-pi-agent-20261211'
OUT = '/data/runs/analysis-tmp/rank-at-k.json'
SERVERS = {'before': 'http://127.0.0.1:18870', 'ranked': 'http://127.0.0.1:18880'}
WORKSPACE, TOKEN = os.environ['LOBU_WORKSPACE'], os.environ['LOBU_API_TOKEN']
HEADER = sys.argv[1]
plan = json.load(open(RUN + '/plan.json'))
done = json.load(open(OUT)) if os.path.exists(OUT) else {}

def search(base, scope, query):
    url = f"{base}/api/{urllib.parse.quote(WORKSPACE, safe='')}/search_memory"
    body = {"query": query, "agent_id": scope, "include_content": True, "include_public_catalogs": False,
            "include_connections": False, "content_limit": 50, "limit": 50}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + TOKEN, "X-Lobu-Client": HEADER})
    with urllib.request.urlopen(req, timeout=60) as r:
        hits = json.load(r).get('content') or []
    return [h['id'] for h in hits if isinstance(h.get('id'), int)]

def one(row):
    key = row['case']
    if key in done:
        return key, done[key]
    p, c = key.split('/')
    path = next(g[0] for g in (glob.glob(f'{root}/lane-*/pi/tests/{p}/{c}.json') for root in
                (RUN, '/data/runs/lobu-pi-agent-args-20261211', '/data/runs/lobu-pi-agent-r2-20261211')) if g)
    user = json.load(open(path))['row']['messages'][1]['content']
    query = user.partition('\n\n<memory-context>')[0][:2000]
    scope = f'dolphinbench-16ea12dbf8118bcd-{p}'
    out = {'needed': row['evidence_ids']}
    for name, base in SERVERS.items():
        ids = search(base, scope, query)
        out[name] = [ids.index(i) + 1 if i in ids else None for i in row['evidence_ids']]
        out[name + '_returned'] = len(ids)
    return key, out

with ThreadPoolExecutor(4) as pool:
    for n, (key, out) in enumerate(pool.map(one, plan['cases']), 1):
        done[key] = out
        if n % 50 == 0:
            json.dump(done, open(OUT, 'w'))
            print(n, flush=True)
json.dump(done, open(OUT, 'w'))
for k in (8, 20, 40, 50):
    line = [f'complete@{k}']
    full = {}
    for name in SERVERS:
        full[name] = {key: all(r is not None and r <= k for r in v[name]) for key, v in done.items()}
        line.append(f"{name}={sum(full[name].values())}")
    gained = sum(full['ranked'][c] and not full['before'][c] for c in done)
    lost = sum(full['before'][c] and not full['ranked'][c] for c in done)
    print(*line, f'gained={gained} lost={lost}', f'n={len(done)}')
