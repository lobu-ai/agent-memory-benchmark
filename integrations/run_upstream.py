"""Launch pinned upstream entrypoints without modifying their checkouts."""
import argparse
import runpy
import sys
from pathlib import Path

PINS = {'dolphinbench': '81cb6f8405b40a9e76089cef650806a80af06ea2',
        'longmemeval-v2': '2cc8c540bdb87fe6761629b585e727e1c4704520'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('benchmark', choices=PINS)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--allow-unpinned', action='store_true')
    parser.add_argument('--opencode-reader', help='V2 only: explicit custom text-only reader model')
    parser.add_argument('--opencode-judge', help='V2 only: declared noncanonical substitute evaluator model for LLM-graded questions')
    args, remaining = parser.parse_known_args()
    if remaining[:1] == ['--']:
        remaining = remaining[1:]
    import subprocess
    root = args.upstream.resolve()
    revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=no'], text=True).strip()
    if not args.allow_unpinned and (revision != PINS[args.benchmark] or dirty):
        parser.error('Upstream differs from tested revision; use the pinned clean checkout or explicitly --allow-unpinned')
    sys.path.insert(0, str(root))
    if args.benchmark == 'longmemeval-v2':
        import integrations.longmemeval_v2  # registers backend before upstream loads config
        import integrations.v2_lobu_ontology
        module = 'evaluation.harness'
    else:
        module = 'harness.runner'
    if args.opencode_reader:
        if args.benchmark != 'longmemeval-v2':
            parser.error('--opencode-reader is V2 only; DolphinBench requires a complete action-agent recorder')
        if '--output-dir' not in remaining:
            parser.error('--output-dir required with custom reader')
        from integrations.v2_opencode import install
        from evaluation import harness
        output_dir = remaining[remaining.index('--output-dir') + 1]
        install(harness, args.opencode_reader, output_dir)
        judge_flags = []
        if args.opencode_judge:
            from evaluation import qa_eval_metrics
            from integrations.opencode_judge import install_v2
            install_v2(qa_eval_metrics, args.opencode_judge, Path(output_dir) / 'substitute-judge')
            # The base URL only satisfies upstream's credential check; the
            # transport is replaced, so no request is sent to it.
            judge_flags = ['--evaluator-model', args.opencode_judge, '--evaluator-base-url', 'opencode-substitute://judge']
        # Last value wins if caller supplied the canonical model flag.
        sys.argv = [module, *remaining, '--model', args.opencode_reader, *judge_flags]
        harness.main()
    else:
        sys.argv = [module, *remaining]
        runpy.run_module(module, run_name='__main__')


if __name__ == '__main__':
    main()
