"""Claims for BEAM: past.dev-style one-line claims written next to a conversation's turns.

A claim is one attribute of one subject and its value, as a turn states it,
rendered the way past.dev's published recall shows it:
`Speaker: subject attribute: value. Effective <date>.` A writer reads one
conversation's turns in order, a window at a time (the same windows as
integrations/beam_facts), and asks the extraction model for the claims in that
window, showing it the keys already written so a changed value reuses its key.
Each claim is one public save_memory into the conversation's scope:

- semantic_type is "fact"; the turns are "note", so a search can ask for either;
- occurred_at is its source turn's time, and parent_event_id links that turn;
- no supersedes_event_id: Lobu's search drops a superseded row whatever the
  question's time, so a question asked before the change would lose the value
  that was current then. The runner keeps supersession itself instead: its
  ledger maps each normalized (subject, attribute) key to that key's claims in
  time order, and recall stamps a claim with a later one for the same key at or
  before the question's time (see `Claims.recalled`).

A ledger per conversation records each window's model reply before any save and
each window's saves after, so a cut-off run resumes by replaying the same reply:
the idempotent saves return the events already written instead of new ones.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from integrations import beam_usage
from integrations.beam_facts import windows
from integrations.beam_time import stored_iso

CONTEXT_KEYS = 300  # most recently written keys shown to a window
ASSISTANT_SPEAKER = "Assistant (proposed)"  # past.dev's label for a claim from an assistant turn

SCHEMA = {
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "attribute": {"type": "string"},
                    "value": {"type": "string"},
                    "effective": {"type": ["string", "null"]},
                    "turn": {"type": "string"},
                },
                "required": ["subject", "attribute", "value", "effective", "turn"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["claims"],
}

PROMPT = """You keep the long-term memory of an AI assistant that talks with {user}. Read the new conversation turns and write down every claim worth keeping, so the assistant can later answer questions about this conversation without rereading it.

A claim is one attribute of one subject and its value, as a turn states it:
- subject: what the claim is about, a short noun phrase such as "project gallery", "weather app" or "{user}".
- attribute: the property, a short noun phrase such as "number of cards", "API version" or "deadline".
- value: its value, keeping the exact details: names, numbers, versions, amounts and dates. Write dates as absolute dates; every turn shows its date.
- effective: the date the value takes or took effect, as YYYY-MM-DD, when the turn states one (a moved deadline, a planned release, a start date); otherwise null.
- turn: the id of the turn the claim comes from.

Write claims for what {user} says about themselves, their work, projects, plans, people and possessions, and for concrete facts, numbers, plans and solutions the assistant gives. Write one claim per value and keep unrelated details in separate claims. Write no claims for greetings or small talk.

When a turn changes, corrects or restates the value of a subject and attribute listed under existing keys, copy that key's subject and attribute exactly, so the new value is filed under the same key. Use a new subject and attribute only for something no existing key covers.

Existing keys (subject | attribute | latest value):
{keys}

