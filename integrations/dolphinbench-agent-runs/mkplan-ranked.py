"""Plan for the same cases, lanes and settings as the wide-recall run, answered by the patched Lobu server."""
import json
from hashlib import sha256
from pathlib import Path
EXP = Path(__file__).parent; SRC = EXP.parent / 'lobu-wide-recall-20261210'
plan = json.loads((SRC / 'plan.json').read_bytes())
assert sha256((EXP / 'plugin.py').read_bytes()).hexdigest() == plan['plugin_sha256']
plan['arm'] += '; Lobu server with rarity-weighted keyword rank (same image, patched server bundle)'
plan['lobu_url'] = 'http://127.0.0.1:18880'
plan['paired_with'] = SRC.name
plan['server_bundle_sha256'] = sha256(Path('/data/tmp/fusion/bundle/patched.mjs').read_bytes()).hexdigest()
path = EXP / 'plan.json'
assert not path.exists(), 'plan is frozen'
path.write_text(json.dumps(plan, indent=1) + '\n')
print(len(plan['cases']), plan['lobu_url'], plan['server_bundle_sha256'][:16])
