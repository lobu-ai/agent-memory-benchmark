"""Collect BEAM runs into one per-question JSON for a published report.

    python -I scripts/summarize-beam.py docs/beam-100k.json --reference pastdev \
        --pair agent:subscription \
        pastdev=../upstream/pastdev-benchmarks/beam/results/100k lobu=results/beam-lobu-100k-past \
        subscription=results/beam-lobu-100k-past-codex agent=results/beam-agent-100k-codex

Each NAME=DIR is a directory holding results.jsonl (and, for this harness's runs,
summary.json). Every arm is paired with the reference by questionId, and each
--pair ARM:OTHER adds one more pairing: the mean difference, wins and losses,
and a two-sided Wilcoxon signed-rank p-value over the per-question score
differences, as scripts/compare-beam.py reports them.
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

from scipy.stats import wilcoxon

FINGERPRINT = ("memorySystem", "lobuVersion", "datasetRevision", "answerModel", "judgeModel", "reasoningEffort",
               "extractionModel", "recall", "facts", "upstream", "prompts", "scopeTag",
               "harnessVersion", "failedQuestions", "failedVerdicts", "finishedAt")


def load(directory: Path) -> dict:
    rows = (json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines() if line.strip())
    return {row["questionId"]: row for row in rows}


def fingerprint(summary: dict) -> dict:
    kept = {key: summary[key] for key in FINGERPRINT if key in summary}
    if kept.get("facts"):  # per-conversation counts cover only the invocation that wrote them; the run log has all
        kept["facts"] = {key: value for key, value in kept["facts"].items() if key != "perConversation"}
    return kept


def means(rows: list[dict]) -> dict:
    by_category = defaultdict(list)
    for row in rows:
        by_category[row["category"]].append(row["score"])
    return {"questions": len(rows), "mean": round(sum(r["score"] for r in rows) / len(rows), 4),
            "failed": sum(1 for r in rows if r.get("error")),
            "categories": {c: round(sum(s) / len(s), 4) for c, s in sorted(by_category.items())}}


def paired(arm: dict, reference: dict) -> dict:
    shared = sorted(set(arm) & set(reference))
    diffs = [arm[q]["score"] - reference[q]["score"] for q in shared]
    nonzero = [d for d in diffs if d]
    return {"questions": len(shared), "difference": round(sum(diffs) / len(shared), 4),
            "wins": sum(1 for d in diffs if d > 0), "losses": sum(1 for d in diffs if d < 0),
            "wilcoxonP": float(wilcoxon(nonzero).pvalue) if nonzero else 1.0}


def main() -> None:
    out, args = Path(sys.argv[1]), sys.argv[2:]
    if len(args) < 3 or args[0] != "--reference":
        raise SystemExit(__doc__)
    reference_name, args = args[1], args[2:]
    pairs = []
    while args and args[0] == "--pair":
        pairs.append(tuple(args[1].split(":", 1)))
        args = args[2:]
    arms = dict(arg.split("=", 1) for arg in args)
    for name in [reference_name, *(name for pair in pairs for name in pair)]:
        if name not in arms:
            raise SystemExit(f"{name} is not one of the arms")
    runs = {name: load(Path(path)) for name, path in arms.items()}
    reference = runs[reference_name]
    report = {"reference": reference_name, "arms": {}, "pairs": [], "cases": defaultdict(dict)}
    for name, path in arms.items():
        summary_file = Path(path) / "summary.json"
        summary = json.loads(summary_file.read_text()) if summary_file.exists() else {}
        report["arms"][name] = {
            "fingerprint": fingerprint(summary),
            **means(list(runs[name].values())),
            **({} if name == reference_name else {"pairedWithReference": paired(runs[name], reference)}),
        }
        for qid, row in runs[name].items():
            report["cases"][qid]["category"] = row["category"]
            report["cases"][qid][name] = row["score"]
    report["pairs"] = [{"arm": arm, "against": other, **paired(runs[arm], runs[other])} for arm, other in pairs]
    report["cases"] = dict(sorted(report["cases"].items()))
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
    for name, arm in report["arms"].items():
        pair = arm.get("pairedWithReference")
        tail = f"  {pair['difference']:+.2%} (p = {pair['wilcoxonP']:.2g}, {pair['questions']} paired)" if pair else ""
        print(f"{name:<28} {arm['mean']:.2%} over {arm['questions']}{tail}")
    for pair in report["pairs"]:
        print(f"{pair['arm']} vs {pair['against']}: {pair['difference']:+.2%} "
              f"(p = {pair['wilcoxonP']:.2g}, {pair['wins']} wins, {pair['losses']} losses)")


if __name__ == "__main__":
    main()
