"""Prepare a shared LongMemEval slice from four existing top-eight captures."""

import argparse
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PRODUCTS = {
    "lobu": "Lobu",
    "hindsight": "Hindsight",
    "letta": "Letta",
    "supermemory": "Supermemory",
}
SUITE_ID = "longmemeval-oracle-shared-replay-15"
SUITE_DESCRIPTION = "LongMemEval oracle questions with saved top-eight retrievals for all four products."


def clean_retrieval(retrieval):
    if not 1 <= len(retrieval["items"]) <= 8 or retrieval.get("contextPrefix"):
        raise ValueError("Expected one to eight saved items without a context prefix")

    items = []
    for raw in retrieval["items"]:
        item = {key: raw[key] for key in ("id", "text", "score", "sourceType") if key in raw}
        date = (raw.get("metadata") or {}).get("session_date")
        if date:
            item["metadata"] = {"session_date": date}
        items.append(item)
    return {"items": items, "latencyMs": retrieval["latencyMs"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    caches = {
        product: json.loads(
            (args.cache_dir / f"longmemeval-oracle-50__{product}__t0__k8.json").read_bytes()
        )["retrievals"]
        for product in PRODUCTS
    }
    shared = set.intersection(*(set(cache) for cache in caches.values()))
    suite = json.loads((ROOT / "suites/longmemeval-oracle.50.json").read_bytes())
    suite.update(id=SUITE_ID, description=SUITE_DESCRIPTION)

    for scenario in suite["scenarios"]:
        scenario["questions"] = [
            q for q in scenario["questions"] if f"{scenario['id']}::{q['id']}" in shared
        ]
    suite["scenarios"] = [scenario for scenario in suite["scenarios"] if scenario["questions"]]
    if sum(len(s["questions"]) for s in suite["scenarios"]) != 15 or len(shared) != 15:
        raise ValueError("These captures do not reproduce the published 15-question slice")

    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    suite_path = output / "replay-suite.json"
    suite_path.write_text(json.dumps(suite), encoding="utf-8")
    config = {
        "suitePath": str(suite_path),
        "outputDir": str(output / "reports"),
        "trials": 1,
        "topK": 8,
        "answerMatch": "normalized-exact",
        "answerer": json.loads((ROOT / "configs/answerers/deepseek-v4.1-flash.json").read_bytes()),
        "systems": [],
    }
    print(f"suite {hashlib.sha256(suite_path.read_bytes()).hexdigest()}")
    for product, label in PRODUCTS.items():
        path = output / f"replay-{product}.json"
        saved = {key: clean_retrieval(caches[product][key]) for key in sorted(shared)}
        path.write_text(json.dumps(saved, separators=(",", ":")), encoding="utf-8")
        config["systems"].append({
            "id": product,
            "label": label,
            "type": "command",
            "mode": "saved retrievals",
            "argv": ["python3", str(ROOT / "adapters/replay_adapter.py"), str(path)],
        })
        print(f"{product} {len(caches[product])} {hashlib.sha256(path.read_bytes()).hexdigest()}")

    (output / "replay-config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
