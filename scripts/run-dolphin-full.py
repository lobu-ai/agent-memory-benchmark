#!/usr/bin/env python3
"""Run DolphinBench's native runner stages with the three personas in parallel.

Each persona's history is still ingested strictly in chronological order, by
the upstream Runner._execute, so memory at message N only reflects messages
before N. Personas have separate memory stores and app workspaces, so running
them side by side changes wall-clock time only. Tests are independent (fresh
app state, read-only frozen memory) and may run concurrently.

--judge-model replaces the fixed Azure gpt-5.6-sol judge with a declared,
noncanonical OpenCode or ChatGPT judge. Such grades are never a valid submission.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
PIN = '81cb6f8405b40a9e76089cef650806a80af06ea2'


def check_upstream(upstream, patch=None):
    """Upstream must be the pinned revision, or the pinned revision plus exactly `patch` in one commit."""
    def git(*args):
        return subprocess.check_output(['git', '-C', str(upstream), *args])
    if git('status', '--porcelain', '--untracked-files=no').strip():
        raise ValueError('Upstream has uncommitted changes')
    head = git('rev-parse', 'HEAD').decode().strip()
    if patch is None:
        if head != PIN:
            raise ValueError('Upstream differs from the tested revision')
        return
    if git('rev-parse', 'HEAD^').decode().strip() != PIN:
        raise ValueError('Commit the upstream patch directly on top of the pinned revision')
    expected = subprocess.check_output(['git', 'apply', '--numstat', str(patch.resolve())], cwd=upstream)
    if git('diff', '--numstat', PIN, 'HEAD') != expected:
        raise ValueError('Upstream commit does not match the recorded patch')
    check = subprocess.run(['git', 'apply', '--check', '--reverse', str(patch.resolve())], cwd=upstream,
                           capture_output=True)
    if check.returncode:
        raise ValueError('Upstream commit does not match the recorded patch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'ingest', 'evaluate', 'package'])
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--confirm-paid-calls', action='store_true')
    parser.add_argument('--judge-model', help='Substitute OpenCode model or codex/gpt-6.2-sol through ChatGPT')
    parser.add_argument('--answers-only', action='store_true',
        help='Evaluate and save agent interactions without grading. Resume evaluate to grade the saved interactions.')
    parser.add_argument('--grade-existing', type=Path,
        help='Grade saved interactions into this directory, leaving the answer run and older grades intact')
    parser.add_argument('--answer-exit-file', type=Path,
        help='Follow an active answer run until this completion file appears')
    parser.add_argument('--test-workers', type=int, default=3)
    parser.add_argument('--pilot-personas', nargs='+', choices=['morgan', 'alex', 'riley'],
        help='Pilot only: restrict the run to these personas')
    parser.add_argument('--pilot-tests', type=int, help='Pilot only: seeded random sample of N eligible tests per persona')
    parser.add_argument('--pilot-seed', type=int, default=0)
    parser.add_argument('--raw-history', action='store_true',
        help='Ingest every selected dated history message verbatim without agent processing. '
             'Measures raw-event retrieval outside the upstream submission protocol.')
    parser.add_argument('--upstream-patch', type=Path,
        help='Accept upstream as the pinned revision plus exactly this patch, committed on top of it '
             '(integrations/upstream-patches/). Without it, upstream must be the clean pinned revision.')
    parser.add_argument('--pilot-prefix', type=int,
        help='Pilot only (never a submission): ingest the first N history messages per persona and run only '
             'tests whose load-bearing facts are established entirely within them. Labels select tests; '
             'they never reach the agent.')
    args = parser.parse_args()
    if args.answers_only and args.stage != 'evaluate':
        parser.error('--answers-only requires the evaluate stage')
    if args.grade_existing and (args.stage != 'evaluate' or not args.judge_model
                                or not args.confirm_paid_calls or args.answers_only):
        parser.error('--grade-existing requires evaluate, --judge-model and --confirm-paid-calls')
    if args.answer_exit_file and not args.grade_existing:
        parser.error('--answer-exit-file requires --grade-existing')
    upstream = args.upstream.resolve()
    try:
        check_upstream(upstream, args.upstream_patch)
    except ValueError as exc:
        parser.error(str(exc))
    sys.path[:0] = [str(upstream), str(ROOT)]
    import harness.runner as runner_module
    from harness.durable_json import save_json as save
    from harness.submission import load_json

    def workers(self, requested=None):
        # Upstream's Hermes adapter sets HERMES_HOME and the Hermes binary in
        # process-wide state for each turn, as upstream's sequential runner
        # expects, so concurrent Hermes turns run in separate processes.
        from harness.adapters.hermes import HermesAdapter
        return {'workers': requested, 'processes': isinstance(self.adapter, HermesAdapter)}

    def ingest(self):
        def persona_job(persona, release):
            checkpoint = self.directory / 'checkpoints' / f'{persona}.json'
            if checkpoint.exists():
                self.adapter.verify_checkpoint(persona, load_json(checkpoint.read_bytes()))
                return
            total = len(release['sessions'])
            for index, spec in enumerate(release['sessions'], 1):
                self._execute('ingestion', persona, spec)
                if index % 50 == 0 or index == total:
                    print(json.dumps({'persona': persona, 'ingested': index, 'of': total}), flush=True)
            save(checkpoint, self.adapter.freeze(persona))
            print(json.dumps({'persona': persona, 'frozen': True}), flush=True)
        run_parallel([(persona_job, persona, release) for persona, release in self.release.items()],
                     **workers(self))
        self._collect_cost('ingestion')

    def evaluate(self):
        for persona in self.release:
            path = self.directory / 'checkpoints' / f'{persona}.json'
            if not path.exists():
                raise ValueError(f'Complete ingestion first: {persona}')
            self.adapter.verify_checkpoint(persona, load_json(path.read_bytes()))
        self._saved_cost('ingestion')
        lock, done = threading.Lock(), [0]
        specs = [(persona, spec) for persona, release in self.release.items() for spec in release['tests']]

        def test_job(persona, spec):
            evidence = self._execute('tests', persona, spec)
            grade_path = self._path('grades', persona, str(spec['id']).zfill(3))
            if not args.answers_only and not grade_path.exists():
                save(grade_path, self._grade(spec, align_app_calls(evidence)))
            with lock:
                done[0] += 1
                if done[0] % 25 == 0 or done[0] == len(specs):
                    print(json.dumps({'answered' if args.answers_only else 'graded': done[0], 'of': len(specs)}), flush=True)
        run_parallel([(test_job, persona, spec) for persona, spec in specs], **workers(self, args.test_workers))
        self._collect_cost('tests')

    if args.pilot_prefix or args.pilot_personas or args.pilot_tests:
        if (args.pilot_prefix or 1) < 1 or (args.pilot_tests or 1) < 1:
            parser.error('pilot sizes must be positive')
        original_release = runner_module.read_release

        def pilot_release(directory):
            release = original_release(directory)
            if args.pilot_personas:
                release = {p: d for p, d in release.items() if p in args.pilot_personas}
            for data in release.values():
                if args.pilot_prefix:
                    data['sessions'] = data['sessions'][:args.pilot_prefix]
                kept = {s['id'] for s in data['sessions']}

                def answerable(test, facts=data['facts'], kept=kept):
                    return all(sid in kept for fid in test['load_bearing_facts']
                               for field in ('source_session_ids', 'related_history_session_ids')
                               for sid in facts[fid].get(field, []))
                data['tests'] = [test for test in data['tests'] if answerable(test)]
                if args.pilot_tests and len(data['tests']) > args.pilot_tests:
                    import random
                    chosen = set(random.Random(args.pilot_seed).sample(range(len(data['tests'])), args.pilot_tests))
                    data['tests'] = [t for i, t in enumerate(data['tests']) if i in chosen]
            print(json.dumps({'pilot_prefix': args.pilot_prefix, 'raw_history': args.raw_history,
                              'sessions': {p: len(d['sessions']) for p, d in release.items()},
                              'tests': {p: [str(t['id']) for t in d['tests']] for p, d in release.items()}}), flush=True)
            return release
        runner_module.read_release = pilot_release
    def raw_ingest(self):
        from harness.adapter import Interaction

        def persona_job(persona, release):
            checkpoint = self.directory / 'checkpoints' / f'{persona}.json'
            if checkpoint.exists():
                self.adapter.verify_checkpoint(persona, load_json(checkpoint.read_bytes()))
                return
            marker = self.directory / 'raw-ingest' / f'{persona}.started'
            written = self.directory / 'raw-ingest' / f'{persona}.written'
            if written.exists():
                if load_json(written.read_bytes()) != {'historyCount': len(release['sessions'])}:
                    raise ValueError('Raw ingestion marker does not match the current history')
                save(checkpoint, self.adapter.freeze(persona))
                print(json.dumps({'persona': persona, 'frozen': True}), flush=True)
                return
            if marker.exists() and not getattr(self.adapter, 'resumable_append', False):
                raise ValueError('Interrupted raw ingestion; use a fresh output directory')
            # A resumable adapter keeps its own delivery ledger and skips what it already stored.
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text('started')
            for index, spec in enumerate(release['sessions'], 1):
                request = Interaction(persona, 'ingestion', spec['id'], spec['messages'][0].strip(),
                                      spec['narrative_date'], {}, self.directory)
                self.adapter._append(request, json.dumps([{'role': 'user', 'content': request.dated_message}], ensure_ascii=False),
                                     {'narrative_time': request.narrative_time, 'source_interaction_id': spec['id'],
                                      'phase': 'ingestion', 'raw_history': True})
                if index % 500 == 0 or index == len(release['sessions']):
                    print(json.dumps({'persona': persona, 'raw_written': index}), flush=True)
            save(written, {'historyCount': len(release['sessions'])})
            save(checkpoint, self.adapter.freeze(persona))
            print(json.dumps({'persona': persona, 'frozen': True}), flush=True)
        run_parallel([(persona_job, persona, release) for persona, release in self.release.items()])
        # No model or paid memory call happened during raw ingestion.
        save(self.directory / 'costs' / 'ingestion.json', {'total_cost_usd': 0.0})

    def reuse_ingest(self):
        # Adopt another run's frozen memory: verify each source checkpoint against
        # the actual store (copied files or the shared Lobu scope); write nothing.
        source = Path(self.adapter.memory_from)
        self.adapter.adopt_memory()
        for persona in self.release:
            checkpoint = load_json((source / 'checkpoints' / f'{persona}.json').read_bytes())
            self.adapter.verify_checkpoint(persona, checkpoint)
            target = self.directory / 'checkpoints' / f'{persona}.json'
            if not target.exists():
                save(target, checkpoint)
            print(json.dumps({'persona': persona, 'reused_memory_from': str(source), 'verified': True}), flush=True)
        save(self.directory / 'costs' / 'ingestion.json', load_json((source / 'costs' / 'ingestion.json').read_bytes()))

    def external_ingest(self):
        # Memory already lives in an external database: record its checkpoint, write nothing.
        for persona in self.release:
            target = self.directory / 'checkpoints' / f'{persona}.json'
            if not target.exists():
                save(target, self.adapter.freeze(persona))
            checkpoint = load_json(target.read_bytes())
            self.adapter.verify_checkpoint(persona, checkpoint)
            print(json.dumps({'persona': persona, 'external_checkpoint': checkpoint}), flush=True)
        save(self.directory / 'costs' / 'ingestion.json', {'total_cost_usd': 0.0})

    def dispatch_ingest(self):
        if getattr(self.adapter, 'external_memory', False):
            return external_ingest(self)
        if getattr(self.adapter, 'memory_from', None):
            return reuse_ingest(self)
        return raw_ingest(self) if args.raw_history else ingest(self)

    runner_module.Runner.ingest = dispatch_ingest
    runner_module.Runner.evaluate = evaluate
    if args.grade_existing:
        return grade_existing(runner_module, args, upstream, load_json, save)
    if args.judge_model:
        from integrations.opencode_judge import install_dolphin
        install_dolphin(runner_module, args.judge_model, Path(yaml_output(args.config)) / 'substitute-judge')
    argv = [args.stage, '--config', str(args.config)]
    if args.confirm_paid_calls:
        argv.append('--confirm-paid-calls')
    return runner_module.main(argv)


def grade_existing(runner_module, args, upstream, load_json, save):
    """Grade public test captures as they arrive, with a separate output lock."""
    from integrations.opencode_judge import install_dolphin

    grade_root = args.grade_existing.resolve()
    source = Path(yaml_output(args.config))
    release = runner_module.read_release(upstream)
    recorded = load_json((source / 'run.json').read_bytes())
    release_digest = runner_module.digest(release)
    if recorded['release'] != release_digest:
        raise ValueError('The capture release does not match the selected test set')
    if source == grade_root or (source / 'grades') == grade_root:
        raise ValueError('Use a separate directory for the new judge evidence')
    grading = runner_module.Runner.__new__(runner_module.Runner)
    grading.allow_paid = True
    jobs = {(persona, str(spec['id']).zfill(3)): spec for persona, data in release.items()
            for spec in data['tests']}
    identity = {'release': release_digest, 'source': str(source),
                'runSha256': runner_module.digest(recorded), 'model': args.judge_model}

    def grade_one(key, input_path, output_path):
        evidence = load_json(input_path.read_bytes())
        if evidence['row']['persona'] != key[0] or evidence['row']['test_id'] != key[1]:
            raise ValueError(f'Saved test identity mismatch: {key}')
        grade = grading._grade(jobs[key], align_app_calls(evidence))
        save(output_path, grade)

    with runner_module.run_lock(grade_root):
        path = grade_root / 'grade-run.json'
        if path.exists() and load_json(path.read_bytes()) != identity:
            raise ValueError('Judge, source run or release changed for these grades')
        if not path.exists():
            save(path, identity)
        install_dolphin(runner_module, args.judge_model, grade_root / 'substitute-judge')
        while True:
            answer_finished = not args.answer_exit_file or args.answer_exit_file.exists()
            ready = []
            completed = 0
            for key in jobs:
                persona, case_id = key
                input_path = source / 'tests' / persona / f'{case_id}.json'
                output_path = grade_root / 'grades' / persona / f'{case_id}.json'
                if output_path.exists():
                    completed += 1
                elif input_path.exists():
                    ready.append((grade_one, key, input_path, output_path))
            if ready:
                run_parallel(ready, workers=args.test_workers)
                completed += len(ready)
                print(json.dumps({'graded': completed, 'of': len(jobs)}), flush=True)
            if completed == len(jobs):
                return 0
            if answer_finished:
                print(json.dumps({'graded': completed, 'of': len(jobs), 'status': 'incomplete'}), flush=True)
                return 1
            time.sleep(15)


def align_app_calls(evidence):
    """Grade the agent's actual tool arguments with the mock app's actual results.

    The mock app logs canonical arguments with defaults for optional
    parameters the model omitted (e.g. ``author: null``), while upstream
    grading requires each logged call to equal a conversation call. A logged
    call is aligned to an unused conversation call of the same tool whose
    arguments match the values consumed by the app. FastMCP ignores keys an
    app tool's closed schema does not declare, so those keys are stripped from
    the grading copy. It also parses a JSON-text string for a non-string
    parameter (``"null"`` becomes null, ``"5"`` becomes 5), so such a string
    matches its parsed value. Other arguments must match their logged values.
    The saved conversation and app log stay intact.
    """
    import copy
    from harness.submission import check_messages
    evidence = copy.deepcopy(evidence)
    row = evidence['row']
    if 'app_calls' not in row:
        return evidence
    for message in row['messages']:
        if not message.get('tool_calls'):
            continue
        settings = message.get('settings', evidence['settings'])
        declared = {}
        for tool in settings.get('tools', []):
            function = tool.get('function', tool)
            name = function.get('name', '')
            parameters = function.get('parameters', {})
            if (name.startswith(('mcp_dolphinbench_apps_', 'mcp__dolphinbench_apps__'))
                    and parameters.get('type') == 'object'
                    and parameters.get('additionalProperties') in (None, False)):
                declared[name] = set(parameters.get('properties') or {})
        for sent in message['tool_calls']:
            if sent['name'] in declared and isinstance(sent['arguments'], dict):
                sent['arguments'] = {key: value for key, value in sent['arguments'].items()
                                     if key in declared[sent['name']]}
    transcript = check_messages(row['messages'], 'alignment')
    calls = row['app_calls']

    def consumed(logged, value):
        if logged == value:
            return True
        if isinstance(value, str) and not isinstance(logged, str):
            try:
                return json.loads(value) == logged
            except ValueError:
                return False
        return False

    candidates = [[i for i, sent in enumerate(transcript) if sent['tool'] == call['tool']
                   and isinstance(call.get('args'), dict)
                   and all(key in call['args'] and consumed(call['args'][key], value)
                           for key, value in sent['args'].items())]
                  for call in calls]
    # Parallel tool calls can be logged in a different order than they were
    # sent, so pair them one-to-one (augmenting paths), not first come first
    # served. When first come first served pairs every call, this gives the
    # same pairing.
    owner = {}

    def assign(index, seen):
        for candidate in candidates[index]:
            if candidate not in seen:
                seen.add(candidate)
                if candidate not in owner or assign(owner[candidate], seen):
                    owner[candidate] = index
                    return True
        return False

    for index in range(len(calls)):
        assign(index, set())
    paired = {index: candidate for candidate, index in owner.items()}
    row['app_calls'] = [{**call, 'args': transcript[paired[index]]['args']} if index in paired else call
                        for index, call in enumerate(calls)]
    return evidence


def yaml_output(config):
    import yaml
    data = yaml.safe_load(config.read_text())
    return (config.resolve().parent / data['output']).resolve()


def run_parallel(jobs, workers=None, processes=False):
    """Run jobs; one failure never stops unrelated jobs. Re-raise after all finish.

    With processes=True each worker is a forked process, so jobs that change
    process-wide state (environment variables, module globals) cannot see
    each other's. Jobs then communicate only through files.
    """
    if processes:
        return run_forked(jobs, min(workers or len(jobs), len(jobs)))
    errors = []

    def wrapped(function, *values):
        try:
            function(*values)
        except BaseException as exc:  # noqa: BLE001 - reported below, then re-raised
            errors.append(exc)
            print(json.dumps({'job_failed': [str(v)[:40] for v in values[:1]], 'error': repr(exc)[:500]}), flush=True)
            traceback.print_exc()
    with ThreadPoolExecutor(max_workers=workers or len(jobs)) as pool:
        for future in [pool.submit(wrapped, *job) for job in jobs]:
            future.result()
    if errors:
        raise ValueError(f'{len(errors)} job(s) failed; first: {errors[0]!r}')


def run_forked(jobs, workers):
    import multiprocessing
    import queue
    context = multiprocessing.get_context('fork')
    tasks, failures = context.Queue(), context.Queue()
    for index in range(len(jobs)):
        tasks.put(index)
    for _ in range(workers):
        tasks.put(None)

    def worker():
        while (index := tasks.get()) is not None:
            function, *values = jobs[index]
            try:
                function(*values)
            except BaseException as exc:  # noqa: BLE001 - reported to the parent
                failures.put(repr(exc)[:500])
                print(json.dumps({'job_failed': [str(v)[:40] for v in values[:1]], 'error': repr(exc)[:500]}), flush=True)
                traceback.print_exc()
        sys.stdout.flush()

    processes = [context.Process(target=worker) for _ in range(workers)]
    for process in processes:
        process.start()
    for process in processes:
        process.join()
    errors = []
    while True:
        try:
            errors.append(failures.get(timeout=1))
        except queue.Empty:
            break
    crashed = [process.exitcode for process in processes if process.exitcode]
    if errors or crashed:
        first = errors[0] if errors else f'worker exited with {crashed[0]}'
        raise ValueError(f'{len(errors) or len(crashed)} job(s) failed; first: {first}')


if __name__ == '__main__':
    raise SystemExit(main())
