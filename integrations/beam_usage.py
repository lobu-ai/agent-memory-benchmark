"""Token use of every model call a BEAM run makes: one JSON line per call in usage.jsonl.

Each record names the call's kind (answer, judge, extract; "other" if a call site
set none), its transport and model, its conversation, its question (answers and
judges) or window (fact extraction), and the tokens the transport reported:

- openrouter: the `usage` object of each completed chat-completions response.
  past.dev's llm.py already asks for it (`usage: {include: true}`) and drops it;
  watch_openrouter reads it by wrapping that module's `_post_once` in memory, so
  the upstream file and its recorded digest stay unchanged. A request that
  fails with an HTTP error carries no usage and is not recorded.
- codex: the `turn.completed` event of `codex exec --json` (codex-cli 0.171.0:
  input_tokens, cached_input_tokens, cache_write_input_tokens, output_tokens,
  reasoning_output_tokens). Every exec is recorded; one that ended without a
  completed turn (a failure or a timeout) is recorded with its usage missing.

Both transports count OpenAI's way: inputTokens includes the cached and
cache-write tokens, and outputTokens includes the reasoning tokens. OpenRouter
also reports what it charged for the call (reportedCostUsd).

A resumed run appends to the same file; each record carries its invocation's
`attempt`. totals() counts a call once: a conversation's answer and judge calls
count from the attempt that wrote its scored rows, and an extraction window's
call from the last attempt that asked it (an earlier one whose reply was lost
before the facts ledger kept it was replaced). The rest are reported apart as
discarded, never added to the per-kind totals.
"""
from __future__ import annotations

import contextvars
import json
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

TOKENS = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens", "reasoningTokens")
SCORING = ("answer", "judge")  # a conversation's rows are written, and resumed, together

_call: contextvars.ContextVar[dict | None] = contextvars.ContextVar("beam_model_call", default=None)
_log: UsageLog | None = None  # the run's usage.jsonl; without one, nothing is recorded


class UsageLog:
    def __init__(self, path: Path):
        self.path = path
        self.attempt = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}-{uuid.uuid4().hex[:8]}"
        self._lock = threading.Lock()

    def write(self, record: dict) -> None:
        line = json.dumps({"attempt": self.attempt, **record}) + "\n"
        with self._lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(line)


def open_log(path: Path) -> UsageLog:
    global _log
    _log = UsageLog(path)
    return _log


def calling(kind: str, conversation_id: str, question_id: str | None = None, window: int | None = None) -> None:
    """Attribute the model calls that follow in this task (each question and conversation runs in its own)."""
    _call.set({"kind": kind, "conversationId": conversation_id, "questionId": question_id, "window": window})


def record(transport: str, model: str, tokens: dict | None) -> None:
    if _log is None:
        return
    call = _call.get() or {"kind": "other", "conversationId": None, "questionId": None, "window": None}
    tokens = tokens or {}
    missing = tokens.get("inputTokens") is None or tokens.get("outputTokens") is None
    _log.write({**call, "transport": transport, "model": model,
                **{field: tokens.get(field) for field in TOKENS},
                "reportedCostUsd": tokens.get("reportedCostUsd"), "usageMissing": missing})


def codex_tokens(usage: dict | None) -> dict | None:
    if not isinstance(usage, dict):
        return None
    return {"inputTokens": usage.get("input_tokens"), "cachedInputTokens": usage.get("cached_input_tokens"),
            "cacheWriteInputTokens": usage.get("cache_write_input_tokens"),
            "outputTokens": usage.get("output_tokens"), "reasoningTokens": usage.get("reasoning_output_tokens")}


def openrouter_tokens(usage: dict | None) -> dict | None:
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens_details") or {}
    completion = usage.get("completion_tokens_details") or {}
    return {"inputTokens": usage.get("prompt_tokens"), "cachedInputTokens": prompt.get("cached_tokens"),
            "cacheWriteInputTokens": prompt.get("cache_write_tokens"),
            "outputTokens": usage.get("completion_tokens"), "reasoningTokens": completion.get("reasoning_tokens"),
            "reportedCostUsd": usage.get("cost")}


def watch_openrouter(llm) -> None:
    """Record every completed request upstream llm.py sends; its calls look _post_once up at call time."""
    post_once = llm._post_once
    if getattr(post_once, "records_usage", False):
        return

    async def recorded(payload: dict) -> dict:
        data = await post_once(payload)
        record("openrouter", data.get("model") or payload.get("model"), openrouter_tokens(data.get("usage")))
        return data

    recorded.records_usage = True
    llm._post_once = recorded


def tally(records: list[dict]) -> dict:
    reported = [r for r in records if not r["usageMissing"]]
    costs = [r["reportedCostUsd"] for r in reported if r.get("reportedCostUsd") is not None]
    return {"calls": len(records), "usageMissing": len(records) - len(reported),
            "transports": sorted({r["transport"] for r in records}), "models": sorted({r["model"] for r in records}),
            **{field: sum(r.get(field) or 0 for r in reported) for field in TOKENS},
            "maxInputTokens": max((r["inputTokens"] for r in reported), default=0),
            "reportedCostUsd": round(sum(costs), 6) if costs else None}


def totals(path: Path, conversations: set[str], scored: set[str]) -> dict | None:
    """Per-kind totals of the calls behind this run's kept output, for the conversations in its slice."""
    if not path.exists():
        return None
    records = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    records = [r for r in records if r["conversationId"] is None or r["conversationId"] in conversations]

    def output(r: dict) -> tuple:
        if r["kind"] in SCORING:
            return r["conversationId"], "rows"
        return r["conversationId"], r["kind"], r["window"], r["questionId"]

    latest = {output(r): r["attempt"] for r in records}  # lines are in call order, attempts one after another
    kept, discarded = defaultdict(list), []
    for r in records:
        used = latest[output(r)] == r["attempt"] and (r["kind"] not in SCORING or r["conversationId"] in scored)
        (kept[r["kind"]] if used else discarded).append(r)
    recorded = {r["conversationId"] for kind in SCORING for r in kept.get(kind, [])}
    return {"file": path.name, "attempts": len({r["attempt"] for r in records}),
            "scoredConversations": len(scored), "scoredConversationsWithUsage": len(scored & recorded),
            "byKind": {kind: tally(rows) for kind, rows in sorted(kept.items())}, "discarded": tally(discarded)}
