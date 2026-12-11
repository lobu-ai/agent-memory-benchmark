"""Run in separate processes against actual pinned upstream modules.

Set DOLPHINBENCH_ROOT, LONGMEMEVAL_V2_ROOT and PASTDEV_BEAM_ROOT (pastdotdev/benchmarks/beam).
Never calls models or graders.
"""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class UpstreamContracts(unittest.TestCase):
    def test_text_only_ontology_sources_are_complete_scoped_and_tamper_checked(self):
        self.run_contract('LONGMEMEVAL_V2_ROOT', r'''
import hashlib
from integrations.longmemeval_v2 import BenchmarkFTSMemory
from integrations.v2_lobu_ontology import BenchmarkLobuOntology
trajectory = {'id': 'source', 'goal': 'Find Finch', 'start_url': 'https://example.test', 'outcome': 'success',
    'states': [{'url': 'https://example.test', 'step': 0, 'action': None, 'thought': None,
                'accessibility_tree': 'Finch is blue.', 'screenshot': 'missing.png', 'gold_answer': 'FORBIDDEN'}]}
memory = BenchmarkFTSMemory({'include_images': False})
memory.insert(trajectory)
assert memory.query('Finch') and 'FORBIDDEN' not in str(memory.query('Finch'))
assert all(p['type'] == 'text' for p in memory.query('Finch'))
context = memory.query('Finch')
before = __import__('copy').deepcopy(context)
audit = memory.post_query_hook(query='Finch', query_image=None, memory_context=context)
assert context == before and audit['retrieval_recall'] is None
assert audit['retrieval_inventory'][0]['source_id'] == 'source:0'
assert 'Finch' not in str(audit) and 'FORBIDDEN' not in str(audit)
memory.memory_params['source_head_chars'] = 10
short = memory.query('Finch')
assert short[0]['value'] == 'source=source:0\n' + context[0]['value'].split('\n', 1)[1][:10]
assert memory.post_query_hook(query='Finch', query_image=None, memory_context=short)['source_head_chars'] == 10
assert len(memory.store.search('Finch')[0]['text']) > 10

backend = BenchmarkLobuOntology({'base_url': 'http://localhost:1', 'include_images': False, 'top_k': 1})
text = 'Finch is blue.'
backend.source_hashes['source:0'] = hashlib.sha256(text.encode()).hexdigest()
parts = [{'scope': backend.scope, 'source_id': 'source:0', 'chunk_index': i, 'chunk_count': 2, 'text': t}
         for i,t in enumerate(['Finch ', 'is blue.'])]
requests = []
class Client:
    org = 'synthetic'
    def post(self, path, args):
        requests.append((path, args))
        if path.endswith('/search_memory'):
            return {'content': [{'id': 77, 'match_score': .9}]}
        if path.endswith('/read_knowledge'):
            assert args['content_ids'] == [77] and 'query' not in args
            return {'content': [{'id': 77, 'payload_text': text, 'metadata': {
                'agent_id': backend.scope, 'benchmark_run_id': backend.scope, 'benchmark_step_id': 'source:0'}}]}
        return {'rows': [{'source_id': 'source:0', 'score': 1}] if 'GROUP BY' in args['sql'] else [{'id': 0}, {'id': 1}]}
backend._client = lambda: Client()
backend._write = lambda tool,args,key: {'metadata': parts[args['entity_id']]}
assert backend.query('Finch')[0]['value'].endswith(text)
backend.retrieval = 'hybrid'
assert backend.query('Finch')[0]['value'].endswith(text)
assert any(path.endswith('/search_memory') for path, _ in requests)
assert any(path.endswith('/read_knowledge') for path, _ in requests)
backend.retrieval = 'ontology'
parts[1]['text'] = 'changed'
try: backend.query('Finch')
except RuntimeError as error: assert 'truncated' in str(error)
else: raise AssertionError('Tampered remote state was accepted')
parts[1]['text'] = 'is blue.'
parts[1]['scope'] = 'other'
try: backend.query('Finch')
except RuntimeError as error: assert 'out-of-scope' in str(error)
else: raise AssertionError('Foreign source was accepted')
try: backend.save_memory(None)
except NotImplementedError: pass
else: raise AssertionError('Unverified remote snapshot was accepted')
# Batching must cover every source and select the global highest absolute
# rank, even when it occurs in the final batch.
batched = BenchmarkLobuOntology({'base_url': 'http://localhost:1', 'include_images': False, 'top_k': 1})
batched.source_hashes = {f'source:{i}': hashlib.sha256(text.encode()).hexdigest() for i in range(2)}
batched.source_lengths = {key: 600000 for key in batched.source_hashes}
visited = []
class BatchedClient:
    org = 'synthetic'
    def post(self, path, args):
        if 'GROUP BY' in args['sql']:
            source = 'source:0' if "IN ('source:0')" in args['sql'] else 'source:1'
            visited.append(source)
            return {'rows': [{'source_id': source, 'score': 1 if source.endswith('0') else 2}]}
        assert "= 'source:1'" in args['sql']
        return {'rows': [{'id': 1}]}
batched._client = lambda: BatchedClient()
batched._write = lambda *_args: {'metadata': {'scope': batched.scope, 'source_id': 'source:1',
    'chunk_index': 0, 'chunk_count': 1, 'text': text}}
assert batched.query('Finch')[0]['value'].startswith('source=source:1')
assert visited == ['source:0', 'source:1']
''')

    def run_contract(self, variable, source):
        upstream = os.environ.get(variable)
        if not upstream:
            self.skipTest(f'{variable} not set (upstream contract check not run)')
        result = subprocess.run([sys.executable, '-c', source], cwd=ROOT,
            env={**os.environ, 'PYTHONPATH': os.pathsep.join([upstream, str(ROOT)])},
            text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_native_build_insert_query_save_reload_and_command(self):
        self.run_contract('LONGMEMEVAL_V2_ROOT', r'''
from pathlib import Path
import json, tempfile, sys
from PIL import Image
from memory_modules.memory import build_memory, save_memory, load_memory
import integrations.longmemeval_v2
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)
 Image.new('RGB',(2,2),'blue').save(root/'screen.png')
 params={'trajectories_root_dir':str(root),'top_k':2}
 memory=build_memory({'memory_type':'benchmark_fts','memory_params':params})
 trajectory={'id':'t1','goal':'Find project codename','start_url':'https://example.test',
   'outcome':'success','states':[{'url':'https://example.test','action':None,
   'text':'The project codename is Finch.','screenshot':'screen.png'}],
   'answer':'SECRET_GOLD_MUST_NOT_PASS'}
 memory.insert(trajectory)
 context=memory.query('project codename',None)
 assert [x['type'] for x in context]==['text','image']
 assert 'Finch' in context[0]['value'] and 'SECRET_GOLD' not in str(context)
 assert Path(context[1]['value']).exists()
 save_memory(memory,root/'snapshot')
 restored=load_memory(root/'snapshot')
 assert restored.query('codename')[0]==context[0]
 assert Path(restored.query('codename')[1]['value']).exists()
 try: restored.insert(trajectory)
 except ValueError: pass
 else: raise AssertionError('duplicate accepted')
 command=build_memory({'memory_type':'benchmark_command','memory_params':{
   **params,'argv':[sys.executable,str(Path.cwd()/'adapters/sqlite_fts_adapter.py')]}})
 command.insert(trajectory)
 assert 'Finch' in command.query('codename')[0]['value']
 try: save_memory(command,root/'remote')
 except NotImplementedError: pass
 else: raise AssertionError('unverified remote snapshot accepted')
 command.client.close()
 # Exercise upstream main(), not only imported contracts, without model calls.
 import subprocess,os
 (root/'questions.json').write_text(json.dumps([{'id':'q','question_type':'static-environment',
  'eval_function':'norm_phrase_set_match','question':'project codename?','answer':'Finch'}]))
 (root/'haystack.json').write_text(json.dumps({'q':['t1']}))
 (root/'trajectories.json').write_text(json.dumps([trajectory]))
 (root/'memory.json').write_text(json.dumps({'memory_type':'benchmark_fts','memory_params':params}))
 subprocess.run([sys.executable,'-m','integrations.run_upstream','longmemeval-v2',
  '--upstream',os.environ['LONGMEMEVAL_V2_ROOT'],'--','--domain','web',
  '--questions-path',str(root/'questions.json'),'--haystack-path',str(root/'haystack.json'),
  '--trajectories-path',str(root/'trajectories.json'),'--memory-config-path',str(root/'memory.json'),
  '--output-dir',str(root/'native-cli'),'--save-memory','--skip-evaluation'],check=True)
 assert (root/'native-cli/memory_state/state.json').is_file()
 (root/'snapshot/images/0-0.png').write_bytes(b'changed')
 try: load_memory(root/'snapshot')
 except ValueError: pass
 else: raise AssertionError('modified screenshot accepted')
''')

    def test_dolphin_native_adapter_frozen_lifecycle_and_missing_capture(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from pathlib import Path
import json,sys,tempfile,os
from harness.adapter import Interaction, load_adapter
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)
 runtime=root/'runtime.py'
 runtime.write_text("""import json,sys
r=json.load(sys.stdin)
print(json.dumps({'capture_complete':True,'cost_usd':0.0,
 'settings':{'model':'offline-contract-fixture','tools':[]},
 'messages':[{'role':'system','content':json.dumps(r['memory_context'])},
 {'role':'user','content':r['message']},
 {'role':'assistant','content':'fixture','usage':{'input_tokens':0,'output_tokens':0}}]}))
""")
 options={'runtime_argv':[sys.executable,str(runtime)],'runtime_identity':{'model':'offline-contract-fixture'}}
 harness=load_adapter('integrations.dolphinbench:BenchmarkHarness',options,root)
 assert harness.identity()['runtime']['model']=='offline-contract-fixture'
 from integrations.dolphinbench import BenchmarkHarness
 from unittest.mock import patch
 native_options={'runtime_argv':[sys.executable,str(Path.cwd()/'integrations/opencode_dolphin_runtime.py')],
     'runtime_identity':{'model':'provider/model','opencode':'opencode v2.0.32'}}
 with patch.dict(os.environ,{'DOLPHIN_MODEL':'wrong/model'}):
  try: BenchmarkHarness(native_options,root)
  except ValueError as error: assert 'advertised runtime identity' in str(error)
  else: raise AssertionError('Mislabeled model accepted')
 def request(phase,persona='morgan',id='one'):
  return Interaction(persona,phase,id,'Morgan project Finch','2026-01-01',{},root)
 harness.run_interaction(request('ingestion'))
 checkpoint=harness.freeze('morgan')
 restored=load_adapter('integrations.dolphinbench:BenchmarkHarness',options,root)
 restored.verify_checkpoint('morgan',checkpoint)
 record=restored.run_interaction(request('tests'))
 assert 'Finch' in record.messages[0]['content']
 # Raw ingestion memory retains the assistant's observed transcript as well
 # as the request, without recursively storing its retrieved system context.
 assert 'fixture' in record.messages[0]['content']
 from integrations.event_store import EventStore
 stored=EventStore(root/'benchmark-raw-fts/morgan/events.sqlite',readonly=True).search('Finch')[0]
 assert [m['role'] for m in json.loads(stored['text'])]==['user','assistant']
 assert stored['metadata']['source_interaction_id']=='one'
 assert record.messages[1]['content']==request('tests').dated_message
 assert restored.total_cost_usd('ingestion')==0 and restored.total_cost_usd('tests')==0
 try: restored.run_interaction(request('ingestion',id='two'))
 except PermissionError: pass
 else: raise AssertionError('writes after freeze accepted')
 try: restored.verify_checkpoint('alex',checkpoint)
 except ValueError: pass
 else: raise AssertionError('persona state leaked')
 runtime.write_text("import json;print(json.dumps({'capture_complete':False,'cost_usd':0.0}))")
 try: restored.run_interaction(request('tests',id='incomplete'))
 except ValueError as error: assert 'complete model-input capture' in str(error)
 else: raise AssertionError('incomplete capture accepted')
 try: restored.total_cost_usd('tests')
 except ValueError: pass
 else: raise AssertionError('incomplete attempt excluded from costs')
 try: restored.run_interaction(request('tests',id='incomplete'))
 except FileExistsError: pass
 else: raise AssertionError('uncertain call silently repeated')
''')


    def test_dolphin_retry_keeps_failed_attempt_cost_restores_apps_and_strips_settings(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from pathlib import Path
import json,sys,tempfile
from harness.adapter import Interaction, load_adapter
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)
 state=root/'state.json'; log=root/'calls.jsonl'
 state.write_text('{"orders": []}'); log.write_text('')
 counter=root/'count.txt'; counter.write_text('0')
 runtime=root/'runtime.py'
 runtime.write_text(f"""import json,sys
from pathlib import Path
r=json.load(sys.stdin)
c=Path({str(counter)!r}); n=int(c.read_text())+1; c.write_text(str(n))
Path(r['apps']['env']['DOLPHINBENCH_STATE_PATH']).write_text('{{"orders": ["partial"]}}')
if n==1:
    print(json.dumps({{'attempt_failed':True,'error':'transient','capture_dir':'x','cost_usd':0.25}})); sys.exit(3)
assert json.loads(Path(r['apps']['env']['DOLPHINBENCH_STATE_PATH']).read_text())=={{'orders': ['partial']}}
print(json.dumps({{'capture_complete':True,'cost_usd':0.5,
 'settings':{{'model':'offline-contract-fixture','tools':[]}},
 'messages':[{{'role':'system','content':'s'}},{{'role':'user','content':r['message']}},
 {{'role':'assistant','content':'done','usage':{{'input_tokens':1,'output_tokens':1}},'settings':{{'model':'offline-contract-fixture','tools':[{{'name':'huge schema'}}]}}}}]}}))
""")
 apps={'env':{'DOLPHINBENCH_STATE_PATH':str(state),'DOLPHINBENCH_LOG_PATH':str(log)}}
 options={'runtime_argv':[sys.executable,str(runtime)],'runtime_identity':{'model':'offline-contract-fixture'},'max_attempts':2}
 harness=load_adapter('integrations.dolphinbench:BenchmarkHarness',options,root)
 original=harness._snapshot_apps
 seen=[]
 def snapshot(a):
  value=original(a); seen.append(json.loads(value[str(state)])); return value
 harness._snapshot_apps=snapshot
 record=harness.run_interaction(Interaction('morgan','ingestion','one','Order coffee','2026-01-01',apps,root))
 assert [a['cost_usd'] for a in record.attempts]==[0.25]
 assert seen==[{'orders': []},{'orders': []}], seen  # failed attempt's app writes were rolled back
 assert harness.total_cost_usd('ingestion')==0.75
 from integrations.event_store import EventStore
 stored=json.loads(EventStore(root/'benchmark-raw-fts/morgan/events.sqlite',readonly=True).search('coffee')[0]['text'])
 assert all('settings' not in m and 'usage' not in m for m in stored), stored
''')

    def test_dolphin_grading_matches_empty_app_signature_to_logged_calls(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from copy import deepcopy
import runpy
from harness.submission import grading_calls, SubmissionError

align_app_calls = runpy.run_path('scripts/run-dolphin-full.py')['align_app_calls']
list_name = 'mcp_dolphinbench_apps_list_docs'
write_name = 'mcp_dolphinbench_apps_post_doc_comment'
settings = {'model': 'fixture', 'tools': [
    {'type': 'function', 'function': {'name': list_name, 'parameters': {'type': 'object', 'properties': {}}}},
    {'type': 'function', 'function': {'name': write_name, 'parameters': {'type': 'object', 'properties': {'doc_id': {'type': 'string'}}}}},
]}
usage = {'input_tokens': 1, 'output_tokens': 1}
messages = [
    {'role': 'user', 'content': 'Find and comment on a document.'},
    {'role': 'assistant', 'usage': usage, 'settings': settings,
     'tool_calls': [{'id': 'list', 'name': list_name, 'arguments': {'limit': '5'}}]},
    {'role': 'tool', 'tool_call_id': 'list', 'content': '[]'},
    {'role': 'assistant', 'usage': usage, 'settings': settings,
     'tool_calls': [{'id': 'write', 'name': write_name, 'arguments': {'doc_id': 'one'}}]},
    {'role': 'tool', 'tool_call_id': 'write', 'content': 'true'},
    {'role': 'assistant', 'usage': usage, 'content': 'Done.'},
]
logs = [{'tool': 'list_docs', 'args': {}, 'result': []},
        {'tool': 'post_doc_comment', 'args': {'doc_id': 'one'}, 'result': True}]
row = {'messages': messages, 'app_calls': logs}
capture = {'settings': settings, 'row': row}
original = deepcopy(capture)
assert grading_calls(align_app_calls(capture)['row'], 'fixture') == logs
assert capture == original
capture['row']['app_calls'][1]['args']['doc_id'] = 'two'
try:
    grading_calls(align_app_calls(capture)['row'], 'fixture')
except SubmissionError:
    pass
else:
    raise AssertionError('A different document was credited to the original tool call')
''')

    def test_dolphin_grading_pairs_parallel_calls_logged_out_of_order(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
import runpy
from harness.submission import grading_calls

align_app_calls = runpy.run_path('scripts/run-dolphin-full.py')['align_app_calls']
name = 'mcp_dolphinbench_apps_list_open_prs'
settings = {'model': 'fixture', 'tools': [{'type': 'function', 'function': {'name': name, 'parameters': {
    'type': 'object', 'properties': {'repo': {'default': None}, 'status': {'default': 'open'}}}}}]}
usage = {'input_tokens': 1, 'output_tokens': 1}
# The model omits status in one call (the app applies "open") and sends an
# explicit null in the other; the app logs them in the opposite order.
messages = [
    {'role': 'user', 'content': 'List the PRs.'},
    {'role': 'assistant', 'usage': usage, 'settings': settings, 'tool_calls': [
        {'id': 'a', 'name': name, 'arguments': {'repo': 'docs'}},
        {'id': 'b', 'name': name, 'arguments': {'repo': 'docs', 'status': None}}]},
    {'role': 'tool', 'tool_call_id': 'a', 'content': '[]'},
    {'role': 'tool', 'tool_call_id': 'b', 'content': '[]'},
    {'role': 'assistant', 'usage': usage, 'content': 'None open.'},
]
logs = [{'tool': 'list_open_prs', 'args': {'repo': 'docs', 'status': None}, 'result': []},
        {'tool': 'list_open_prs', 'args': {'repo': 'docs', 'status': 'open'}, 'result': []}]
aligned = align_app_calls({'settings': settings, 'row': {'messages': messages, 'app_calls': logs}})['row']
assert [call['args'] for call in aligned['app_calls']] == [{'repo': 'docs', 'status': None}, {'repo': 'docs'}]
grading_calls(aligned, 'fixture')
''')

    def test_lobu_checkpoint_digest_retries_a_timed_out_query(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from unittest.mock import patch
from integrations.dolphin_lobu import LobuMemoryHarness
harness = LobuMemoryHarness.__new__(LobuMemoryHarness)
harness.tag = 'tag'
replies = [TimeoutError('timed out'), {'error': 'Query exceeded the 5 second timeout.'},
           {'rows': [{'events': 3, 'max_id': 9, 'digest': 'abc'}]}]

class Client:
    org = 'org'
    def post(self, path, body):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

harness.client = lambda: Client()
with patch('integrations.dolphin_lobu.time.sleep'):
    assert harness._digest('alex') == {'scope': 'dolphin-tag-alex', 'events': 3, 'max_id': 9, 'provider_digest': 'abc'}
replies[:] = [{'error': 'permission denied'}]
try:
    harness._digest('alex')
except RuntimeError:
    pass
else:
    raise AssertionError('A non-timeout query error was accepted')
''')

    def test_dolphin_grading_matches_parsed_strings_and_ignores_undeclared_keys(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
import runpy
from harness.submission import grading_calls, SubmissionError

align_app_calls = runpy.run_path('scripts/run-dolphin-full.py')['align_app_calls']
name = 'mcp_dolphinbench_apps_list_inbox'
settings = {'model': 'fixture', 'tools': [{'type': 'function', 'function': {'name': name, 'parameters': {
    'type': 'object', 'properties': {'folder': {}, 'limit': {}, 'author': {'default': None}}}}}]}
usage = {'input_tokens': 1, 'output_tokens': 1}

def capture(arguments, logged):
    messages = [
        {'role': 'user', 'content': 'Check mail.'},
        {'role': 'assistant', 'usage': usage, 'settings': settings,
         'tool_calls': [{'id': 'a', 'name': name, 'arguments': arguments}]},
        {'role': 'tool', 'tool_call_id': 'a', 'content': '[]'},
        {'role': 'assistant', 'usage': usage, 'content': 'Nothing new.'},
    ]
    return {'settings': settings, 'row': {'messages': messages, 'app_calls': [
        {'tool': 'list_inbox', 'args': logged, 'result': []}]}}

# FastMCP parses "null" and "20" and drops include_body, which list_inbox does not declare.
sent = {'folder': 'inbox', 'limit': '20', 'author': 'null', 'include_body': 'true'}
aligned = align_app_calls(capture(sent, {'folder': 'inbox', 'limit': 20, 'author': None}))['row']
assert aligned['app_calls'][0]['args'] == {'folder': 'inbox', 'limit': '20', 'author': 'null'}
grading_calls(aligned, 'fixture')
# A string the app did not parse into the logged value still does not match.
try:
    grading_calls(align_app_calls(capture({'folder': 'inbox', 'limit': '20'},
                                           {'folder': 'archive', 'limit': 20}))['row'], 'fixture')
except SubmissionError:
    pass
else:
    raise AssertionError('A different folder was credited to the sent call')
''')

    def test_isolated_opencode_env_never_writes_the_key_to_config(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from pathlib import Path
import json,os,tempfile
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)
 auth=root/'auth.json'; auth.write_text(json.dumps({'opencode-go':{'type':'api','key':'sekret-value'}}))
 os.environ.update(BENCH_OPENCODE_ISOLATED='1', BENCH_OPENCODE_AUTH_FILE=str(auth))
 os.environ.pop('BENCH_OPENCODE_GO_KEY', None)
 from integrations.opencode_env import apply
 env, config = {}, {}
 apply(env, config, root)
 assert env['XDG_DATA_HOME']==str(root/'data') and env['BENCH_OPENCODE_GO_KEY']=='sekret-value'
 assert 'sekret' not in json.dumps(config)
 assert config['provider']['opencode-go']['options']['apiKey']=='{env:BENCH_OPENCODE_GO_KEY}'
