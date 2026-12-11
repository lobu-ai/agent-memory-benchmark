"""Fact memories for BEAM: short typed memories written next to a conversation's turns.

A writer reads one conversation's turns in order, a window at a time, and asks the
extraction model (the run's --extract-llm transport: gpt-5.6-luna, reasoning off) for the durable
memories in that window. Each memory is one public save_memory into the
conversation's scope, next to the turns:

- semantic_type is its Lobu kind (fact, event, preference, decision, guidance);
- occurred_at is its source turn's time, and parent_event_id links that turn;
- supersedes_event_id retires a memory only when the user explicitly changed it,
  so conflicting statements both stay recallable for contradiction questions.

Lobu's own ranking then returns memories and turns together. Windows run in order
because a window sees the memories still current before it. A ledger per
conversation records each window's model reply before any save and each window's
saves after, so a cut-off run resumes by replaying the same reply: the idempotent
saves return the events already written instead of new ones.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from integrations import beam_usage
from integrations.beam_time import stored_iso

KINDS = ("fact", "event", "preference", "decision", "guidance")
WINDOW_TOKENS = 6_000
WINDOW_TURNS = 16
CONTEXT_MEMORIES = 300  # current memories shown to a window besides every guidance memory

SCHEMA = {
    "properties": {
        "memories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "text": {"type": "string"},
                    "turn": {"type": "string"},
                    "replaces": {"type": ["string", "null"]},
                },
                "required": ["kind", "text", "turn", "replaces"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["memories"],
}

PROMPT = """You keep the long-term memory of an AI assistant that talks with {user}. Read the new conversation turns and write down every memory worth keeping, so the assistant can later answer questions about this conversation without rereading it.

Write each memory as one short, self-contained sentence of at most 40 words. Name its subject and keep the exact details: names, numbers, versions, amounts, dates, and file, tool, library and product names. Write dates as absolute dates; every turn shows its date. Keep unrelated details in separate memories.

Kinds:
- fact: something true about {user}, their work, projects, people or possessions, including what {user} says they have or have not done. Concrete advice, solutions or steps the assistant gave are facts too: write "The assistant recommended ...".
- event: something that happened or is scheduled, with its date.
- preference: what {user} likes, dislikes or prefers.
- decision: a choice {user} made, such as a tool, plan or approach.
- guidance: a standing instruction from {user} about how the assistant should respond from now on (format, style, what to include or avoid).

Keep every statement {user} makes about themselves, even when it conflicts with an existing memory: conflicting statements are both worth remembering. Set "replaces" to an existing memory's id only when {user} explicitly says that earlier value changed, for example a moved deadline or an upgraded version; then also say in the new memory what it was before. Otherwise set "replaces" to null.

Set "turn" to the id of the turn the memory comes from. Write no memories for greetings or small talk.

Existing memories:
{memories}

