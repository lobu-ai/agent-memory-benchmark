"""Collect BEAM runs into one per-question JSON for a published report.

    python -I scripts/summarize-beam.py docs/beam-100k.json --reference pastdev \
        --pair agent:subscription \
        pastdev=../upstream/pastdev-benchmarks/beam/results/100k lobu=results/beam-lobu-100k-past \
        subscription=results/beam-lobu-100k-past-codex agent=results/beam-agent-100k-codex

Each NAME=DIR is a directory holding results.jsonl (and, for this harness's runs,
summary.json). Every arm is paired with the reference by questionId, and each
--pair ARM:OTHER adds one more pairing: the mean difference, wins and losses,
and a two-sided Wilcoxon signed-rank p-value over the per-question score
differences, as scripts/compare-beam.py reports them. An arm that scored fewer
conversations than the reference is marked partial, with the conversations it
scored.

An arm whose summary.json has token use (summary["usage"], written by
integrations/beam_usage) is priced per call kind at the list prices of
PRICE_SNAPSHOT, the snapshot docs/dolphinbench-agent-runs.md prices with. An arm
run before the runner recorded token use is "not recorded", never estimated.
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

from scipy.stats import wilcoxon

# mem0ai/dolphinbench's price snapshot of 2026-06-10, gpt-5.6-luna, under the field names
# integrations/dolphinbench-agent-runs/token_cost.py reads; the snapshot cites
# https://developers.openai.com/api/docs/models/gpt-5.6-luna for these rates.
PRICE_SNAPSHOT = {
    "source": "https://github.com/mem0ai/dolphinbench/blob/81cb6f8405b40a9e76089cef650806a80af06ea2"
              "/pricing/latest.json",
    "snapshotDate": "2026-06-10", "model": "gpt-5.6-luna",
    "input_cost_per_token": 2e-07, "cache_read_input_token_cost": 2e-08,
    "cache_creation_input_token_cost": 2.5e-07, "output_cost_per_token": 1.2e-06,
}
BASE_RATE_MAX_INPUT = 272_000  # longer prompts have their own, higher rates in the snapshot

FINGERPRINT = ("memorySystem", "lobuVersion", "lobuBuild", "datasetRevision", "answerModel", "judgeModel", "reasoningEffort",
               "extractionModel", "recall", "facts", "claims", "upstream", "prompts", "scopeTag",
               "harnessVersion", "failedQuestions", "failedVerdicts", "finishedAt")


def load(directory: Path) -> dict:
    rows = (json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines() if line.strip())
    return {row["questionId"]: row for row in rows}


def fingerprint(summary: dict) -> dict:
    kept = {key: summary[key] for key in FINGERPRINT if key in summary}
    for written in ("facts", "claims"):  # per-conversation counts cover only the invocation that wrote them
        if kept.get(written):
            kept[written] = {key: value for key, value in kept[written].items() if key != "perConversation"}
    return kept


def conversation_ids(rows: list[dict]) -> list[str]:
    return sorted({row["conversationId"] for row in rows}, key=lambda cid: (len(cid), cid))


def means(rows: list[dict]) -> dict:
    by_category = defaultdict(list)
    for row in rows:
        by_category[row["category"]].append(row["score"])
    return {"questions": len(rows), "mean": round(sum(r["score"] for r in rows) / len(rows), 4),
            "failed": sum(1 for r in rows if r.get("error")),
            "categories": {c: round(sum(s) / len(s), 4) for c, s in sorted(by_category.items())}}


def list_price(tokens: dict) -> float:
    """Cached and cache-write tokens are part of the input tokens, and reasoning tokens of the output."""
    uncached = tokens["inputTokens"] - tokens["cachedInputTokens"] - tokens["cacheWriteInputTokens"]
    return (uncached * PRICE_SNAPSHOT["input_cost_per_token"]
            + tokens["cachedInputTokens"] * PRICE_SNAPSHOT["cache_read_input_token_cost"]
            + tokens["cacheWriteInputTokens"] * PRICE_SNAPSHOT["cache_creation_input_token_cost"]
            + tokens["outputTokens"] * PRICE_SNAPSHOT["output_cost_per_token"])


def cost(name: str, usage: dict | None) -> dict:
    if not usage:
        return {"recorded": False}
    by_kind = {}
    for kind, tokens in [*usage["byKind"].items(), ("discarded", usage["discarded"])]:
        models = {model.removeprefix("openai/") for model in tokens["models"]}
        if models - {PRICE_SNAPSHOT["model"]}:
            raise SystemExit(f"{name}: {kind} calls used {sorted(models)}, which the price snapshot does not cover")
        if tokens["maxInputTokens"] > BASE_RATE_MAX_INPUT:
            raise SystemExit(f"{name}: a {kind} call had {tokens['maxInputTokens']} input tokens, above the base rate")
        by_kind[kind] = {**{key: value for key, value in tokens.items() if key != "maxInputTokens"},
                         "listPriceUsd": round(list_price(tokens), 4)}
    discarded = by_kind.pop("discarded")
    complete = usage["scoredConversationsWithUsage"] == usage["scoredConversations"]
    return {"recorded": True if complete else "partial",
            "scoredConversations": usage["scoredConversations"],
            "scoredConversationsWithUsage": usage["scoredConversationsWithUsage"],
            "byKind": by_kind, "listPriceUsd": round(sum(k["listPriceUsd"] for k in by_kind.values()), 4),
            "usageMissing": sum(k["usageMissing"] for k in by_kind.values()), "discarded": discarded}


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
    report = {"reference": reference_name, "prices": PRICE_SNAPSHOT, "arms": {}, "pairs": [],
              "cases": defaultdict(dict)}
    every_conversation = set(conversation_ids(list(reference.values())))
    for name, path in arms.items():
        summary_file = Path(path) / "summary.json"
        summary = json.loads(summary_file.read_text()) if summary_file.exists() else {}
        scored = conversation_ids(list(runs[name].values()))
        report["arms"][name] = {
            "fingerprint": fingerprint(summary),
            # An arm that scored fewer conversations than the reference covers only part of the tier.
            "partial": set(scored) != every_conversation, "conversations": scored,
            **means(list(runs[name].values())),
            **({} if name == reference_name else {"pairedWithReference": paired(runs[name], reference)}),
            "cost": cost(name, summary.get("usage")),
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
        spent = arm["cost"]
        if not spent["recorded"]:
            print(f"{'':<28} token use not recorded")
            continue
        for kind, tokens in spent["byKind"].items():
            print(f"{'':<28} {kind}: {tokens['calls']} calls, {tokens['inputTokens']:,} input "
                  f"({tokens['cachedInputTokens']:,} cached), {tokens['outputTokens']:,} output, "
                  f"${tokens['listPriceUsd']:.2f} at list prices")
        partial = "" if spent["recorded"] is True else (
            f", PARTIAL: {spent['scoredConversationsWithUsage']} of {spent['scoredConversations']} conversations")
        print(f"{'':<28} ${spent['listPriceUsd']:.2f} at list prices, {spent['usageMissing']} calls without usage, "
              f"{spent['discarded']['calls']} discarded (${spent['discarded']['listPriceUsd']:.2f}){partial}")
    for pair in report["pairs"]:
        print(f"{pair['arm']} vs {pair['against']}: {pair['difference']:+.2%} "
              f"(p = {pair['wilcoxonP']:.2g}, {pair['wins']} wins, {pair['losses']} losses)")


if __name__ == "__main__":
    main()
