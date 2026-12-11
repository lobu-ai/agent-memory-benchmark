from hashlib import sha256
import json, sqlite3, sys
from pathlib import Path
sys.path.insert(0,'/data/dolphinbench-r2')
from harness.runner import read_release
EXP=Path(__file__).parent; RUNS=EXP.parent; LIVE=RUNS/'lobu-600-chunked-20261208'
LANES=5
release=read_release(Path('/data/dolphinbench-r2'))
with sqlite3.connect(f"file:{LIVE/'seed-receipts.sqlite'}?mode=ro",uri=True) as db:
    stored={(p,str(s).zfill(6)):int(e) for p,s,e in db.execute('SELECT persona,source_id,event_id FROM receipts')}
order=json.loads((LIVE/'evaluation-plan.json').read_bytes())['all_cases']
assert len(order)==600
tests={(p,str(t['id']).zfill(3)):t for p,d in release.items() for t in d['tests']}
cases=[]
for i,(p,c) in enumerate(order):
    t=tests[p,c]
    ev=sorted({stored[p,str(s).zfill(6)] for f in t['load_bearing_facts'] for s in release[p]['facts'][f]['source_session_ids']})
    assert ev
    cases.append({'case':f'{p}/{c}','lane':i%LANES,'evidence_ids':ev})
plan={'arm':'wide recall: 40-result, 32,000-character preview; per-fact search guidance; lobu_search default 20, max 50',
      'baseline':'lobu-600-chunked-20261208 (427/600)','order':'baseline evaluation order, round-robin over lanes',
      'plugin_sha256':sha256((EXP/'plugin.py').read_bytes()).hexdigest(),
      'lobu':{'max_recall_results':40,'recall_chars':2000,'recall_budget_chars':32000,'search_results':20},
      'cases':cases}
path=EXP/'plan.json'
assert not path.exists(),'plan is frozen'
path.write_text(json.dumps(plan,indent=1)+'\n')
print(len(cases),{l:sum(c['lane']==l for c in cases) for l in range(LANES)})
