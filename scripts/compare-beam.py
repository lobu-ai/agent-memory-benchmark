"""Compare a Lobu BEAM run with past.dev's published per-question results.

    python -I scripts/compare-beam.py results/beam-lobu-100k \
        ../upstream/pastdev-benchmarks/beam/results/100k

Pairs questions by questionId, so both sides are scored on the same set, and
reports each category's mean, the paired difference, and a two-sided Wilcoxon
signed-rank p-value over the per-question score differences.
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

from scipy.stats import wilcoxon


def load(directory: str) -> dict:
    path = Path(directory) / "results.jsonl"
    return {row["questionId"]: row for row in map(json.loads, path.read_text().splitlines()) if row}


def main() -> None:
    lobu, past = load(sys.argv[1]), load(sys.argv[2])
    shared = sorted(set(lobu) & set(past))
    print(f"questions: lobu {len(lobu)}, past.dev {len(past)}, paired {len(shared)}")
    by_category = defaultdict(list)
    for qid in shared:
        by_category[lobu[qid]["category"]].append((lobu[qid]["score"], past[qid]["score"]))

    print(f"\n{'category':<26} {'n':>4} {'lobu':>7} {'past':>7} {'diff':>7}  lobu>past  past>lobu")
    for category, pairs in sorted(by_category.items()):
        a = sum(x for x, _ in pairs) / len(pairs)
        b = sum(y for _, y in pairs) / len(pairs)
        wins = sum(1 for x, y in pairs if x > y)
        losses = sum(1 for x, y in pairs if y > x)
        print(f"{category:<26} {len(pairs):>4} {a:>7.2%} {b:>7.2%} {a - b:>+7.2%}  {wins:>9}  {losses:>9}")

    pairs = [(lobu[q]["score"], past[q]["score"]) for q in shared]
    a = sum(x for x, _ in pairs) / len(pairs)
    b = sum(y for _, y in pairs) / len(pairs)
    diffs = [x - y for x, y in pairs if x != y]
    p = wilcoxon(diffs).pvalue if diffs else 1.0
    print(f"\n{'overall (micro)':<26} {len(pairs):>4} {a:>7.2%} {b:>7.2%} {a - b:>+7.2%}  "
          f"{sum(1 for x, y in pairs if x > y):>9}  {sum(1 for x, y in pairs if y > x):>9}")
    print(f"Wilcoxon signed-rank (two-sided) over {len(diffs)} differing questions: p = {p:.4g}")
    failed = sum(1 for q in shared if lobu[q].get("error"))
    print(f"lobu questions failed (scored 0): {failed}")


if __name__ == "__main__":
    main()
