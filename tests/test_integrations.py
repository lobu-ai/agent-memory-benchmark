import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from integrations.event_store import EventStore
from integrations.command_client import CommandClient
from integrations.opencode_reader import parse_export
from integrations.opencode_dolphin_runtime import captured_record, decode_response

ROOT = Path(__file__).resolve().parents[1]


class IntegrationTests(unittest.TestCase):
    def test_finished_run_cost_comes_from_its_printed_steps(self):
        from integrations.opencode_dolphin_runtime import _step_cost
        step = lambda cost: json.dumps({'type': 'step_finish', 'part': {'cost': cost}})
        self.assertAlmostEqual(_step_cost('\n'.join([step(0.002), '{"type":"text"}', 'not json', step(0.001)])), 0.003)
        self.assertEqual(_step_cost(''), 0.0)
        self.assertIsNone(_step_cost(step(None)))

    def test_codex_judge_requires_complete_verdict_without_tool_calls(self):
        from integrations.codex_judge import run_codex_judge
        from unittest.mock import patch

        events = [
            {"type": "item.completed", "item": {"type": "reasoning", "text": "Check the facts."}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": '{"correct":true}'}},
            {"type": "turn.completed", "usage": {"input_tokens": 21, "output_tokens": 7}},
        ]
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run") as run:
            output = Path(tmp)
            run.return_value = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
            result = run_codex_judge("public rubric", "gpt-6.2-sol", 30, artifact_dir=output)
            self.assertEqual(json.loads(result["text"]), {"correct": True})
            self.assertEqual(result["usage"], {"promptTokens": 21, "completionTokens": 7, "totalTokens": 28})
            self.assertIsNone(result["costUsd"])
            self.assertEqual(run.call_args.kwargs["input"], "public rubric")
            self.assertIn("read-only", run.call_args.args[0])
            self.assertTrue((output / "codex-events.jsonl").exists())
            events.insert(1, {"type": "item.completed", "item": {"type": "command_execution"}})
            run.return_value.stdout = "\n".join(map(json.dumps, events))
            with self.assertRaisesRegex(RuntimeError, "unexpected tool"):
                run_codex_judge("public rubric", "gpt-6.2-sol", 30, artifact_dir=output)

    def test_index_readiness_requires_completed_same_event_receipts(self):
        from adapters.lobu_search import require_indexed
        from unittest.mock import patch
        args = {'idempotency_key': 'source'}
        writes = [(args, 42)]
        with patch('time.sleep'), patch('time.monotonic', side_effect=[0, 0, 0, 0, 0]):
            with patch('builtins.print'):
                statuses = iter(['pending', 'completed'])
                def call(tool, payload):
                    self.assertEqual((tool, payload), ('save_memory', args))
                    status = next(statuses)
                    return {'id': 42, 'created': False, 'indexing_status': status,
                        'searchable': status == 'completed'}
                self.assertTrue(require_indexed(call, writes)['public_receipts_verified'])
        with self.assertRaisesRegex(RuntimeError, 'not certified'):
            require_indexed(lambda *_: None, writes, timeout=0)
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            require_indexed(lambda *_: {'id': 43, 'created': True}, writes)

    def test_low_load_readiness_confirms_each_event_once_in_order(self):
        import sys
        sys.path.insert(0, str(ROOT / 'adapters'))
        from lobu_ready import wait_indexed
        from unittest.mock import patch
        writes = [({'idempotency_key': 'a'}, 1), ({'idempotency_key': 'b'}, 2)]
        replies = {1: iter(['pending', 'completed']), 2: iter(['completed'])}
        calls = []

        def call(tool, args):
            event = 1 if args['idempotency_key'] == 'a' else 2
            calls.append(event)
            status = next(replies[event])
            return {'id': event, 'created': False, 'indexing_status': status, 'searchable': status == 'completed'}
        with patch('time.sleep') as sleep:
            result = wait_indexed(call, writes, timeout=600, recheck_seconds=30)
        # Event 1 is rechecked once after a slow wait; completed events are never replayed again.
        self.assertEqual(calls, [1, 1, 2])
        sleep.assert_called_once_with(30)
        self.assertEqual(result, {'events': 2, 'indexing_status': 'completed', 'public_receipts_verified': True})
        with self.assertRaisesRegex(RuntimeError, 'changed the durable event'):
            wait_indexed(lambda *_: {'id': 99, 'created': False}, writes[:1], timeout=600)
        with patch('time.sleep'), self.assertRaisesRegex(RuntimeError, 'not certified'):
            wait_indexed(lambda *_: {'id': 1, 'created': False, 'indexing_status': 'pending'}, writes[:1],
                         timeout=10, recheck_seconds=30)

    def test_lobu_search_expands_exact_ids_preserves_rank_and_rejects_foreign_rows(self):
        from adapters.lobu_search import search_events
        calls = []
        foreign = False
        def call(tool, args):
            calls.append((tool, args))
            if tool == 'search_memory':
                ids = [2, 1] if args['query'] == 'orchid' else [1, 2]
                return {'content': [{'id': i, 'match_score': .9} for i in ids]}
            self.assertEqual(tool, 'read_knowledge')
            self.assertNotIn('query', args)
            return {'content': [{'id': i, 'payload_text': 'complete-' + str(i),
                'metadata': {'agent_id': 'foreign' if foreign else 'scope'}} for i in [1, 2]]}
        self.assertEqual([r['id'] for r in search_events(call, 'orchid', 'scope', 2)], [2, 1])
        self.assertEqual(calls[1][1]['content_ids'], [2, 1])
        self.assertEqual(calls[0][1]['agent_id'], 'scope')
        self.assertEqual([r['id'] for r in search_events(call, 'invoice', 'scope', 2)], [1, 2])
        foreign = True
        with self.assertRaisesRegex(RuntimeError, 'outside'):
            search_events(call, 'orchid', 'scope', 2)
        def missing(tool, args):
            return {'content': [{'id': 1}]} if tool == 'search_memory' else {'content': []}
        with self.assertRaisesRegex(RuntimeError, 'omitted'):
            search_events(missing, 'orchid', 'scope', 2)

    def test_subset_preserves_distractors_and_selects_without_answers(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('prepare_subset', ROOT / 'scripts/prepare-v2-subset.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / 'published'
            (data / 'haystacks').mkdir(parents=True)
            questions = [{'id': key, 'domain': 'web', 'eval_function': 'norm_phrase_set_match',
                'answer': answer, 'evidence_trajectory_ids': ['relevant']} for key, answer in [('z', 'easy'), ('a', 'hard')]]
            (data / 'questions.jsonl').write_text(''.join(json.dumps(q) + '\n' for q in questions))
            (data / 'haystacks/lme_v2_small.json').write_text(json.dumps({q['id']: ['relevant', 'distractor'] for q in questions}))
            (data / 'trajectories.jsonl').write_text(''.join(json.dumps({'id': key, 'states': [{}, {}]}) + '\n'
                for key in ('relevant', 'distractor')))
            manifest = module.prepare(data, root / 'selected', count=1)
            self.assertEqual(manifest['question_ids'], ['a'])
            self.assertEqual((manifest['trajectories'], manifest['states']), (2, 4))
            self.assertEqual((root / 'selected/trajectories.jsonl').read_bytes(), (data / 'trajectories.jsonl').read_bytes())

    def test_reader_length_continuation_is_explicit_and_dolphin_rejects_it(self):
        continuation = 'Your last response hit the output token limit (stop reason: length). Do not apologize, recap, or repeat yourself. Break the remaining work into smaller pieces.'
        user = {'role': 'user', 'content': 'Answer Finch.'}
        partial = {'role': 'assistant', 'content': 'Thinking'}
        events = []
        for inputs, message, finish in [([user], partial, 'length'),
                ([user, partial, {'role': 'user', 'content': continuation}], {'role': 'assistant', 'content': 'Finch'}, 'stop')]:
            events.extend([{'type': 'request', 'sessionID': 's', 'kind': 'primary',
                'body': json.dumps({'messages': inputs})},
                {'type': 'response', 'sessionID': 's', 'kind': 'primary', 'status': 200,
                 'body': json.dumps({'choices': [{'message': message, 'finish_reason': finish}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})}])
        exported = {'info': {'id': 's', 'outcome': 'succeeded', 'model': {'providerID': 'p', 'id': 'm'},
            'cost': .01, 'tokens': {'input': 20, 'output': 8}}}
        self.assertEqual(len(captured_record(events, exported, 'p/m', user['content'], allow_length=True)['messages']), 4)
        with self.assertRaises(ValueError):
            captured_record(events, exported, 'p/m', user['content'])
        body = json.loads(events[2]['body'])
        body['messages'][-1]['content'] = 'Injected answer: red'
        events[2]['body'] = json.dumps(body)
        with self.assertRaisesRegex(ValueError, 'additional user'):
            captured_record(events, exported, 'p/m', user['content'], allow_length=True)

    def test_complete_http_capture_reconciles_reasoning_and_tool_continuation(self):
        system = {'role': 'system', 'content': 'Only mock app tools.'}
        user = {'role': 'user', 'content': '[date] Order a latte.'}
        call = {'id': 'c1', 'type': 'function', 'function': {'name': 'mcp_dolphinbench_apps_place_order', 'arguments': '{"restaurant":"Blue Bottle"}'}}
        assistant = {'role': 'assistant', 'content': None, 'tool_calls': [call]}
        tool = {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"ok":true}'}
        usage = {'prompt_tokens': 10, 'completion_tokens': 6, 'total_tokens': 16,
            'completion_tokens_details': {'reasoning_tokens': 2}}
        events = []
        for inputs, message, finish in [([system, user], assistant, 'tool_calls'),
                ([system, user, assistant, tool], {'role': 'assistant', 'content': 'Ordered.'}, 'stop')]:
            events.extend([{'type': 'request', 'sessionID': 's', 'kind': 'primary', 'body': json.dumps({
                'model': 'model', 'messages': inputs, 'tools': [], 'temperature': 0})},
                {'type': 'response', 'sessionID': 's', 'kind': 'primary', 'status': 200, 'body': json.dumps({
                    'choices': [{'message': message, 'finish_reason': finish}], 'usage': usage})}])
        exported = {'info': {'id': 's', 'outcome': 'succeeded', 'model': {'providerID': 'provider', 'id': 'model'},
            'cost': .01, 'tokens': {'input': 20, 'output': 8, 'reasoning': 4}}}
        result = captured_record(events, exported, 'provider/model', user['content'])
        self.assertEqual([m['role'] for m in result['messages']], ['system', 'user', 'assistant', 'tool', 'assistant'])
        self.assertEqual(result['messages'][2]['tool_calls'][0]['arguments']['restaurant'], 'Blue Bottle')
        exported['info']['tokens']['reasoning'] = 0
        with self.assertRaisesRegex(ValueError, 'usage'):
            captured_record(events, exported, 'provider/model', user['content'])
        exported['info']['tokens']['reasoning'] = 4
        incoming = json.loads(events[2]['body'])
        incoming['messages'][0]['content'] = 'Unrecorded replacement system prompt'
        events[2]['body'] = json.dumps(incoming)
        with self.assertRaisesRegex(ValueError, 'append-only'):
            captured_record(events, exported, 'provider/model', user['content'])

    def test_stream_capture_requires_final_usage_and_completion(self):
        chunks = [{'choices': [{'index': 0, 'delta': {'content': 'blue', 'tool_calls': None}, 'finish_reason': None}]},
            {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
            {'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 1, 'total_tokens': 11}}]
        wire = '\n\n'.join('data: ' + json.dumps(c) for c in chunks) + '\n\ndata: [DONE]\n'
        message, usage = decode_response(wire)
        self.assertEqual(message['content'], 'blue')
        self.assertEqual(usage['total_tokens'], 11)
        with self.assertRaises(ValueError):
            decode_response('data: ' + json.dumps(chunks[0]))

    def test_frozen_store_is_durable_readonly_and_persona_isolated(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'morgan.sqlite'
            store = EventStore(path)
            store.append('a', 'Morgan prefers blue pens', {'source': 'a'})
            frozen = store.checkpoint()
            readonly = EventStore(path, readonly=True)
            self.assertEqual(readonly.search('pens')[0]['id'], 'a')
            with self.assertRaises(PermissionError):
                readonly.append('b', 'red', {})
            with self.assertRaises(ValueError):
                store.append('a', 'duplicate', {})
            self.assertEqual(readonly.checkpoint(), frozen)
            self.assertEqual(EventStore(Path(temp) / 'alex.sqlite').search('pens'), [])
            store.append('b', 'now red pens', {})
            self.assertNotEqual(store.checkpoint(), frozen)

    def test_real_jsonl_fts_adapter_lifecycle(self):
        client = CommandClient([sys.executable, str(ROOT / 'adapters/sqlite_fts_adapter.py')])
        try:
            client.call('reset', {})
            client.call('setup', {})
            client.call('ingest', {'scenario': {'steps': [{'id': 'origin', 'content': 'The project codename is Finch.'}]}})
            result = client.call('retrieve', {'prompt': 'project codename', 'topK': 2})
            self.assertEqual(result['items'][0]['id'], 'origin')
            client.call('reset', {})
            self.assertEqual(client.call('retrieve', {'prompt': 'project', 'topK': 2})['items'], [])
        finally:
            client.close()

    def test_command_timeout_and_protocol_mismatch_are_errors(self):
        client = CommandClient([sys.executable, '-c', 'import time;time.sleep(10)'], timeout=.05)
        try:
            with self.assertRaises(TimeoutError):
                client.call('setup', {})
        finally:
            client.close()
        client = CommandClient([sys.executable, '-c', 'print(\'{"id":999,"ok":true}\',flush=True)'])
        try:
            with self.assertRaises(RuntimeError):
                client.call('setup', {})
        finally:
            client.close()

    def test_fact_corrections_survive_incremental_trajectory_inserts(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('test_agentic_adapter', ROOT / 'adapters/lobu_agentic_adapter.py')
        adapter = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(ROOT / 'adapters'))
        try:
            spec.loader.exec_module(adapter)
        finally:
            sys.path.pop(0)
        adapter.STORE_MODE = 'facts'
        adapter.EMBED_WAIT_S = 0
        adapter.extract_facts = lambda text: [{'statement': text, 'subject': 'project', 'attribute': 'color'}]
        adapter.judge_supersede_batch = lambda facts, saved: {0: saved[-1]['id']}
        writes = []
        def call(tool, args):
            if tool == 'save_memory':
                writes.append(args)
                return {'id': len(writes)}
            return {}
        adapter.call_tool = call
        def ingest(run, color):
            adapter.action_ingest({'runId': run, 'scenario': {'id': 'haystack', 'steps': [{'id': color, 'content': color}]}})
        import unittest.mock
        with unittest.mock.patch.dict(os.environ, {'LOBU_RETRIEVE': 'sql', 'LOBU_NO_SUPERSEDE': '0'}):
            adapter.action_reset({})
            ingest('run1', 'blue')
            ingest('run1', 'red')
            self.assertEqual(writes[1]['supersedes_event_id'], 1)
            ingest('run2', 'green')
            self.assertNotIn('supersedes_event_id', writes[2])
            adapter.action_reset({})
            ingest('run1', 'yellow')
            self.assertNotIn('supersedes_event_id', writes[3])

    def test_v2_reader_refuses_any_unresolved_call_before_new_prompts(self):
        from integrations.v2_opencode import install
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / 'different-prompt.inflight').write_text('Uncertain')
            with self.assertRaisesRegex(ValueError, 'Uncertain paid calls'):
                install(SimpleNamespace(), 'provider/model', temp)

    def test_v2_custom_reader_closes_and_reuses_recorded_calls(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations.v2_opencode import install
        with tempfile.TemporaryDirectory() as temp:
            harness = SimpleNamespace()
            install(harness, 'provider/model', temp)
            result = {'text': r'\boxed{blue}', 'model': {'providerID': 'provider', 'id': 'model'},
                      'usage': {'promptTokens': 10, 'completionTokens': 2, 'totalTokens': 12}, 'costUsd': .01}
            async def exercise():
                client = harness.create_async_client()
                args = SimpleNamespace(timeout_seconds=20)
                messages = [{'role': 'user', 'content': 'color?'}]
                first = await harness.call_reader_model_async(client, args, messages)
                second = await harness.call_reader_model_async(client, args, messages)
                self.assertEqual(first, second)
                await client.close()
                with self.assertRaises(ValueError):
                    await harness.call_reader_model_async(client, args, [{'content': [{'type': 'image_url'}]}])
            with patch('integrations.v2_opencode.run_reader', return_value=result) as reader:
                asyncio.run(exercise())
                self.assertEqual(reader.call_count, 1)
            self.assertEqual(len((Path(temp) / 'opencode-reader-calls.jsonl').read_text().splitlines()), 1)

    def test_opencode_export_requires_success_and_real_usage(self):
        sample = {'info': {'id': 's', 'outcome': 'succeeded', 'cost': .01,
            'tokens': {'input': 10, 'output': 6, 'reasoning': 2, 'cache': {'read': 5, 'write': 1}}},
            'messages': [{'type': 'assistant', 'finish': 'stop', 'content': [{'type': 'text', 'text': 'blue'}]}]}
        parsed = parse_export(sample)
        self.assertEqual(parsed['usage']['totalTokens'], 24)
        self.assertEqual(parsed['text'], 'blue')
        sample['info'].pop('tokens')
        with self.assertRaises(ValueError):
            parse_export(sample)
        sample['info']['outcome'] = 'error'
        with self.assertRaises(ValueError):
            parse_export(sample)

    def test_letta_adapter_keeps_its_archive_and_uploads_in_saved_chunks(self):
        import http.server
        import importlib.util
        import threading
        calls = []

        class Letta(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path, body))
                if self.path == '/v1/archives/':
                    reply = {'id': f'archive-{sum(1 for p, _ in calls if p == "/v1/archives/")}'}
                elif self.path.endswith('/passages/batch'):
                    reply = {}
                else:
                    reply = [{'passage': {'text': '[[benchmark_id:000001]]\nlaunch moved'}, 'score': 1}]
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_DELETE(self):
                calls.append((self.path, None))
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Letta)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as raw, unittest.mock.patch.dict(os.environ, {
                'LETTA_BASE_URL': f'http://127.0.0.1:{server.server_port}', 'LETTA_BENCHMARK_STATE_DIR': raw,
                'LETTA_UPLOAD_CHUNK': '2'}):
            spec = importlib.util.spec_from_file_location('letta_adapter', ROOT / 'adapters/letta_adapter.py')
            letta = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(letta)
            run = {'runId': 'dolphin-x-morgan'}
            first = letta.action_setup(run)
            self.assertEqual(letta.action_setup(run), first)
            steps = [{'id': f'00000{i}', 'content': f'message {i}'} for i in range(1, 6)]
            letta.action_ingest({**run, 'scenario': {'steps': steps}})
            result = letta.action_retrieve({**run, 'prompt': 'launch', 'topK': 8})
            uploads = [len(body['passages']) for path, body in calls if path.endswith('/passages/batch')]
            self.assertEqual(uploads, [2, 2, 1])
            self.assertEqual([item['id'] for item in result['items']], ['000001'])
            self.assertEqual(letta.read_state('dolphin-x-morgan')['passages'], [])
            letta.action_reset(run)
            self.assertNotEqual(letta.action_setup(run), first)
        server.shutdown()

    def test_dolphin_retrieval_replay_scores_rankings_by_complete_retrieval(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('replay', ROOT / 'scripts/replay-dolphin-retrieval.py')
        replay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(replay)
        self.assertEqual(replay.rrf([['a', 'b', 'c'], ['c', 'd']], limit=3), ['c', 'a', 'b'])  # b and d tie; first seen wins
        self.assertEqual(replay.interleave(['a', 'b', 'c'], ['b', 'x', 'y'], 2, 4), ['a', 'b', 'x', 'y'])
        rows = {'alex/001': {'need': ['000001', '000002'], 'fts': ['000001', '000002'], 'lobu': ['000002', '000009']},
                'alex/002': {'need': ['000003'], 'fts': ['000004'], 'lobu': ['000003']},
                'alex/003': {'need': [], 'fts': [], 'lobu': []}}
        result = replay.score(rows)
        self.assertEqual(result['fts top 8'], {'all_needed_retrieved': 1, 'tests': 2, 'mean_recall': 0.5})
        self.assertEqual(result['lobu top 8'], {'all_needed_retrieved': 1, 'tests': 2, 'mean_recall': 0.75})
        self.assertEqual(result['fts 8 + lobu 8']['all_needed_retrieved'], 2)

    def test_dolphin_comparison_pools_runs_and_matches_tests(self):
        script = ROOT / 'scripts/compare-dolphin-published.py'
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)

            def run(name, persona, results):
                grades = root / name / 'grades' / persona
                grades.mkdir(parents=True)
                for test_id, passed in results.items():
                    (grades / f'{test_id}.json').write_text(json.dumps({'checks': [{'passed': passed}]}))
                return str(root / name)

            published = root / 'up/results/hermes/x/builtin'
            for persona, tests in {'morgan': {'001': False, '019': True}, 'alex': {'005': True}}.items():
                (published / persona).mkdir(parents=True)
                (published / persona / 'tests.json').write_text(
                    json.dumps({'tests': [{'id': k, 'passed': v} for k, v in tests.items()]}))
            morgan, alex = run('bm', 'morgan', {'001': True, '019': True}), run('ba', 'alex', {'005': False})
            lobu = run('lm', 'morgan', {'001': True, '019': False})
            result = json.loads(subprocess.check_output([sys.executable, str(script), '--run', morgan, '--run', alex,
                '--upstream', str(root / 'up'), '--published', 'hermes/x/builtin']))
            self.assertEqual((result['tests'], result['local_passed'], result['published_passed']), (3, 2, 2))
            self.assertEqual((result['only_local'], result['only_published']), (['morgan/001'], ['alex/005']))
            result = json.loads(subprocess.check_output([sys.executable, str(script), '--run', lobu,
                '--against-run', morgan, '--against-run', alex]))
            self.assertEqual((result['tests'], result['run_passed'], result['only_against']), (2, 1, ['morgan/019']))

    def test_dolphin_summary_counts_only_repeated_agent_failures_as_failed(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('summarize', ROOT / 'scripts/summarize-dolphin-sol.py')
        summary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(summary)
        with tempfile.TemporaryDirectory() as raw:
            capture, grades = Path(raw) / 'capture', Path(raw) / 'grades'
            run = {'release': 'r', 'configuration': {'adapter': {
                'adapter': 'fts', 'top_k': 8, 'runtime': {'model': 'opencode-go/deepseek-v4.1-flash'}}}}
            for path, value in {
                capture / 'run.json': run,
                grades / 'grade-run.json': {'model': summary.MODEL, 'release': 'r', 'runSha256': summary.digest(run)},
                capture / 'tests/alex/001.json': {'row': {'persona': 'alex', 'test_id': '001'}},
                grades / 'grades/alex/001.json': {'checks': [{'passed': True}], 'settings': {}},
                capture / 'store/usage/tests/alex/002.json': {'status': 'failed', 'failed_attempts': [{}, {}, {}]},
                capture / 'store/usage/tests/alex/003.json': {'status': 'failed', 'failed_attempts': [{}, {}]},
                capture / 'store/usage/tests/alex/001.json': {'status': 'completed'},
            }.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(value))
            row = summary.summarize(capture, grades)
            self.assertEqual(row['verdicts'], {'alex/001': True, 'alex/002': False})
            self.assertEqual((row['answered'], row['agentFailures'], row['passed']), (1, ['alex/002'], 1))
            # Attempts archived by a reconciliation count toward the three.
            (capture / 'store/usage/tests/alex/003.json').write_text(json.dumps(
                {'status': 'inflight', 'failed_attempts': [{}]}))
            (capture / 'store/reconciled/tests/alex').mkdir(parents=True)
            (capture / 'store/reconciled/tests/alex/003-1.json').write_text(json.dumps(
                {'record': {'status': 'inflight', 'failed_attempts': [{}, {}]}}))
            self.assertEqual(summary.summarize(capture, grades)['agentFailures'], ['alex/002', 'alex/003'])

    def test_dolphin_reconcile_retries_only_uncertain_attempts(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('reconcile', ROOT / 'scripts/reconcile-dolphin-attempts.py')
        reconcile = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reconcile)
        with tempfile.TemporaryDirectory() as raw:
            run = Path(raw)
            files = {
                'run.json': {},
                'tests/alex/001.inflight': {}, 'tests/alex/002.inflight': {}, 'tests/alex/003.inflight': {},
                'store/usage/tests/alex/002.json': {'status': 'failed', 'failed_attempts': [{}, {}, {}]},
                'store/usage/tests/alex/003.json': {'status': 'inflight', 'failed_attempts': [
                    {'cost_usd': 0.002, 'capture_dir': 'a'}, {'cost_usd': None, 'capture_dir': 'b'}]},
            }
            for name, value in files.items():
                (run / name).parent.mkdir(parents=True, exist_ok=True)
                (run / name).write_text(json.dumps(value))
            actions = reconcile.plan(run)
            self.assertEqual([(a['test'], a['action']) for a in actions],
                             [('alex/001', 'retry'), ('alex/002', 'keep-failed'), ('alex/003', 'retry')])
            reconcile.apply(actions, 'now')
            self.assertEqual(sorted(p.name for p in (run / 'tests/alex').iterdir()), ['002.inflight'])
            self.assertFalse((run / 'store/usage/tests/alex/003.json').exists())
            archived = json.loads((run / 'store/reconciled/tests/alex/003-1.json').read_text())
            self.assertEqual((archived['known_cost_usd'], archived['unknown_cost_attempts']), (0.002, ['b']))

    def test_dolphin_summary_reads_grades_written_by_a_product_answer_run(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('summarize', ROOT / 'scripts/summarize-dolphin-sol.py')
        summary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(summary)
        with tempfile.TemporaryDirectory() as raw:
            capture = Path(raw)
            run = {'release': 'r', 'configuration': {'adapter': {
                'adapter': 'benchmark-letta-v1', 'product': 'letta', 'product_version': '0.16.8', 'top_k': 8,
                'runtime': {'model': 'opencode-go/deepseek-v4.1-flash'}}}}
            judged = {'passed': True, 'messages': [{'role': 'user', 'content': 'grade'}]}
            for path, value in {
                capture / 'run.json': run,
                capture / 'checkpoints/alex.json': {'run_id': 'x', 'product': 'letta', 'messages': 5011},
                capture / 'tests/alex/001.json': {'row': {'persona': 'alex', 'test_id': '001'}},
                capture / 'grades/alex/001.json': {'checks': [judged], 'settings': {'model': summary.MODEL}},
            }.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(value))
            row = summary.summarize(capture, capture)
            self.assertEqual((row['product'], row['historiesByPersona'], row['verdicts']),
                             ('letta', {'alex': 5011}, {'alex/001': True}))
            (capture / 'grades/alex/001.json').write_text(json.dumps(
                {'checks': [judged], 'settings': {'model': 'another-judge'}}))
            with self.assertRaises(ValueError):
                summary.summarize(capture, capture)

    def test_dolphin_launcher_process_workers_isolate_global_state_and_report_failures(self):
        import importlib.util
        import time
        spec = importlib.util.spec_from_file_location('run_dolphin_full', ROOT / 'scripts/run-dolphin-full.py')
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        with tempfile.TemporaryDirectory() as raw:
            out = Path(raw)

            def job(name):
                # Like upstream's Hermes adapter: set process-wide state, wait, then read it back.
                os.environ['BENCH_TEST_HOME'] = name
                time.sleep(0.3)
                (out / name).write_text(os.environ['BENCH_TEST_HOME'])

            launcher.run_parallel([(job, f'job{i}') for i in range(6)], workers=3, processes=True)
            self.assertEqual({p.name: p.read_text() for p in out.iterdir()}, {f'job{i}': f'job{i}' for i in range(6)})
            self.assertNotIn('BENCH_TEST_HOME', os.environ)

            def failing(name):
                if name == 'bad':
                    raise RuntimeError('turn failed')
                (out / name).write_text('ok')

            with self.assertRaisesRegex(ValueError, r"1 job\(s\) failed; first: RuntimeError\('turn failed'\)"):
                launcher.run_parallel([(failing, 'bad'), (failing, 'good')], workers=2, processes=True)
            self.assertEqual((out / 'good').read_text(), 'ok')

    def test_dolphin_launcher_accepts_only_the_recorded_upstream_patch(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('run_dolphin_full', ROOT / 'scripts/run-dolphin-full.py')
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)

        def git(*args):
            return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / 'upstream'
            repo.mkdir()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            (repo / 'runner.py').write_text('print("upstream")\n')
            git('add', '.')
            git('commit', '-qm', 'pinned')
            launcher.PIN = git('rev-parse', 'HEAD')
            launcher.check_upstream(repo)
            (repo / 'runner.py').write_text('print("patched")\n')
            (repo / 'adapter.py').write_text('ADAPTER = 1\n')
            git('add', '-N', 'adapter.py')
            patch = Path(raw) / 'recorded.patch'
            patch.write_text(git('diff', 'HEAD') + '\n')
            with self.assertRaisesRegex(ValueError, 'uncommitted'):
                launcher.check_upstream(repo, patch)
            git('add', '.')
            git('commit', '-qm', 'recorded patch')
            launcher.check_upstream(repo, patch)
            with self.assertRaisesRegex(ValueError, 'tested revision'):
                launcher.check_upstream(repo)
            other = Path(raw) / 'other.patch'
            other.write_text(patch.read_text().replace('ADAPTER = 1', 'ADAPTER = 2'))
            with self.assertRaisesRegex(ValueError, 'does not match'):
                launcher.check_upstream(repo, other)
            (repo / 'extra.py').write_text('EXTRA = 1\n')
            git('add', '.')
            git('commit', '-qm', 'unrecorded change')
            with self.assertRaisesRegex(ValueError, 'on top of the pinned'):
                launcher.check_upstream(repo, patch)


    def test_dolphin_summary_counts_only_repeated_agent_failures_as_failed(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('summarize', ROOT / 'scripts/summarize-dolphin-sol.py')
        summary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(summary)
        with tempfile.TemporaryDirectory() as raw:
            capture, grades = Path(raw) / 'capture', Path(raw) / 'grades'
            run = {'release': 'r', 'configuration': {'adapter': {
                'adapter': 'fts', 'top_k': 8, 'runtime': {'model': 'opencode-go/deepseek-v4.1-flash'}}}}
            for path, value in {
                capture / 'run.json': run,
                grades / 'grade-run.json': {'model': summary.MODEL, 'release': 'r', 'runSha256': summary.digest(run)},
                capture / 'tests/alex/001.json': {'row': {'persona': 'alex', 'test_id': '001'}},
                grades / 'grades/alex/001.json': {'checks': [{'passed': True}], 'settings': {}},
                capture / 'store/usage/tests/alex/002.json': {'status': 'failed', 'failed_attempts': [{}, {}, {}]},
                capture / 'store/usage/tests/alex/003.json': {'status': 'failed', 'failed_attempts': [{}, {}]},
                capture / 'store/usage/tests/alex/001.json': {'status': 'completed'},
            }.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(value))
            row = summary.summarize(capture, grades)
            self.assertEqual(row['verdicts'], {'alex/001': True, 'alex/002': False})
            self.assertEqual((row['answered'], row['agentFailures'], row['passed']), (1, ['alex/002'], 1))

    def test_beam_recall_bounds_time_and_keeps_ranked_ids_out_of_supersede_chains(self):
        from types import SimpleNamespace
        from integrations.beam_lobu import Run
        calls, foreign = [], False
        def call(tool, args):
            calls.append(args)
            self.assertEqual(tool, 'read_knowledge')
            if 'query' in args:  # 5 is a fact memory, 3 a turn
                return {'content': [{'id': 3}] if args.get('semantic_type') == 'note' else [{'id': 5}, {'id': 3}]}
            # An id read returns the whole chain: 4 is the memory 5 superseded.
            return {'content': [{'id': i, 'semantic_type': 'fact', 'payload_text': f'text-{i}', 'metadata': {
                'agent_id': 'foreign' if foreign else 'beam-100k-t-7', 'source_id': f's{i}',
                **({'memory_id': f'M{i}'} if i != 3 else {'role': 'user'})}} for i in (3, 4, 5)]}
        run = Run.__new__(Run)
        run.args, run.tag = SimpleNamespace(split='100k', as_of='past', facts=True), 't'
        run.lobu = SimpleNamespace(call=call)
        items = run.lobu_items(SimpleNamespace(id='7'), SimpleNamespace(text='q', as_of='2024-04-05T12:00:00Z'))
        self.assertEqual([i['eventId'] for i in items], [5, 3])
        self.assertEqual((items[0]['kind'], items[1]['role']), ('fact', 'user'))
        self.assertEqual((calls[0]['until'], calls[0]['agent_id']), ('2024-04-05T12:00:00.000Z', 'beam-100k-t-7'))
        self.assertEqual(calls[1]['content_ids'], [5, 3])
        # Without --facts the evidence is turns only, whatever else the load's scope holds.
        run.args.facts = False
        turns = run.lobu_items(SimpleNamespace(id='7'), SimpleNamespace(text='q', as_of='2024-04-05T12:00:00Z'))
        self.assertEqual([i['eventId'] for i in turns], [3])
        foreign = True
        with self.assertRaisesRegex(RuntimeError, 'outside'):
            run.lobu_items(SimpleNamespace(id='7'), SimpleNamespace(text='q', as_of='2024-04-05T12:00:00Z'))

    def test_beam_passages_drop_later_hits_and_replace_each_turn_with_its_passage(self):
        from types import SimpleNamespace
        from integrations.beam_lobu import Run
        times = {1: '2024-04-05T11:00:00.000Z', 2: '2024-04-05T12:00:00.001Z', 3: '2024-04-05T10:00:00.000Z'}
        calls, passages = [], {i: f'…passage-{i}…' for i in (1, 2, 3)}
        def call(tool, args):
            calls.append((tool, args))
            if tool == 'search_memory':  # search_memory takes no date bound: 2 comes after the question
                return {'content': [{'id': i, 'occurred_at': times[i], **({'text_content': passages[i]}
                                                                           if passages[i] is not None else {})}
                                    for i in (1, 2, 3)]}
            return {'content': [{'id': i, 'occurred_at': times[i], 'payload_text': str(i) * 300, 'metadata': {
                'agent_id': 'beam-100k-t-7', 'source_id': f's{i}', 'role': 'user'}} for i in args['content_ids']]}
        run = Run.__new__(Run)
        run.tag, run.lobu = 't', SimpleNamespace(call=call)
        run.encoding = SimpleNamespace(encode=list, decode=''.join)  # one token per character
        run.args = SimpleNamespace(split='100k', as_of='past', memory='lobu', evidence='passages',
                                   always_guidance=False, claims=False, recall_budget=1000)
        conversation, question = SimpleNamespace(id='7'), SimpleNamespace(text='q', as_of='2024-04-05T12:00:00Z')
        recalled = run.recall(conversation, question)
        self.assertEqual([r['content'] for r in recalled['results']], ['…passage-1…', '…passage-3…'])
        self.assertEqual(recalled['searched'], 2)
        self.assertNotIn('until', calls[0][1])
        self.assertEqual(calls[1][1]['content_ids'], [1, 3])
        passages[3] = None  # a hit without its passage fails the question instead of sending no text
        with self.assertRaisesRegex(RuntimeError, r'no passage for events \[3\]'):
            run.recall(conversation, question)

    def test_beam_turns_are_stored_a_millisecond_apart_and_asked_at_their_turn(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from integrations.beam_lobu import Run
        # past.dev's dataset: the n-th turn is n microseconds after its day.
        day = datetime(2024, 4, 5, 12, tzinfo=timezone.utc)
        turns = [SimpleNamespace(message_id=f't{n}', role='user', author='Ann', content=f'budget turn {n}',
                                 session_id='s0', timestamp=day + timedelta(microseconds=n)) for n in range(3)]
        conversation = SimpleNamespace(id='7', title='c', messages=turns)
        asked = SimpleNamespace(text='budget', as_of='2024-04-05T12:00:00.000001Z')  # right after t1
        saves = []
        def call(tool, args):
            saves.append(args)
            return {'id': len(saves)}
        with tempfile.TemporaryDirectory() as raw:
            run = Run.__new__(Run)
            run.args, run.tag = SimpleNamespace(split='100k', memory='lobu', as_of='past'), 't'
            run.lobu, run.ledger_dir, run.fts_dir = SimpleNamespace(call=call), Path(raw), Path(raw)
            run.ingest(conversation)
            self.assertEqual([a['occurred_at'] for a in saves],
                             ['2024-04-05T12:00:00.000Z', '2024-04-05T12:00:00.001Z', '2024-04-05T12:00:00.002Z'])
            self.assertEqual(run.until(asked), '2024-04-05T12:00:00.001Z')
            run.ingest_fts(conversation)
            self.assertEqual(sorted(i['sourceId'] for i in run.fts_items(conversation, asked)), ['t0', 't1'])
            # A ledger from a load that stored other times is not resumed into this one.
            ledger = run.ledger('7')
            rows = [json.loads(line) for line in ledger.read_text().splitlines()]
            rows[2]['args']['occurred_at'] = '2024-04-05T12:00:00.000Z'
            ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            with self.assertRaisesRegex(RuntimeError, 'older load'):
                run.ingest(conversation)

    def test_beam_agent_replay_captures_answered_turns_and_recalls_with_the_plugin_search(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from integrations.beam_lobu import AGENT_RECALL, Run
        def turn(i, role, content):
            return SimpleNamespace(message_id=f't{i}', role=role, content=content,
                                   timestamp=datetime(2024, 3, 1 + i, tzinfo=timezone.utc))
        # Two prompts before one reply, a reply with no new prompt, and an unanswered prompt.
        turns = [turn(0, 'user', 'first'), turn(1, 'user', 'second ' * 300), turn(2, 'assistant', 'reply'),
                 turn(3, 'assistant', 'again'), turn(4, 'user', 'unanswered')]
        saves, searches = [], []
        def call(tool, args):
            if tool == 'save_memory':
                saves.append(args)
                return {'id': 100 + len(saves)}
            searches.append((tool, args))
            if tool == 'read_knowledge':  # exact expansion returns the whole record
                return {'content': [{'id': 101, 'occurred_at': '2024-03-03T00:00:00Z', 'text_content': saves[0]['content'],
                                     'metadata': saves[0]['metadata']}]}
            return {'content': [{'id': 101, 'text_content': 'snippet'}], 'entities': []}
        with tempfile.TemporaryDirectory() as raw:
            run = Run.__new__(Run)
            run.args, run.tag = SimpleNamespace(split='100k', memory='agent', agent_recall='inject', always_guidance=False,
                                             evidence='turns', claims=False), 't'
            run.lobu, run.ledger_dir = SimpleNamespace(call=call), Path(raw)
            run.encoding = SimpleNamespace(encode=str.split, decode=' '.join)
            run.dataset = SimpleNamespace(utc_iso=lambda t: t.isoformat().replace('+00:00', 'Z'))
            conversation = SimpleNamespace(id='7', messages=turns)
            writes = run.ingest(conversation)
            self.assertEqual([event for _, event in writes], [101])
            content = saves[0]['content']
            self.assertIn('User (verbatim excerpt): "second', content)
            self.assertIn('[... excerpt truncated ...]', content)
            self.assertNotIn('first', content)
            self.assertIn('Assistant (generated response, not user assertions): "reply"', content)
            self.assertEqual((saves[0]['semantic_type'], saves[0]['metadata']['agent_id'], saves[0]['occurred_at']),
                             ('observation', 'beam-100k-t-7', '2024-03-03T00:00:00.000Z'))
            self.assertEqual([event for _, event in run.ingest(conversation)], [101])
            self.assertEqual(len(saves), 1)  # a resumed replay reads the ledger instead of writing again
            recalled = run.recall(conversation, SimpleNamespace(text='q'))
            run.args.agent_recall, run.args.recall_budget = 'expand', 8000
            expanded = run.recall(conversation, SimpleNamespace(text='q'))
        self.assertEqual(recalled, {'content': [{'id': 101, 'text_content': 'snippet'}], 'entities': []})
        scope = 'beam-100k-t-7'
        self.assertEqual(searches, [
            ('search_memory', {'query': 'q', 'agent_id': scope, **AGENT_RECALL}),
            # expand: the same ranking at its result ceiling, then the ranked ids read whole
            ('search_memory', {'query': 'q', 'agent_id': scope, **AGENT_RECALL, 'content_limit': 50}),
            ('read_knowledge', {'content_ids': [101], 'agent_id': scope, 'limit': 2000})])
        self.assertEqual([item['content'] for item in expanded['results']], [content])
        self.assertEqual(expanded['results'][0]['occurredAt'], '2024-03-03T00:00:00Z')

    def test_codex_transport_keeps_replies_after_transport_notices_and_rejects_tool_steps(self):
        import asyncio
        from unittest.mock import patch
        from integrations import codex_llm
        notice = {'type': 'item.completed', 'item': {'type': 'error', 'message': 'Falling back to HTTPS: 429'}}
        reply = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{"score": 1}'}}
        tool = {'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'ls'}}
        with tempfile.TemporaryDirectory() as raw:
            def fake(events):
                path = Path(raw) / 'codex'
                lines = '\n'.join(f"echo '{json.dumps(e)}'" for e in [*events, {'type': 'turn.completed'}])
                path.write_text(f'#!/bin/sh\ncat > /dev/null\n{lines}\n')
                path.chmod(0o755)
                return {'BENCH_CODEX_BIN': str(path), 'BEAM_CODEX_DEBUG_DIR': raw}
            schema = {'properties': {'score': {'type': 'number'}}, 'required': ['score']}
            with patch.dict(os.environ, fake([notice, reply])):
                self.assertEqual(asyncio.run(codex_llm.complete_json('judge', schema)), {'score': 1})
            with patch.dict(os.environ, fake([tool, reply])), patch.object(codex_llm, 'RETRY_DELAYS_SECONDS', (0,)):
                with self.assertRaises(codex_llm.CodexToolUse) as caught:
                    asyncio.run(codex_llm.complete_json('judge', schema))
            self.assertFalse(codex_llm.stops_the_run(caught.exception))  # it fails one verdict, not the run

    def test_beam_fact_writer_resumes_a_cut_window_from_its_recorded_reply(self):
        import asyncio
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from integrations.beam_facts import FactWriter
        turns = [SimpleNamespace(message_id=f't{i}', role='user' if i % 2 == 0 else 'assistant', author='Ann',
                                 content='word ' * 10, timestamp=datetime(2024, 3, 1 + i, tzinfo=timezone.utc))
                 for i in range(20)]
        replies = [{'memories': [{'kind': 'fact', 'text': 'Ann uses Flask 2.', 'turn': 't0', 'replaces': None}]},
                   {'memories': [{'kind': 'fact', 'text': 'Ann upgraded to Flask 3 (previously 2).', 'turn': 't16',
                                  'replaces': 'M1'},
                                 {'kind': 'guidance', 'text': 'Answer in bullet points.', 'turn': 'nope',
                                  'replaces': None}]}]
        with tempfile.TemporaryDirectory() as raw:
            saves, asked, cut = {}, [], []
            def call(tool, args):
                if len(saves) == 2 and args['idempotency_key'] not in saves and not cut:
                    cut.append(True)
                    raise RuntimeError('cut off')
                saves.setdefault(args['idempotency_key'], (100 + len(saves), args))
                return {'id': saves[args['idempotency_key']][0]}
            async def complete_json(prompt, schema):
                asked.append(prompt)
                return replies[len(asked) - 1]
            run = SimpleNamespace(scope=lambda cid: f'scope-{cid}', output=Path(raw),
                                  encoding=SimpleNamespace(encode=str.split), lobu=SimpleNamespace(call=call),
                                  extract_llm=SimpleNamespace(complete_json=complete_json),
                                  dataset=SimpleNamespace(utc_iso=lambda t: t.isoformat().replace('+00:00', 'Z')))
            conversation = SimpleNamespace(id='9', messages=turns)
            events = {t.message_id: i + 1 for i, t in enumerate(turns)}
            with self.assertRaisesRegex(RuntimeError, 'cut off'):
                asyncio.run(FactWriter(run, conversation, events).write())
            writer = FactWriter(run, conversation, events)
            current = asyncio.run(writer.write())
        self.assertEqual(len(asked), 2)  # the cut window replayed its recorded reply
        self.assertEqual(len(saves), 3)
        self.assertEqual(sorted(args['content'] for args, _ in current),
                         ['Ann upgraded to Flask 3 (previously 2).', 'Answer in bullet points.'])
        upgraded = next(args for args, _ in current if args['semantic_type'] == 'fact')
        self.assertEqual((upgraded['supersedes_event_id'], upgraded['parent_event_id']), (100, 17))
        self.assertEqual(writer.stats()['retired'], 1)
        self.assertEqual(writer.stats()['fixedCitations'], 1)

    def test_beam_claim_writer_files_changed_values_under_one_key_without_supersede_links(self):
        import asyncio
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from integrations.beam_claims import ClaimWriter
        turns = [SimpleNamespace(message_id=f't{i}', role='user' if i % 2 == 0 else 'assistant', author='Ann',
                                 content='word ' * 10, timestamp=datetime(2024, 3, 1 + i, tzinfo=timezone.utc))
                 for i in range(20)]
        def claim(subject, attribute, value, turn, effective=None):
            return {'subject': subject, 'attribute': attribute, 'value': value, 'effective': effective, 'turn': turn}
        replies = [{'claims': [claim('Project Gallery', 'number of cards', '8 cards', 't0'),
                               claim('first sprint', 'end', 'March 29, 2024', 't1', '2024-03-29')]},
                   {'claims': [claim('project  gallery', 'Number of cards.', '10 cards.', 't16'),
                               claim('deploy', '', 'Fly.io', 't16'),
                               claim('deploy', 'target', 'Fly.io', 'nope')]}]
        with tempfile.TemporaryDirectory() as raw:
            saves, asked, cut = {}, [], []
            def call(tool, args):
                if len(saves) == 2 and args['idempotency_key'] not in saves and not cut:
                    cut.append(True)
                    raise RuntimeError('cut off')
                saves.setdefault(args['idempotency_key'], (100 + len(saves), args))
                return {'id': saves[args['idempotency_key']][0]}
            async def complete_json(prompt, schema):
                asked.append(prompt)
                return replies[len(asked) - 1]
            run = SimpleNamespace(scope=lambda cid: f'scope-{cid}', output=Path(raw),
                                  encoding=SimpleNamespace(encode=str.split), lobu=SimpleNamespace(call=call),
                                  extract_llm=SimpleNamespace(complete_json=complete_json),
                                  dataset=SimpleNamespace(utc_iso=lambda t: t.isoformat().replace('+00:00', 'Z')))
            conversation = SimpleNamespace(id='9', messages=turns)
            events = {t.message_id: i + 1 for i, t in enumerate(turns)}
            with self.assertRaisesRegex(RuntimeError, 'cut off'):
                asyncio.run(ClaimWriter(run, conversation, events).write())
            writer = ClaimWriter(run, conversation, events)
            written = asyncio.run(writer.write())
        self.assertEqual(len(asked), 2)  # the cut window replayed its recorded reply
        self.assertIn('Project Gallery | number of cards | 8 cards', asked[1])  # the key to reuse
        self.assertEqual([args['content'] for args, _ in written], [
            'Ann: Project Gallery number of cards: 8 cards.',
            'Assistant (proposed): first sprint end: March 29, 2024. Effective 2024-03-29.',
            'Ann: project gallery Number of cards: 10 cards.',
            'Ann: deploy target: Fly.io.'])
        self.assertEqual({args['semantic_type'] for args, _ in written}, {'fact'})
        self.assertFalse(any('supersedes_event_id' in args for args, _ in written))
        ten = written[2][0]
        self.assertEqual((ten['parent_event_id'], ten['occurred_at']), (17, '2024-03-17T00:00:00.000Z'))
        self.assertEqual(written[3][0]['parent_event_id'], 19)  # an unknown turn id cites the window's last user turn
        self.assertEqual(writer.stats(), {'claims': 4, 'keys': 3, 'keysWithLaterValues': 1, 'fixedCitations': 1})

    def test_beam_claim_recall_stamps_values_replaced_by_the_as_of_time_and_puts_claims_first(self):
        from types import SimpleNamespace
        from integrations.beam_lobu import Run
        scope = 'beam-100k-t-7'
        def record(event_id, key, day, content):
            return {'claimId': f'C{event_id}', 'eventId': event_id, 'key': key, 'args': {
                'content': content, 'occurred_at': f'2024-03-{day:02d}T00:00:00.000Z',
                'metadata': {'agent_id': scope, 'source_id': f's{event_id}'}}}
        cards, sprint = ['gallery', 'cards'], ['sprint', 'end']
        ledger = [{'window': 0, 'saved': [record(201, cards, 1, 'Ann: gallery cards: 8.'),
                                          record(204, sprint, 2, 'Ann: sprint end: March 29.')]},
                  {'window': 1, 'saved': [record(202, cards, 10, 'Ann: gallery cards: 10.')]},
                  {'window': 2, 'saved': [record(203, cards, 20, 'Ann: gallery cards: 12.')]}]
        searches, hits = [], [201, 204, 202]
        def call(tool, args):
            searches.append(args)
            if args.get('semantic_type') == 'fact':
                return {'content': [{'id': i} for i in hits]}
            if 'query' in args:
                return {'content': [{'id': 5}]}
            return {'content': [{'id': 5, 'occurred_at': '2024-03-03T00:00:00Z', 'text_content': 'turn',
                                 'metadata': {'agent_id': scope, 'source_id': 't5', 'role': 'user'}}]}
        with tempfile.TemporaryDirectory() as raw:
            (Path(raw) / 'claims').mkdir()
            (Path(raw) / 'claims/7.jsonl').write_text(''.join(json.dumps(line) + '\n' for line in ledger))
            run = Run.__new__(Run)
            run.args = SimpleNamespace(split='100k', memory='lobu', as_of='past', evidence='turns', claims=True,
                                       facts=False, always_guidance=False, recall_budget=8000)
            run.tag, run.output, run.claims = 't', Path(raw), {}
            run.lobu, run.encoding = SimpleNamespace(call=call), SimpleNamespace(encode=str.split, decode=' '.join)
            conversation = SimpleNamespace(id='7')
            def recalled(as_of):
                return [(r.get('kind'), r['content'], r.get('supersededAt'))
                        for r in run.recall(conversation, SimpleNamespace(text='q', as_of=as_of))['results']]
            # As of March 15 the 10-card claim is current and the 12-card claim does not exist yet.
            self.assertEqual(recalled('2024-03-15T00:00:00Z'), [
                ('claim', 'Ann: gallery cards: 8.', '2024-03-10T00:00:00.000Z'),
                ('claim', 'Ann: gallery cards: 10.', None),
                ('claim', 'Ann: sprint end: March 29.', None),
                (None, 'turn', None)])
            kinds = {args.get('semantic_type'): args for args in searches if 'query' in args}
            self.assertEqual(kinds['fact'], {'query': 'q', 'agent_id': scope, 'semantic_type': 'fact', 'limit': 12,
                                             'until': '2024-03-15T00:00:00.000Z'})
            self.assertEqual(sorted(kinds, key=str), ['fact', 'note'])  # the turn search leaves claims out
            run.args.as_of = 'end'  # at the end the 12-card claim replaces both earlier values
            self.assertEqual(recalled('2024-03-15T00:00:00Z')[:4], [
                ('claim', 'Ann: gallery cards: 8.', '2024-03-10T00:00:00.000Z'),
                ('claim', 'Ann: gallery cards: 12.', None),
                ('claim', 'Ann: sprint end: March 29.', None),
                ('claim', 'Ann: gallery cards: 10.', '2024-03-20T00:00:00.000Z')])
            hits.append(999)
            with self.assertRaisesRegex(RuntimeError, 'no claims ledger holds'):
                recalled('2024-03-15T00:00:00Z')

    def test_beam_usage_records_codex_calls_and_counts_a_resumed_run_once(self):
        import asyncio
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations import beam_usage, codex_llm
        from integrations.beam_facts import FactWriter
        from integrations.beam_lobu import Run
        # What codex-cli 0.171.0 printed for a one-word reply, with a reply both callers can parse.
        reply = {'type': 'item.completed', 'item': {'id': 'item_0', 'type': 'agent_message', 'text': '{"score": 1}'}}
        done = {'type': 'turn.completed', 'usage': {'input_tokens': 6732, 'cached_input_tokens': 4480,
                                                    'cache_write_input_tokens': 0, 'output_tokens': 5,
                                                    'reasoning_output_tokens': 0}}
        turns = [SimpleNamespace(message_id=f't{i}', role='user', author='Ann', content='word ' * 10,
                                 timestamp=datetime(2024, 3, 1 + i, tzinfo=timezone.utc)) for i in range(20)]
        conversation = SimpleNamespace(id='9', messages=turns)  # two extraction windows
        questions = [SimpleNamespace(id=f'9_abstention_{i}', text='q', category='abstention', annotations={},
                                     as_of=None, gold_answers=[]) for i in range(2)]
        with tempfile.TemporaryDirectory() as raw:
            def codex(name, succeeding=None):
                """A codex binary whose first `succeeding` execs print the events above and the rest fail."""
                path, count = Path(raw) / name, Path(raw) / f'{name}.count'
                lines = '\n'.join(f"echo '{json.dumps(e)}'" for e in [reply, done])
                stop = f'[ "$n" -ge {succeeding} ] && exit 1\n' if succeeding is not None else ''
                path.write_text(f'#!/bin/sh\ncat > /dev/null\nn=$(cat {count} 2>/dev/null || echo 0)\n'
                                f'echo $((n + 1)) > {count}\n{stop}{lines}\n')
                path.chmod(0o755)
                return {'BENCH_CODEX_BIN': str(path)}
            async def judge(question, answer):
                return (await codex_llm.complete_json('judge', {'properties': {}, 'required': []}))['score'], {}
            run = Run.__new__(Run)
            run.recall = lambda conversation, question: {'results': []}
            run.prompts = SimpleNamespace(answer_prompt=lambda *args: 'answer')
            run.llm, run.scoring = codex_llm, SimpleNamespace(score_question=judge)
            facts = SimpleNamespace(scope=lambda cid: f'scope-{cid}', output=Path(raw), extract_llm=codex_llm,
                                    encoding=SimpleNamespace(encode=str.split), lobu=None,
                                    dataset=SimpleNamespace(utc_iso=lambda t: t.isoformat()))
            async def answer(questions):
                return [await run.answer(conversation, q, asyncio.Semaphore(1)) for q in questions]
            path = Path(raw) / 'usage.jsonl'
            with patch.object(codex_llm, 'RETRY_DELAYS_SECONDS', ()):
                # The first attempt stops on the second extraction window and on the second question.
                with patch.object(beam_usage, '_log', beam_usage.UsageLog(path)):
                    with patch.dict(os.environ, codex('extract-1', succeeding=1)):
                        with self.assertRaises(codex_llm.CodexStop):
                            asyncio.run(FactWriter(facts, conversation, {}).write())
                    with patch.dict(os.environ, codex('score-1', succeeding=2)):
                        self.assertEqual(asyncio.run(answer(questions[:1]))[0]['score'], 1)
                        with self.assertRaises(codex_llm.CodexStop):
                            asyncio.run(answer(questions[1:]))
                # The resumed attempt reuses the first window's recorded reply and asks the conversation again.
                with patch.object(beam_usage, '_log', beam_usage.UsageLog(path)), \
                        patch.dict(os.environ, codex('resume')):
                    asyncio.run(FactWriter(facts, conversation, {}).write())
                    self.assertEqual([row['score'] for row in asyncio.run(answer(questions))], [1, 1])
            records = [json.loads(line) for line in path.read_text().splitlines()]
            totals = beam_usage.totals(path, {'9'}, scored={'9'})
        self.assertEqual([(r['kind'], r['window'], r['questionId'], r['usageMissing']) for r in records], [
            ('extract', 0, None, False), ('extract', 1, None, True),
            ('answer', None, '9_abstention_0', False), ('judge', None, '9_abstention_0', False),
            ('answer', None, '9_abstention_1', True),
            ('extract', 1, None, False),
            ('answer', None, '9_abstention_0', False), ('judge', None, '9_abstention_0', False),
            ('answer', None, '9_abstention_1', False), ('judge', None, '9_abstention_1', False)])
        self.assertEqual({key: records[0][key] for key in ('transport', 'model', 'conversationId', 'inputTokens',
                                                            'cachedInputTokens', 'outputTokens', 'reasoningTokens')},
                         {'transport': 'codex', 'model': 'gpt-5.6-luna', 'conversationId': '9', 'inputTokens': 6732,
                          'cachedInputTokens': 4480, 'outputTokens': 5, 'reasoningTokens': 0})
        self.assertEqual(totals['attempts'], 2)
        # Kept: the resumed attempt's scoring, and each window from the attempt whose reply the ledger kept.
        self.assertEqual({kind: (t['calls'], t['inputTokens'], t['cachedInputTokens'], t['outputTokens'])
                          for kind, t in totals['byKind'].items()},
                         {'answer': (2, 13464, 8960, 10), 'extract': (2, 13464, 8960, 10),
                          'judge': (2, 13464, 8960, 10)})
        self.assertEqual((totals['discarded']['calls'], totals['discarded']['usageMissing']), (4, 2))
        self.assertEqual(totals['scoredConversationsWithUsage'], 1)

    def test_beam_refuses_to_resume_an_output_directory_with_other_scoring_settings(self):
        import contextlib
        import io
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import patch
        from integrations import beam_lobu, beam_usage
        turns = [SimpleNamespace(message_id=f't{i}', role='user', author='Ann', content=f'budget turn {i}',
                                 session_id='s', timestamp=datetime(2024, 3, 1 + i, tzinfo=timezone.utc))
                 for i in range(2)]
        question = SimpleNamespace(id='1_abstention_0', text='budget', category='abstention', annotations={},
                                   as_of='2024-03-01T00:00:00Z', gold_answers=[])
        conversation = SimpleNamespace(id='1', title='c', messages=turns, questions=[question])

        async def answered(*args):
            return 'answer'

        async def judged(question, answer):
            return 1.0, {'method': 'fake'}

        async def nothing(*args):
            return {}
        # past.dev's modules, without a model: one conversation, one question, answered and judged in process.
        upstream = (SimpleNamespace(load_rows=lambda split: ([conversation], 'rev'), build_conversation=lambda row: row,
                                    utc_iso=lambda t: t.isoformat().replace('+00:00', 'Z')),
                    SimpleNamespace(answer_prompt=lambda *args: 'prompt', SOURCE_URL='u', SOURCE_SHA256='h'),
                    SimpleNamespace(MODEL='m', REASONING_EFFORT=None, complete_text=answered, _post_once=nothing,
                                    stops_the_run=lambda error: False, close=nothing),
                    SimpleNamespace(score_question=judged, summarize=lambda rows: {
                        'categories': {}, 'questions': len(rows), 'microAverage': 1.0}),
                    {})
        tokenizer = SimpleNamespace(get_encoding=lambda name: SimpleNamespace(encode=str.split, decode=' '.join))
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw) / 'out'
            summary, rows = output / 'summary.json', output / 'results.jsonl'

            def run(*flags):
                argv = ['beam_lobu.py', '--upstream', raw, '--memory', 'fts', '--output', str(output), *flags]
                with patch.object(sys, 'argv', argv), patch.object(beam_lobu, 'load_upstream', lambda path: upstream), \
                        patch.dict(sys.modules, {'tiktoken': tokenizer}), \
                        patch.dict(os.environ, {'OPENROUTER_API_KEY': 'unused'}), \
                        patch.object(beam_usage, '_log', None), contextlib.redirect_stdout(io.StringIO()):
                    beam_lobu.main()
                return json.loads(summary.read_text())

            first = run('--recall-budget', '6000')
            self.assertEqual((first['questions'], first['recall']['maxEvidenceTokens']), (1, 6000))
            # A changed setting is refused before the run writes anything, and the refusal names the way out.
            with self.assertRaises(SystemExit) as refused:
                run('--recall-budget', '4000')
            self.assertIn('recall.maxEvidenceTokens', str(refused.exception))
            self.assertIn('--output', str(refused.exception))
            self.assertEqual(json.loads(summary.read_text())['recall']['maxEvidenceTokens'], 6000)
            # The same settings resume: nothing is left to score, and the one row stays.
            self.assertEqual(run('--recall-budget', '6000')['questions'], 1)
            self.assertEqual(len(rows.read_text().splitlines()), 1)

            # A directory from before the record is read as its summary says, a setting an older summary
            # leaves out as the harness's only behaviour then, and is recorded once it resumes.
            (output / 'run-settings.json').unlink()
            older = json.loads(summary.read_text())
            del older['recall']['evidence'], older['lobuBuild']
            summary.write_text(json.dumps(older))
            with self.assertRaises(SystemExit) as refused:
                run('--recall-budget', '6000', '--as-of', 'past')
            self.assertIn('recall.asOf', str(refused.exception))
            run('--recall-budget', '6000')
            self.assertTrue((output / 'run-settings.json').exists())
            # Rows with neither a record nor a summary have no settings to resume with.
            (output / 'run-settings.json').unlink()
            summary.unlink()
            with self.assertRaises(SystemExit) as refused:
                run('--recall-budget', '6000')
            self.assertIn('--output', str(refused.exception))
            self.assertFalse(summary.exists())

if __name__ == '__main__':
    unittest.main()
