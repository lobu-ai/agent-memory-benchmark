"""Same cases, lanes, settings and patched Lobu server as the ranking run; the plugin adds guidance to carry specifics from memory."""
import json
from hashlib import sha256
from pathlib import Path
EXP = Path(__file__).parent; SRC = EXP.parent / 'lobu-wide-idf-20261210'
plan = json.loads((SRC / 'plan.json').read_bytes())
plan['plugin_sha256'] = sha256((EXP / 'plugin.py').read_bytes()).hexdigest()
plan['arm'] += '; plugin guidance to carry over the specifics memories state'
plan['paired_with'] = SRC.name
path = EXP / 'plan.json'
assert not path.exists(), 'plan is frozen'
path.write_text(json.dumps(plan, indent=1) + '\n')
print(len(plan['cases']), plan['lobu_url'], plan['paired_with'], plan['plugin_sha256'][:16])
