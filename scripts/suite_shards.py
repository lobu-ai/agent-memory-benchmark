#!/usr/bin/env python3
"""Split a pinned suite into shards so one system's run can be spread across processes.

Shard i of n holds every n-th scenario starting at i, so each shard gets a similar
mix of categories. The bytes are a pure function of the suite, which lets
scripts/regrade-sol.py rebuild every shard, match each shard report's suite digest,
and merge the shards back into one complete answer set.
"""

import argparse
import json
from pathlib import Path

MAX_SHARDS = 16


def shard_scenarios(suite, index, count):
    if not 2 <= count <= MAX_SHARDS or not 0 <= index < count:
        raise ValueError(f"Invalid shard {index + 1} of {count}")
    return suite["scenarios"][index::count]


def shard_bytes(suite, index, count):
    return (json.dumps(dict(suite, scenarios=shard_scenarios(suite, index, count)), indent=2, ensure_ascii=False) + "\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", type=Path)
    parser.add_argument("count", type=int)
    parser.add_argument("out_dir", type=Path)
    args = parser.parse_args()
    suite = json.loads(args.suite.read_bytes())
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stem = args.suite.name.removesuffix(".json")
    for index in range(args.count):
        path = args.out_dir / f"{stem}.shard-{index + 1}-of-{args.count}.json"
        path.write_bytes(shard_bytes(suite, index, args.count))
        print(path)


if __name__ == "__main__":
    main()