New turns:
{turns}"""


def normalized(text: str) -> str:
    """The key form of a subject or attribute: lowercase, single spaces, no edge punctuation."""
    return " ".join(str(text).lower().split()).strip(" .,:;")


def render(speaker: str, subject: str, attribute: str, value: str, effective: str | None) -> str:
    line = f"{speaker}: {subject} {attribute}: {value.rstrip('.')}."
    return f"{line} Effective {effective}." if effective else line


class ClaimWriter:
    """Writes one conversation's claims through public save_memory."""

    def __init__(self, run, conversation, turn_events: dict[str, int]):
        self.run, self.conversation, self.turn_events = run, conversation, turn_events
        self.scope = run.scope(conversation.id)
        self.ledger = run.output / "claims" / f"{conversation.id}.jsonl"
        self.ledger.parent.mkdir(exist_ok=True)
        self.claims: list[dict] = []  # saved claims, in write order
        self.fixed_citations = 0

    def replay(self) -> tuple[int, dict[int, dict]]:
        """Rebuild state from the ledger: windows fully saved, and model replies already received."""
        done, replies = 0, {}
        if self.ledger.exists():
            for line in self.ledger.read_text().splitlines():
                window = json.loads(line)
                if "reply" in window:
                    replies[window["window"]] = window["reply"]
                    continue
                self.claims.extend(window["saved"])
                self.fixed_citations += window["fixedCitations"]
                done = window["window"] + 1
        return done, replies

    def context(self) -> str:
        latest: dict[tuple, dict] = {}
        for claim in self.claims:  # write order, so the last claim of a key is its latest value
            latest.pop(tuple(claim["key"]), None)
            latest[tuple(claim["key"])] = claim
        shown = [c["args"]["metadata"] for c in list(latest.values())[-CONTEXT_KEYS:]]
        return "\n".join(f"{m['subject']} | {m['attribute']} | {m['value']}" for m in shown) or "(none)"

    def render_turns(self, window) -> str:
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
                prompt = PROMPT.format(user=user, keys=self.context(), turns=self.render_turns(window))
                beam_usage.calling("extract", self.conversation.id, window=index)
                reply = await self.run.extract_llm.complete_json(prompt, SCHEMA)
                with self.ledger.open("a") as stream:
                    stream.write(json.dumps({"window": index, "reply": reply}) + "\n")
            by_id = {m.message_id: m for m in window}
            fallback = next((m for m in reversed(window) if m.role == "user"), window[-1])
            saved, fixed = [], 0
            for position, claim in enumerate(reply.get("claims", [])):
                subject, attribute = (" ".join(str(claim.get(f, "")).split()).strip(" .,:;")
                                      for f in ("subject", "attribute"))
                value = " ".join(str(claim.get("value", "")).split())
                if not (subject and attribute and value):
                    continue
                effective = claim.get("effective") or None
                source = by_id.get(claim.get("turn"))
                if source is None:
                    source, fixed = fallback, fixed + 1
                speaker = source.author if source.role == "user" else ASSISTANT_SPEAKER
                claim_id = f"C{len(self.claims) + 1}"
                key = [normalized(subject), normalized(attribute)]
                args = {
                    "content": render(speaker, subject, attribute, value, effective),
                    "author": source.author,
                    "semantic_type": "fact",
                    "occurred_at": stored_iso(source.timestamp),
                    "parent_event_id": self.turn_events[source.message_id],
                    "metadata": {"agent_id": self.scope, "source_id": source.message_id, "claim_id": claim_id,
                                 "subject": subject, "attribute": attribute, "value": value,
                                 "effective": effective, "author": source.author},
                    "idempotency_key": hashlib.sha256(f"{self.scope}:claim:{index}:{position}".encode()).hexdigest(),
                }
                result = await asyncio.to_thread(self.run.lobu.call, "save_memory", args)
                if not isinstance(result, dict) or not isinstance(result.get("id"), int):
                    raise RuntimeError(f"save_memory returned no event id: {str(result)[:300]}")
                record = {"claimId": claim_id, "eventId": result["id"], "key": key, "args": args}
                self.claims.append(record)
                saved.append(record)
            self.fixed_citations += fixed
            with self.ledger.open("a") as stream:
                stream.write(json.dumps({"window": index, "saved": saved, "fixedCitations": fixed}) + "\n")
        return [(c["args"], c["eventId"]) for c in self.claims]

    def stats(self) -> dict:
        keys: dict[tuple, int] = {}
        for claim in self.claims:
            keys[tuple(claim["key"])] = keys.get(tuple(claim["key"]), 0) + 1
        return {"claims": len(self.claims), "keys": len(keys),
                "keysWithLaterValues": sum(1 for n in keys.values() if n > 1),
                "fixedCitations": self.fixed_citations}


class Claims:
    """One conversation's saved claims, read back from the writer's ledger, for recall."""

    def __init__(self, ledger: Path):
        if not ledger.exists():
            raise RuntimeError(f"no claims ledger at {ledger}: write the claims first")
        self.by_event: dict[int, dict] = {}
        self.by_key: dict[tuple, list[dict]] = {}
        for line in ledger.read_text().splitlines():
            for record in json.loads(line).get("saved", []):
                args = record["args"]
                claim = {"eventId": record["eventId"], "key": tuple(record["key"]), "occurredAt": args["occurred_at"],
                         "sourceId": args["metadata"]["source_id"], "content": args["content"]}
                self.by_event[claim["eventId"]] = claim
                self.by_key.setdefault(claim["key"], []).append(claim)
        for chain in self.by_key.values():  # time order; a stable sort keeps one turn's claims in write order
            chain.sort(key=lambda c: c["occurredAt"])

    def recalled(self, event_ids: list[int], until: str | None) -> list[dict]:
        """Ranked claim hits, each followed by its key's current claim when a later turn replaced it by `until`.

        A replaced hit is stamped supersededAt with the time of the first claim that replaced
        it, as past.dev stamps its own, so a question sees both values and which is current.
        Times compare as stored_iso strings, which sort in time order.
        """
        items, seen = [], set()
        for event_id in event_ids:
            claim = self.by_event.get(event_id)
            if claim is None:
                raise RuntimeError(f"claim search returned event {event_id}, which no claims ledger holds")
            later = [c for c in self.by_key[claim["key"]]
                     if c["occurredAt"] > claim["occurredAt"] and (until is None or c["occurredAt"] <= until)]
            shown = [(claim, later[0]["occurredAt"] if later else None)] + ([(later[-1], None)] if later else [])
            for row, replaced_at in shown:
                if row["eventId"] in seen:
                    continue
                seen.add(row["eventId"])
                item = {"occurredAt": row["occurredAt"], "sourceId": row["sourceId"], "kind": "claim",
                        "content": row["content"]}
                if replaced_at:
                    item["supersededAt"] = replaced_at
                items.append(item)
        return items