''')


    def test_memory_tools_bridge_and_verified_memory_reuse(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from pathlib import Path
import json,subprocess,sys,tempfile,urllib.request
from integrations.event_store import EventStore
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)
 source=root/'source'
 store=EventStore(source/'benchmark-raw-fts/morgan/events.sqlite')
 store.append('000001', json.dumps([{'role':'user','content':'[2026-01-01] My dentist is Dr. Okafor'}]), {'narrative_time':'2026-01-01'})
 store.append('000002', json.dumps([{'role':'user','content':'[2026-01-02] Allergic to penicillin'}]), {'narrative_time':'2026-01-02'})
 checkpoint=store.checkpoint()
 (source/'benchmark-raw-fts/morgan/frozen.json').write_text(json.dumps(checkpoint))
 (source/'checkpoints').mkdir(); (source/'checkpoints/morgan.json').write_text(json.dumps(checkpoint))
 bridge=subprocess.Popen([sys.executable,'integrations/memory_bridge.py'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
 bridge.stdin.write(json.dumps({'kind':'fts','path':str(source/'benchmark-raw-fts/morgan/events.sqlite')})+'\n'); bridge.stdin.flush()
 info=json.loads(bridge.stdout.readline())
 assert [t['name'] for t in info['tools']]==['search','read']
 def call(name,arguments):
  request=urllib.request.Request(info['url'],data=json.dumps({'name':name,'arguments':arguments}).encode(),
   headers={'Authorization':'Bearer '+info['token'],'Content-Type':'application/json'})
  return json.load(urllib.request.urlopen(request))
 found=call('search',{'query':'dentist','limit':5})['memories']
 assert [m['id'] for m in found]==['000001'] and 'Okafor' in found[0]['text']
 assert [m['id'] for m in call('read',{'ids':['000002','missing']})['memories']]==['000002']
 assert 'error' in call('search',{'query':''})
 try: urllib.request.urlopen(urllib.request.Request(info['url'],data=b'{}',headers={'Authorization':'Bearer wrong'}))
 except urllib.error.HTTPError as error: assert error.code==403
 else: raise AssertionError('unauthenticated call accepted')
 bridge.stdin.close(); bridge.wait(10)
 # Reuse: copied store must verify against the source checkpoint; nothing is pre-injected.
 from integrations.dolphin_tools import FTSToolsHarness
 runtime=root/'runtime.py'; runtime.write_text('print(1)')
 harness=FTSToolsHarness({'runtime_argv':[sys.executable,str(runtime)],'runtime_identity':{'model':'fixture'},
  'memory_from':str(source)}, root/'run')
 assert not (root/'run/benchmark-raw-fts/morgan').exists()  # nothing copied before the runner owns the directory
 harness.adopt_memory()
 harness.verify_checkpoint('morgan',checkpoint)
 assert harness._search(None, True)==[] and harness.identity()['memory_access']=='tools'
 backends=json.loads(__import__('os').environ['BENCH_MEMORY_BACKENDS'])
 assert backends['morgan']['path'].endswith('run/benchmark-raw-fts/morgan/events.sqlite')
''')

    def test_device_sqlite_uses_the_existing_frozen_store(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
from pathlib import Path
import json, sys, tempfile
from unittest.mock import patch
from integrations.dolphin_tools import DeviceSQLiteToolsHarness
from integrations.event_store import EventStore
from integrations.memory_bridge import LobuDeviceSQLiteBackend
with tempfile.TemporaryDirectory() as temp:
 root = Path(temp)
 source = root / 'control'
 store = EventStore(source / 'benchmark-raw-fts/morgan/events.sqlite')
 store.append('001', 'Finch is blue', {'narrative_time': '2026-01-01'})
 checkpoint = store.checkpoint()
 (source / 'checkpoints').mkdir()
 (source / 'checkpoints/morgan.json').write_text(json.dumps(checkpoint))
 before = store.path.read_bytes()
 options = {'runtime_argv': [sys.executable], 'runtime_identity': {'model': 'fixture'},
            'memory_from': str(source), 'base_url': 'http://localhost:1',
            'device_targets': {'morgan': {'connection_id': 17, 'operations': {'search': 'search', 'read': 'read'}}}}
 harness = DeviceSQLiteToolsHarness(options, root / 'device-run')
 memory = {'id': '001', 'text': 'Finch is blue', 'narrative_time': '2026-01-01', 'truncated': False}
 class Client:
  def call(self, method, args):
   assert method == 'operations.execute' and args['connection_id'] == 17
   assert args['operation_key'] == 'read' and args['input'] == {'ids': ['001']}
   return {'status': 'completed', 'output': {'memories': [memory]}}
 def use_fake_client(self, config):
  self.client, self.connection_id, self.operations = Client(), config['connection_id'], config['operations']
 with patch.object(LobuDeviceSQLiteBackend, '__init__', use_fake_client):
  assert harness.freeze('morgan') == checkpoint
 harness.verify_checkpoint('morgan', checkpoint)
 assert harness._search(None, True) == []
 assert harness._frozen_path('morgan').is_file() and store.path.read_bytes() == before
 assert not list((root / 'device-run').rglob('*.sqlite'))
 store.append('002', 'Changed source', {})
 try: harness.verify_checkpoint('morgan', checkpoint)
 except ValueError: pass
 else: raise AssertionError('Changed frozen state accepted')
''')

    def test_dolphin_product_arm_batches_resumes_freezes_and_retrieves(self):
        self.run_contract('DOLPHINBENCH_ROOT', r'''
import json, sys, tempfile
from pathlib import Path
from harness.adapter import Interaction
from integrations.dolphin_products import ProductMemoryHarness

FAKE = """
import json, sys
from pathlib import Path
sys.path.insert(0, %r)
from adapters._bench_protocol import serve
state = Path(%r)
def load(): return json.loads(state.read_text()) if state.exists() else {}
def save(value): state.write_text(json.dumps(value))
def setup(payload): data = load(); data.setdefault(payload['runId'], []); save(data)
def ingest(payload):
    data = load(); data[payload['runId']] += [[s['id'], s['content']] for s in payload['scenario']['steps']]; save(data)
    return {'created': len(payload['scenario']['steps'])}
def retrieve(payload):
    rows = load().get(payload['runId'], [])
    hits = [r for r in rows if set(payload['prompt'].lower().split()) & set(r[1].lower().split())]
    return {'items': [{'id': i, 'text': t} for i, t in hits][:payload['topK']]}
raise SystemExit(serve({'setup': setup, 'ingest': ingest, 'retrieve': retrieve, 'reset': lambda p: None}))
"""

with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    adapter = root / 'fake_adapter.py'
    adapter.write_text(FAKE % (str(Path.cwd()), str(root / 'product.json')))
    options = {'product': 'letta', 'runtime_argv': [sys.executable], 'runtime_identity': {'model': 'none'},
               'top_k': 2, 'ingest_batch': 2, 'adapter_argv': [sys.executable, str(adapter)]}
    def request(item, message):
        return Interaction('morgan', 'ingestion', item, message, '2023-01-0' + item[-1], {}, root)
    history = [('000001', 'launch moved to March'), ('000002', 'offsite in Porto'), ('000003', 'launch party in Lisbon')]

    first = ProductMemoryHarness(options, root / 'run')
    for item, text in history:
        first._append(request(item, text), text, {})
    assert first.delivered('morgan') == {'000001', '000002'}

    # A restart loses the unsent batch but never re-sends a delivered one.
    second = ProductMemoryHarness(options, root / 'run')
    assert second.tag == first.tag
    for item, text in history:
        second._append(request(item, text), text, {})
    checkpoint = second.freeze('morgan')
    stored = json.loads((root / 'product.json').read_text())[second.run_id('morgan')]
    assert [row[0] for row in stored] == ['000001', '000002', '000003'], stored
    assert checkpoint['messages'] == 3 and checkpoint['product'] == 'letta'
    second.verify_checkpoint('morgan', checkpoint)
    try:
        second._append(request('000004', 'late'), 'late', {})
        raise AssertionError('append after freeze was accepted')
    except PermissionError:
        pass

    test = Interaction('morgan', 'tests', '001', 'launch plans', '2026-09-14', {}, root)
    context = second._search(test, readonly=True)
    assert [c['id'] for c in context] == ['000001', '000003'], context
    assert context[0]['metadata'] == {'source_interaction_id': '000001'}

    with (root / 'run/benchmark-letta/morgan/ledger.jsonl').open('a') as stream:
        stream.write(json.dumps({'status': 'delivered', 'ids': ['000009'], 'sha256': 'x'}) + '\n')
    third = ProductMemoryHarness(options, root / 'run')
    try:
        third.verify_checkpoint('morgan', checkpoint)
        raise AssertionError('a changed ledger passed verification')
    except ValueError:
        pass
    for client in (*first._clients.values(), *second._clients.values(), *third._clients.values()):
        client.close()
''')

    def test_hermes_chatgpt_profile_login_staging_and_refresh(self):
        # Needs the Lobu Hermes patch (integrations/upstream-patches) applied to DOLPHINBENCH_ROOT.
        upstream = os.environ.get('DOLPHINBENCH_ROOT', '')
        if upstream and not (Path(upstream) / 'harness/adapters/hermes_lobu.py').is_file():
            self.skipTest('DOLPHINBENCH_ROOT lacks the Lobu Hermes patch')
        self.run_contract('DOLPHINBENCH_ROOT', r'''
import base64, json, os, stat, sys, tempfile, time
from pathlib import Path
from unittest.mock import patch
import yaml

def token(expires_in):
    claims = base64.urlsafe_b64encode(json.dumps({'exp': int(time.time() + expires_in)}).encode()).decode().rstrip('=')
    return f'h.{claims}.s'

def store(home, expires_in):
    (home / 'auth.json').write_text(json.dumps({'providers': {'openai-codex': {
        'tokens': {'access_token': token(expires_in), 'refresh_token': 'r'}}}}))

with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    auth = root / 'auth'
    auth.mkdir()
    store(auth, 10 * 3600)
    python = root / 'python'
    python.touch()
    (root / 'hermes').write_text(f'#!{python}\n')
    os.environ.update({'DOLPHIN_HERMES_AUTH_HOME': str(auth), 'TEST_SOURCE': raw, 'TEST_PYTHON': str(python),
                       'TEST_APPS': str(python), 'TEST_BASE': 'https://chatgpt.com/backend-api/codex'})
    import integrations.hermes_chatgpt as chatgpt
    from reference.execution import hermes_agent
    options = {'reference': 'hermes-builtin-luna', 'source_env': 'TEST_SOURCE', 'python_env': 'TEST_PYTHON',
               'app_python_env': 'TEST_APPS', 'base_url_env': 'TEST_BASE'}
    with patch('harness.adapters.hermes_reference.verify_source', return_value={}), \
            patch('harness.adapters.hermes_reference.interpreter_identity', return_value={}), \
            patch('harness.adapters.hermes_reference.verify_dependencies'):
        adapter = chatgpt.HermesChatGPTAdapter(options, root / 'run')
    model = yaml.safe_load(adapter.generated_templates['morgan']['config.yaml'])['model']
    assert (model['provider'], model['base_url'], model['context_length'], model['default']) == (
        'openai-codex', chatgpt.CODEX_BASE_URL, 272000, 'gpt-5.6-luna'), model
    identity = adapter.identity()
    assert identity['chatgpt_subscription']['official'] is False
    assert 'access_token' not in json.dumps(identity)

    # The login goes only into a turn's container profile, private to the owner.
    assert hermes_agent.copy_regular_tree is chatgpt.copy_with_login
    profile = root / 'profile'
    profile.mkdir()
    (profile / 'config.yaml').write_text('model: {}\n')
    staged = root / 'tmp/payload/output/home/profiles/morgan'
    hermes_agent.copy_regular_tree(profile, staged)
    assert json.loads((staged / 'auth.json').read_text()) == json.loads((auth / 'auth.json').read_text())
    assert stat.S_IMODE((staged / 'auth.json').stat().st_mode) == 0o600
    workspace = root / 'tmp/payload/work'
    hermes_agent.copy_regular_tree(profile, workspace)
    assert not (workspace / 'auth.json').exists() and not (profile / 'auth.json').exists()

    # A token valid for two more hours is used as is; Hermes is not started.
    with patch('subprocess.run') as run:
        assert chatgpt.refresh_login('unused') == {'token': True, 'refreshed': False}
        run.assert_not_called()

    # A token close to expiry is refreshed through Hermes, which must leave a fresh one.
    fake = root / 'fake_hermes.py'
    fake.write_text('import base64, json, os, sys, time\n'
        'from pathlib import Path\n'
        'home = Path(os.environ["HERMES_HOME"])\n'
        'assert os.environ["CODEX_HOME"].startswith(str(home))\n'
        'mode = Path(__file__).with_name("mode").read_text()\n'
        'if mode == "fail": sys.exit("refresh token revoked")\n'
        'hours = float(mode)\n'
        'claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time() + hours * 3600)}).encode()).decode().rstrip("=")\n'
        'data = json.loads((home / "auth.json").read_text())\n'
        'data["providers"]["openai-codex"]["tokens"]["access_token"] = "h." + claims + ".s"\n'
        '(home / "auth.json").write_text(json.dumps(data))\n'
        'print(json.dumps({"token": True, "source": "fixture"}))\n')
    real_run = chatgpt.subprocess.run
    def fake_run(argv, **kwargs):
        return real_run([sys.executable, str(fake)], **kwargs)
    mode = root / 'mode'
    with patch.object(chatgpt.subprocess, 'run', side_effect=fake_run):
        store(auth, 600)
        mode.write_text('10')
        assert chatgpt.refresh_login('unused')['refreshed'] is True
        assert chatgpt.access_token_expiry(auth) > time.time() + 9 * 3600
        store(auth, 600)
        mode.write_text('1')
        try:
            chatgpt.refresh_login('unused')
            raise AssertionError('a token expiring within two hours was accepted')
        except RuntimeError as exc:
            assert 'two hours' in str(exc)
        mode.write_text('fail')
        try:
            chatgpt.refresh_login('unused')
            raise AssertionError('a failed refresh was accepted')
        except RuntimeError as exc:
            assert 'revoked' in str(exc)
''')

    def test_beam_openrouter_usage_is_read_from_upstream_llm_responses(self):
        self.run_contract('PASTDEV_BEAM_ROOT', r'''
import asyncio, json, tempfile
from pathlib import Path
import httpx
import llm  # past.dev's OpenRouter client, unedited
from integrations import beam_usage
# A chat-completions body in the shape of OpenRouter's usage accounting.
usage = {'prompt_tokens': 1200, 'completion_tokens': 12, 'total_tokens': 1212, 'cost': 0.000255, 'is_byok': False,
         'prompt_tokens_details': {'cached_tokens': 1024, 'cache_write_tokens': 0, 'audio_tokens': 0},
         'completion_tokens_details': {'reasoning_tokens': 0}}
def body(content, usage):
    return {'id': 'gen-1', 'model': 'openai/gpt-5.6-luna', 'usage': usage,
            'choices': [{'message': {'role': 'assistant', 'content': content}}]}
responses = iter([httpx.Response(429, json={'error': {'message': 'rate limited'}}),
                  httpx.Response(200, json=body('{"score": 1, "reason": "ok"}', usage)),
                  httpx.Response(200, json=body('An answer.', None))])
sent = []
def handler(request):
    sent.append(json.loads(request.content))
    return next(responses)
llm.RETRY_DELAYS_SECONDS = (0, 0, 0)
llm._http = httpx.AsyncClient(base_url=llm.BASE_URL, transport=httpx.MockTransport(handler))
beam_usage.watch_openrouter(llm)
beam_usage.watch_openrouter(llm)  # a second Run in the process must not record twice
with tempfile.TemporaryDirectory() as raw:
    path = Path(raw) / 'usage.jsonl'
    beam_usage.open_log(path)
    async def calls():
        beam_usage.calling('judge', '3', '3_abstention_0')
        assert await llm.complete_json('judge', {'properties': {'score': {'type': 'number'}, 'reason': {'type': 'string'}},
                                                 'required': ['score', 'reason']}) == {'score': 1, 'reason': 'ok'}
        beam_usage.calling('answer', '3', '3_abstention_1')
        assert await llm.complete_text('answer') == 'An answer.'
    asyncio.run(calls())
    records = [json.loads(line) for line in path.read_text().splitlines()]
assert all(payload['usage'] == {'include': True} for payload in sent), sent
fields = ('kind', 'transport', 'model', 'conversationId', 'questionId', 'inputTokens', 'cachedInputTokens',
          'cacheWriteInputTokens', 'outputTokens', 'reasoningTokens', 'reportedCostUsd', 'usageMissing')
# The rate-limited request carried no usage and left no record; a reply without usage is marked missing.
assert [tuple(r[f] for f in fields) for r in records] == [
    ('judge', 'openrouter', 'openai/gpt-5.6-luna', '3', '3_abstention_0', 1200, 1024, 0, 12, 0, 0.000255, False),
    ('answer', 'openrouter', 'openai/gpt-5.6-luna', '3', '3_abstention_1', None, None, None, None, None, None, True),
], records
''')


if __name__ == '__main__':
    unittest.main()
