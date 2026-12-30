import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'integrations/frontiermemory')]

import lobu_frontiermemory as fm  # noqa: E402
from integrations import codex_llm  # noqa: E402


def lesson(topic, text, kind='fact'):
    return {'topic': topic, 'kind': kind, 'title': text, 'lesson': text, 'evidence': 'said so'}


class FakeLobu:
    def __init__(self, truncated=()):
        self.rows, self.truncated = {}, truncated

    def call(self, tool, args):
        if tool == 'save_memory':
            event_id = len(self.rows) + 1
            self.rows[event_id] = {'id': event_id, 'metadata': args['metadata'], 'payload_text': args['content'],
                                   'occurred_at': args.get('occurred_at'), 'payload_truncated': event_id in self.truncated}
            return {'id': event_id}
        # A row outside the request stands for the supersede chain read_knowledge can add.
        return {'content': [*(self.rows[i] for i in args['content_ids']), {'id': 999}]}


class FakeModel:
    def __init__(self, extracted, page):
        self.extracted, self.page, self.prompts = extracted, page, []

    async def complete_json(self, prompt, schema):
        self.prompts.append(prompt)
        found = self.extracted if 'lessons' in schema['properties'] else self.page
        reply = found(prompt) if callable(found) else found
        if isinstance(reply, Exception):
            raise reply
        return reply


class FrontierMemoryTests(unittest.TestCase):
    def build(self, model, lobu=None, sources=('t1',)):
        with tempfile.TemporaryDirectory() as raw:
            files = []
            for source in sources:
                path = Path(raw) / f'{source}.jsonl'
                path.write_text(json.dumps({'timestamp': '2026-10-23T00:00:00Z', 'text': f'session {source}'}))
                files.append((source, path))
            memory = Path(raw) / 'job/memory'
            summary = asyncio.run(fm.build_memory(files, lobu or FakeLobu(), model, 'scope', memory))
            return summary, {p.relative_to(memory).as_posix(): p.read_text() for p in memory.rglob('*') if p.is_file()}

    def test_render_reads_any_record_shape_and_drops_identifiers(self):
        raw = '\n'.join([
            json.dumps({'uuid': 'NOISE', 'timestamp': '2026-10-23T00:00:01.5Z',
                        'message': {'role': 'user', 'content': 'never force-push'}}),
            json.dumps({'timestamp': '2026-10-23T00:00:03', 'message': {'content': [
                {'type': 'tool_use', 'id': 'NOISE', 'input': {'command': 'bun test'}}]}}),
            'a plain log line'])
        text, ended = fm.render(raw)
        for kept in ('never force-push', 'bun test', 'a plain log line'):
            self.assertIn(kept, text)
        self.assertNotIn('NOISE', text)
        self.assertEqual(ended, '2026-10-23T00:00:03.000Z')
        self.assertLess(len(fm.render(json.dumps({'output': 'x' * 100_000}))[0]), fm.STRING_CHARS + 100)

    def test_a_long_session_is_split_without_loss_and_every_part_sees_the_ending(self):
        text = '\n\n'.join(f'step {n} ' + 'y' * 500 for n in range(300)) + '\n\nTHE OUTCOME'
        self.assertEqual(''.join(''.join(fm.split(text, 10_000)).split()), ''.join(text.split()))
        prompts = fm.extraction_prompts('t1', text)
        self.assertGreater(len(prompts), 1)
        self.assertTrue(all(prompt.count('THE OUTCOME') == 1 for prompt in prompts))

    def test_the_memory_folder_is_written_from_what_lobu_returns(self):
        model = FakeModel({'lessons': [lesson('Letta Code', 'tests use bun'), lesson('user', 'never push', 'constraint')]},
                          lambda prompt: {'rules': ['Never\npush.'], 'details_markdown': ''}
                          if 'TOPIC user' in prompt else {'rules': ['Use bun.'], 'details_markdown': '## Tests\nbun'})
        lobu = FakeLobu()
        summary, files = self.build(model, lobu)
        self.assertEqual(sorted(files), ['MEMORY.md', 'topics/letta-code.md'])
        self.assertIn('## user\n\n- Never push.\n', files['MEMORY.md'])
        self.assertLess(files['MEMORY.md'].index('## user'), files['MEMORY.md'].index('## letta-code'))
        self.assertIn('(topics/letta-code.md)', files['MEMORY.md'])
        self.assertEqual((summary['lessons'], summary['topics'], summary['skipped']), (2, 2, []))
        self.assertEqual({row['metadata']['agent_id'] for row in lobu.rows.values()}, {'scope'})
        self.assertEqual(lobu.rows[1]['occurred_at'], '2026-10-23T00:00:00.000Z')

    def test_a_failed_reply_is_recorded_and_its_lessons_are_kept(self):
        def extracted(prompt):
            return codex_llm.CodexToolUse('used a tool') if 'SESSION t2' in prompt \
                else {'lessons': [lesson('repo', 'tests use bun')]}
        summary, files = self.build(FakeModel(extracted, ValueError('not JSON')), sources=('t1', 't2'))
        self.assertEqual([(s['step'], s['name']) for s in summary['skipped']], [('extract', 't2'), ('consolidate', 'repo')])
        self.assertIn('tests use bun', files['topics/repo.md'])

    def test_a_cut_lesson_or_no_lessons_or_an_exhausted_subscription_stops_the_run(self):
        page = {'rules': [], 'details_markdown': ''}
        with self.assertRaisesRegex(RuntimeError, '1 of 1 saved lessons'):
            self.build(FakeModel({'lessons': [lesson('repo', 'x')]}, page), FakeLobu(truncated={1}))
        with self.assertRaisesRegex(RuntimeError, 'no lessons'):
            self.build(FakeModel({'lessons': []}, page))
        with self.assertRaises(ExceptionGroup) as stopped:
            self.build(FakeModel(codex_llm.CodexStop('limit'), page))
        self.assertIsInstance(stopped.exception.exceptions[0], codex_llm.CodexStop)

    def test_options_need_a_base_url_and_refuse_unknown_keys(self):
        self.assertEqual(fm.options(['base_url=http://127.0.0.1:1'])['effort'], 'medium')
        for bad in ([], ['effort=low'], ['base_url=x', 'token=y']):
            with self.assertRaises(ValueError):
                fm.options(bad)


if __name__ == '__main__':
    unittest.main()