New turns:
{turns}"""


def windows(messages, encoding) -> list[list]:
    """Consecutive turns, cut at WINDOW_TURNS turns or about WINDOW_TOKENS tokens."""
    out, current, tokens = [], [], 0
    for message in messages:
        cost = len(encoding.encode(message.content))
        if current and (len(current) >= WINDOW_TURNS or tokens + cost > WINDOW_TOKENS):
            out.append(current)
            current, tokens = [], 0
        current.append(message)
        tokens += cost
    if current:
        out.append(current)
    return out


class FactWriter:
    """Writes one conversation's fact memories through public save_memory."""

    def __init__(self, run, conversation, turn_events: dict[str, int]):
        self.run, self.conversation, self.turn_events = run, conversation, turn_events
        self.scope = run.scope(conversation.id)
        self.ledger = run.output / "facts" / f"{conversation.id}.jsonl"
        self.ledger.parent.mkdir(exist_ok=True)
        self.current: dict[str, dict] = {}  # memory id -> {"event_id", "kind", "text", "date"}
        self.saved: dict[str, tuple[dict, int]] = {}  # memory id -> (save args, event id)
        self.retired: set[str] = set()
        self.fixed_citations = 0

    def apply(self, memory_id: str, args: dict, event_id: int, replaced: str | None) -> None:
        if replaced:
            self.current.pop(replaced, None)
            self.retired.add(replaced)
        self.saved[memory_id] = (args, event_id)
        self.current[memory_id] = {"event_id": event_id, "kind": args["semantic_type"], "text": args["content"],
                                   "date": args["occurred_at"][:10]}

    def replay(self) -> tuple[int, dict[int, dict]]:
        """Rebuild state from the ledger: windows fully saved, and model replies already received."""
        done, replies = 0, {}
        if self.ledger.exists():
            for line in self.ledger.read_text().splitlines():
                window = json.loads(line)
                if "reply" in window:
                    replies[window["window"]] = window["reply"]
                    continue
                for row in window["saved"]:
                    self.apply(row["memoryId"], row["args"], row["eventId"], row["replaces"])
                self.fixed_citations += window["fixedCitations"]
                done = window["window"] + 1
        return done, replies

    def context(self) -> str:
        rows = list(self.current.items())
        guidance = [row for row in rows if row[1]["kind"] == "guidance"]
        rest = [row for row in rows if row[1]["kind"] != "guidance"][-CONTEXT_MEMORIES:]
        shown = sorted(guidance + rest, key=lambda row: int(row[0][1:]))
        return "\n".join(f"{key} [{m['kind']}, {m['date']}] {m['text']}" for key, m in shown) or "(none)"

    def render(self, window) -> str:
        return "\n\n".join(
            f"[{m.message_id}] {self.run.dataset.utc_iso(m.timestamp)[:10]} {m.author} ({m.role}):\n{m.content}"
            for m in window)

    async def write(self) -> list[tuple[dict, int]]:
        user = next((m.author for m in self.conversation.messages if m.role == "user"), "the user")
        parts = windows(self.conversation.messages, self.run.encoding)
        start, replies = self.replay()
        for index in range(start, len(parts)):
            window = parts[index]
            reply = replies.get(index)
            if reply is None:
                prompt = PROMPT.format(user=user, memories=self.context(), turns=self.render(window))
                beam_usage.calling("extract", self.conversation.id, window=index)
                reply = await self.run.extract_llm.complete_json(prompt, SCHEMA)
                with self.ledger.open("a") as stream:
                    stream.write(json.dumps({"window": index, "reply": reply}) + "\n")
            by_id = {m.message_id: m for m in window}
            fallback = next((m for m in reversed(window) if m.role == "user"), window[-1])
            saved, fixed = [], 0
            for position, memory in enumerate(reply.get("memories", [])):
                text = " ".join(str(memory.get("text", "")).split())
                if memory.get("kind") not in KINDS or not text:
                    continue
                source = by_id.get(memory.get("turn"))
                if source is None:
                    source, fixed = fallback, fixed + 1
                replaced = memory.get("replaces") if memory.get("replaces") in self.current else None
                memory_id = f"M{len(self.saved) + 1}"
                args = {
                    "content": text,
                    "author": source.author,
                    "semantic_type": memory["kind"],
                    "occurred_at": stored_iso(source.timestamp),
                    "parent_event_id": self.turn_events[source.message_id],
                    "metadata": {"agent_id": self.scope, "source_id": source.message_id, "memory_id": memory_id,
                                 "kind": memory["kind"], "author": source.author},
                    "idempotency_key": hashlib.sha256(f"{self.scope}:memory:{index}:{position}".encode()).hexdigest(),
                }
                if replaced:
                    args["supersedes_event_id"] = self.current[replaced]["event_id"]
                result = await asyncio.to_thread(self.run.lobu.call, "save_memory", args)
                if not isinstance(result, dict) or not isinstance(result.get("id"), int):
                    raise RuntimeError(f"save_memory returned no event id: {str(result)[:300]}")
                self.apply(memory_id, args, result["id"], replaced)
                saved.append({"memoryId": memory_id, "eventId": result["id"], "replaces": replaced, "args": args})
            self.fixed_citations += fixed
            with self.ledger.open("a") as stream:
                stream.write(json.dumps({"window": index, "saved": saved, "fixedCitations": fixed}) + "\n")
        # Only current memories are certified: a retired one is out of search by design.
        return [self.saved[key] for key in self.current]

    def stats(self) -> dict:
        kinds: dict[str, int] = {}
        for args, _ in self.saved.values():
            kinds[args["semantic_type"]] = kinds.get(args["semantic_type"], 0) + 1
        return {"memories": len(self.saved), "current": len(self.current), "retired": len(self.retired),
                "kinds": kinds, "fixedCitations": self.fixed_citations}
