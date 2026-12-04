import { expect, test } from 'bun:test';
import { convertLongMemEvalToBenchmarkSuite } from '../datasets/longmemeval';

test('V1 gold evidence flags stay outside adapter-visible text and metadata', () => {
  const suite = convertLongMemEvalToBenchmarkSuite([{
    question_id: 'q1', question_type: 'single-session', question: 'What color?', answer: 'blue', question_date: '2024-01-02',
    haystack_dates: ['2024-01-01'], haystack_session_ids: ['session1'],
    haystack_sessions: [[{ role: 'user', content: 'I prefer blue.', has_answer: true }]], answer_session_ids: ['session1'],
  }], { variant: 'oracle' });
  const scenario = suite.scenarios[0]!;
  expect(scenario.questions[0]!.expectedSourceStepIds).toEqual(['session1']);
  expect(JSON.stringify(scenario.steps)).not.toMatch(/has_answer|evidence_turns/);
});
