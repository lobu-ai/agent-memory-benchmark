"""Replay saved retrievals through the normal benchmark adapter protocol."""

import json
import sys
from pathlib import Path

from _bench_protocol import serve


def main():
    retrievals = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    def retrieve(payload):
        key = f"{payload['scenarioId']}::{payload['questionId']}"
        return retrievals[key]

    def noop(_payload):
        return None

    return serve(dict(reset=noop, setup=noop, ingest=noop, retrieve=retrieve, version=noop))


if __name__ == "__main__":
    raise SystemExit(main())
