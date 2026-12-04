#!/usr/bin/env python3
"""Re-judge recorded judge prompts with another model and report agreement.

Reads the substitute-judge ledgers written during grading (prompts are kept
there), asks a second judge the identical prompts, and compares verdicts per
check. Verdicts already recorded for other models on the same prompt (for
example earlier DeepSeek V4 Pro calls) are compared too, without new calls.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def verdicts(text):
    """Normalize a judge reply to {check_id or '*': passed}."""
    text = text.strip()
    if text.startswith('```'):
        text = '\n'.join(line for line in text.splitlines() if not line.startswith('```'))
    value = json.loads(text)
    if isinstance(value.get('results'), list):
        return {row['check_id']: bool(row['passed']) for row in value['results']}
    if 'passed' in value:
        return {'*': bool(value['passed'])}
    if 'label' in value:  # LongMemEval-V2 abstention judge
        return {'*': int(value['label']) == 1}
    raise ValueError('Unrecognized judge reply')


class CodexJudge:
    """Second judge through the Codex CLI: read-only sandbox, ephemeral session, empty working directory."""

    def __init__(self, output):
        self.output = output
        self.output.mkdir(parents=True, exist_ok=True)
        self.ledger = self.output / 'codex-calls.jsonl'

    def ask(self, system_prompt, user_prompt, parse):
        import hashlib
        import subprocess
        import tempfile
        prompt = ('You are acting as a benchmark grader. Follow these grader instructions exactly and reply with '
                  f'the JSON verdict only.\n\n<grader_instructions>\n{system_prompt}\n</grader_instructions>\n\n{user_prompt}')
        sha = hashlib.sha256(prompt.encode()).hexdigest()
        if self.ledger.exists():
            for line in self.ledger.read_text().splitlines():
                row = json.loads(line)
                if row['promptSha256'] == sha:
                    return parse(row['text']), row['text'], None, None
        with tempfile.TemporaryDirectory(prefix='codex-judge-') as cwd:
            answer = Path(cwd) / 'answer.txt'
            subprocess.run(['codex', 'exec', '--ephemeral', '--skip-git-repo-check', '-s', 'read-only', '-C', cwd,
                            '-o', str(answer), '-'], input=prompt, text=True, capture_output=True, timeout=300, check=True)
            text = answer.read_text().strip()
        with self.ledger.open('a') as stream:
            stream.write(json.dumps({'promptSha256': sha, 'model': 'codex', 'text': text}) + '\n')
        return parse(text), text, None, None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ledgers', nargs='+', type=Path, help='judge-calls.jsonl files')
    parser.add_argument('--primary', required=True, help='Model whose verdicts were used for grading')
    parser.add_argument('--second', help='Model to ask again (omit to compare only recorded verdicts)')
    parser.add_argument('--output', type=Path, required=True, help='Directory for the second judge ledger and report')
    parser.add_argument('--sample', type=int, help='Compare only a seeded random sample of N prompts')
    parser.add_argument('--seed', type=int, default=0)
    args = parser.parse_args()
    rows = [json.loads(line) for ledger in args.ledgers for line in ledger.read_text().splitlines()]
    rows = [r for r in rows if r.get('status') == 'ok' and 'system' in r]
    by_prompt = {}
    for row in rows:
        by_prompt.setdefault(row['promptSha256'], {})[row['model']] = row
    if args.sample:
        import random
        keys = sorted(sha for sha, models in by_prompt.items() if args.primary in models)
        keep = set(random.Random(args.seed).sample(keys, min(args.sample, len(keys))))
        by_prompt = {sha: models for sha, models in by_prompt.items() if sha in keep}
    judge = None
    if args.second == 'codex':
        judge = CodexJudge(args.output / 'second-judge')
    elif args.second:
        from integrations.opencode_judge import Judge
        judge = Judge(args.second, args.output / 'second-judge')
    pairs = Counter()
    disagreements = []
    for sha, models in by_prompt.items():
        primary = models.get(args.primary)
        if primary is None:
            continue
        try:
            base = verdicts(primary['text'])
        except (ValueError, KeyError, TypeError):
            continue
        others = {model: row['text'] for model, row in models.items() if model != args.primary}
        if judge and args.second not in others:
            _, text, _, _ = judge.ask(primary['system'], primary['user'], lambda value: value)
            others[args.second] = text
        for model, text in others.items():
            try:
                other = verdicts(text)
            except (ValueError, KeyError, TypeError):
                pairs[(model, 'unparseable')] += 1
                continue
            for check, passed in base.items():
                if check not in other:
                    pairs[(model, 'missing')] += 1
                    continue
                same = other[check] == passed
                pairs[(model, 'agree' if same else 'disagree')] += 1
                if not same:
                    disagreements.append({'prompt': sha, 'check': check, args.primary: passed, model: other[check]})
    report = {'primary': args.primary, 'prompts': len(by_prompt),
              'comparisons': {model: {k: pairs[(model, k)] for k in ('agree', 'disagree', 'missing', 'unparseable')}
                              for model in sorted({m for m, _ in pairs})},
              'disagreements': disagreements}
    for model, counts in report['comparisons'].items():
        total = counts['agree'] + counts['disagree']
        counts['agreement'] = round(counts['agree'] / total, 4) if total else None
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'judge-agreement.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({k: v for k, v in report.items() if k != 'disagreements'}, indent=2))


if __name__ == '__main__':
    main()
