"""Summarize a wide-recall experiment directory: totals, paired comparison, evidence coverage, by persona."""
import json, sys, statistics
from math import comb
from pathlib import Path
EXP = Path(sys.argv[1]); ref = sys.argv[2] if len(sys.argv) > 2 else 'baseline_passed'
rows = {}
for f in sorted(EXP.glob('lane-*/results.json')): rows.update(json.loads(f.read_bytes()))
def exact(w, l):
    n = w + l
    return min(1.0, 2 * sum(comb(n, k) for k in range(min(w, l) + 1)) / 2 ** n) if n else 1.0
def block(label, rs):
    n = len(rs); p = sum(r['passed'] for r in rs); b = sum(r[ref] for r in rs)
    w = sum(r['passed'] and not r[ref] for r in rs); l = sum(r[ref] and not r['passed'] for r in rs)
    print(f'{label:8s} graded {n:3d}  passed {p:3d} ({p/n:.1%})  {ref} {b:3d} ({b/n:.1%})  only-new {w:3d}  only-ref {l:3d}  p={exact(w, l):.2g}')
print('stages', [json.loads(f.read_bytes())['stage'] for f in sorted(EXP.glob('lane-*/status.json'))])
block('all', list(rows.values()))
for p in ('alex', 'morgan', 'riley'): block(p, [r for k, r in rows.items() if k.startswith(p)])
rs = list(rows.values()); n = len(rs)
for key in ('all_source_ids_in_preview', 'all_source_ids_before_action', 'expected_action_made'):
    yes = [r for r in rs if r[key]]; no = [r for r in rs if not r[key]]
    print(f'{key:30s} {len(yes):3d}/{n}  pass rate when true {sum(r["passed"] for r in yes)/max(len(yes),1):.1%}  when false {sum(r["passed"] for r in no)/max(len(no),1):.1%}')
print('searched at least once', sum(r['search_calls'] > 0 for r in rs), ' mean searches', round(statistics.mean(r['search_calls'] for r in rs), 2),
      ' reads', sum(r['read_calls'] > 0 for r in rs), ' no app call', sum(r['app_calls'] == 0 for r in rs),
      ' failed with no app call', sum(r['app_calls'] == 0 and not r['passed'] for r in rs))
print('preview items median', statistics.median(r['preview_items'] for r in rs), ' chars median', statistics.median(r['preview_chars'] for r in rs),
      ' actor seconds median', statistics.median(r['actor_seconds'] for r in rs))
fails = [r for r in rs if not r['passed']]
print('failures', len(fails), ': evidence complete before action', sum(r['all_source_ids_before_action'] for r in fails),
      ' incomplete', sum(not r['all_source_ids_before_action'] for r in fails), ' expected action missing', sum(not r['expected_action_made'] for r in fails))
