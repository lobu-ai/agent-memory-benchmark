#!/usr/bin/env python3
"""Select published text questions while retaining their complete small haystack.

Input is the unmodified official Hugging Face download. No gold is written into
the trajectory file or the memory configuration. Selection never uses answers
or load-bearing history labels.
"""
import argparse
import hashlib
import json
from pathlib import Path


def prepare(data, output, count=5, domain='web', all_text=False):
    questions = [json.loads(line) for line in (data / 'questions.jsonl').read_text().splitlines()]
    if all_text:
        # Every published text-only question of the domain, LLM-graded included.
        # Image questions need a vision reader and are excluded, never stripped.
        questions = sorted([q for q in questions if q['domain'] == domain and not q.get('image')], key=lambda q: q['id'])
        count = len(questions)
    else:
        questions = sorted([q for q in questions if q['domain'] == domain and not q.get('image')
            and not q['eval_function'].startswith('llm')], key=lambda q: q['id'])[:count]
    if len(questions) != count or count < 1:
        raise ValueError('Not enough eligible published questions')
    mapping = json.loads((data / 'haystacks/lme_v2_small.json').read_text())
    selected = {q['id']: mapping[q['id']] for q in questions}
    ids = set(selected[questions[0]['id']])
    if not all(set(v) == ids for v in selected.values()):
        raise ValueError('Choose a subset with a shared haystack')
    output.mkdir(parents=True, exist_ok=False)
    found, states = set(), 0
    with (output / 'trajectories.jsonl').open('w') as stream, (data / 'trajectories.jsonl').open() as source:
        for line in source:
            trajectory = json.loads(line)
            if trajectory['id'] in ids:
                if trajectory['id'] in found:
                    raise ValueError('Duplicate source trajectory')
                stream.write(line)
                found.add(trajectory['id'])
                states += len(trajectory['states'])
    if found != ids:
        raise ValueError('Published haystack histories are incomplete')
    (output / 'questions.json').write_text(json.dumps(questions))
    (output / 'haystack.json').write_text(json.dumps(selected))
    manifest = {'dataset': 'https://huggingface.co/datasets/xiaowu0162/longmemeval-v2',
        'selection': ('all text-only questions of the domain (image questions excluded); complete small haystack' if all_text
                      else 'first lexicographically sorted text-only deterministic-grader questions; complete small haystacks'),
        'excluded_image_questions': sum(1 for line in (data / 'questions.jsonl').read_text().splitlines()
                                        if (q := json.loads(line))['domain'] == domain and q.get('image')) if all_text else None,
        'domain': domain, 'question_ids': [q['id'] for q in questions], 'trajectories': len(ids), 'states': states,
        'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in output.iterdir()}}
    metadata = data / '.cache/huggingface/download/trajectories.jsonl.metadata'
    if metadata.exists():
        manifest['source_revision_metadata'] = metadata.read_text()
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--count', type=int, default=5)
    parser.add_argument('--domain', default='web', choices=['web', 'enterprise'])
    parser.add_argument('--all-text', action='store_true', help='Select every text-only question in the domain')
    args = parser.parse_args()
    print(json.dumps(prepare(args.data, args.output, args.count, args.domain, args.all_text)))
