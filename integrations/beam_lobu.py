"""BEAM against a disposable Lobu install, scored exactly as past.dev scores itself.

Everything except the memory system comes unchanged from past.dev's published
harness (github.com/pastdotdev/benchmarks/tree/main/beam), imported from a
pinned checkout passed as --upstream:

- dataset.py: BEAM rows -> turns and questions (ids, timestamps, annotations);
- exabase_prompts.py: ExaBase's answer and judge prompts;
- llm.py: openai/gpt-5.6-luna through OpenRouter, reasoning off, answers and judges;
- scoring.py: rubric and Kendall-tau scoring and the summary.

Their SHA-256 digests are recorded in summary.json. Only the memory calls
differ:

- write: each turn is one append-only Lobu event (public save_memory) in a
  conversation-private agent scope, with an idempotency key, its author, and the
  turn's timestamp as occurred_at;
- wait: every event has a completed public indexing receipt (adapters/lobu_ready);
- recall: one public read_knowledge search with the question (the same hybrid
  ranking search_memory returns), then exact read_knowledge expansion by id,
  filled in rank order into the same 8,000-token evidence budget past.dev asks
  its own recall for.

`--facts` adds short typed fact memories next to the turns (integrations/
beam_facts: the same model extracts them, public save_memory stores them in the
same scope), so one search ranks memories and turns together.
`--always-guidance` also puts every current guidance memory (a standing
instruction from the user) at the head of the evidence, read with one
read_knowledge listing by semantic_type.

`--memory agent` measures what a Lobu agent's built-in memory gets, by making
@lobu/plugin-memory's own calls (27.0.0, packages/plugin-memory/src/index.ts)
through the same public tools: after each user turn and its reply, one
`observation` holding both as quoted 800-character excerpts under the plugin's
header; before each question, one search_memory with the plugin's parameters,
whose JSON result is the whole evidence, as the agent's prompt receives it.
Two replay differences are unavoidable: occurred_at is the turn's time (the
plugin's save is stamped when it happens), and an idempotency key makes the
replay resumable. search_memory has no date bound, so this mode asks at the end.
`--agent-recall expand` measures a proposed plugin recall before it is built:
the same search_memory ranking asked for its 50-result ceiling, then exact
read_knowledge expansion of the ranked ids, filled in rank order into the
evidence budget with the item shape every other mode uses. `--recall-budget`
sets that budget in tokens for every mode that fills one.

`--passages` is an experiment on long turns. Lobu 27.0.0 embeds each event as one
vector of its first 512 model tokens, so the rest of a long turn reaches only the
text arm of the ranking. With the flag, each turn longer than --passage-threshold
characters is also written as passage events of at most --passage-chars, cut at
sentence and line ends with a short overlap, in the same scope with the same
author and time, parent_event_id set to the turn and metadata.passage_of naming
it. A search hit on a passage stands for its turn at the passage's best rank, and
the turns are read and filled into the budget whole, as without the flag. A
passages load lives in its own scopes (`beam-<split>-<tag>-passages-<id>`), so it
never adds passages to a turns-only load. `--passage-fusion TAG` changes the recall:
the ranking is a reciprocal-rank fusion (k=60) of the turns-only load at scope tag
TAG and the passages load, one item per turn, and a turn whose best hit in the
passages load is a passage enters the evidence as that passage, not whole.

`--memory fts` is the reference control: the same turns in one SQLite FTS5 file
per conversation (integrations/event_store, BM25 over the question's words),
filled into the same budget with the same item shape. It is not a product.
`--memory fusion` is an experiment: reciprocal-rank fusion (k=60) of Lobu's
ranking and the control's BM25 ranking over existing loads (--scope-tag and
--fts-dir), to measure what a stronger text arm in Lobu's own ranking could add.

`--llm codex` sends the same model's answer and judge calls (and with
`--facts`, its extraction calls) through an authenticated ChatGPT subscription
instead (integrations/codex_llm). Scores from the two transports are comparable
within a transport, not across them.

Every model call's token use, as its transport reports it, is appended to
usage.jsonl in the output directory, and summary.json totals it per call kind
(integrations/beam_usage). A resumed run counts each call once.

By default every question is asked over the whole conversation (BEAM's own
protocol). past.dev asks knowledge_update questions as of the update turn
instead; the summary counts those questions. `--as-of past` asks each question
at past.dev's moment through the memory's own date bound: read_knowledge
`until` for Lobu, an occurred_at bound for the control.

    python integrations/beam_lobu.py --upstream ../pastdev-benchmarks/beam \
        --base-url http://localhost:8941 --split 100k
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.lobu_ready import wait_indexed  # noqa: E402
from integrations.beam_facts import FactWriter  # noqa: E402
from integrations import beam_usage, codex_llm  # noqa: E402
from integrations.event_store import EventStore  # noqa: E402

HARNESS_VERSION = "beam-lobu-1"
UPSTREAM_MODULES = ("dataset.py", "exabase_prompts.py", "llm.py", "scoring.py", "log.py")
EVIDENCE_TOKENS = 8_000  # past_api.RECALL_MAX_TOKENS
SEARCH_LIMIT = 50  # search_memory's content_limit ceiling (past.dev asks for up to 100)
MIN_TRUNCATED_TOKENS = 200

# @lobu/plugin-memory 27.0.0, replayed by --memory agent.
AGENT_CAPTURE_HEADER = ("Conversation excerpts, not a full transcript. "
                        "Use the original conversation transcript as primary evidence.")
AGENT_EXCERPT_CHARS = 800
AGENT_RECALL = {"include_content": True, "content_limit": 6, "include_connections": False, "limit": 3}
AGENT_RECALL_QUERY_CHARS = 2_000

# --passages. Lobu 27.0.0 embeds an event's title and text with bge-base-en-v1.5, which
# reads 512 WordPiece tokens. In BEAM 100K that cut falls after 1,728 characters for the
# densest tenth of the turns it truncates, and all but 4 of those 2,653 turns are longer
# than 1,500 characters. Passages of at most 1,200 characters stay inside the window.
PASSAGE_THRESHOLD_CHARS = 1_500
PASSAGE_CHARS = 1_200
PASSAGE_OVERLAP_CHARS = 200


def text_segments(text: str) -> list[tuple[int, int]]:
    """Contiguous spans of `text` that end at a line end or a sentence end."""
    spans, start = [], 0
    for index, char in enumerate(text):
        ends_sentence = char in ".!?" and index + 1 < len(text) and text[index + 1].isspace()
        if char == "\n" or ends_sentence:
            spans.append((start, index + 1))
            start = index + 1
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def bounded_segments(text: str, size: int) -> list[tuple[int, int]]:
    """text_segments, with any segment longer than `size` cut at its last space before the limit."""
    spans = []
    for start, end in text_segments(text):
        while end - start > size:
            cut = text.rfind(" ", start + 1, start + size + 1)
            cut = cut if cut > start else start + size
            spans.append((start, cut))
            start = cut
        spans.append((start, end))
    return spans


def split_passages(text: str, size: int = PASSAGE_CHARS, overlap: int = PASSAGE_OVERLAP_CHARS) -> list[str]:
    """Verbatim passages of at most `size` characters that cover `text`, aligned to sentences and lines.

    Each passage after the first repeats the trailing segments of the one before it, up to
    `overlap` characters and only as far as it still has room for the next new segment, so a
    statement cut at a boundary is whole in one of them. A stretch with no letter or digit
    (BEAM 100K has two turns padded with thousands of lines of spaces and slashes) has nothing
    a question can match and is left out.
    """
    spans = bounded_segments(text, size)
    passages, first = [], 0
    while first < len(spans):
        last = first
        while last + 1 < len(spans) and spans[last + 1][1] - spans[first][0] <= size:
            last += 1
        passage = text[spans[first][0]:spans[last][1]].strip()
        if any(char.isalnum() for char in passage):
            passages.append(passage)
        if last + 1 == len(spans):
            break
        following = last + 1
        while (following - 1 > first and spans[last][1] - spans[following - 1][0] <= overlap
               and spans[last + 1][1] - spans[following - 1][0] <= size):
            following -= 1
        first = following
    return passages


def ledger_key(args: dict) -> str:
    """A ledger row's key: its turn's source id, with the passage index for a passage."""
    meta = args["metadata"]
    return f"{meta['source_id']}#{meta['passage']}" if "passage" in meta else meta["source_id"]


def quoted_excerpt(text: str, budget: int) -> str:
    """plugin-memory's quotedExcerpt: the JSON-quoted text, or its head and tail around a marker.

    Lengths count code points where JavaScript counts UTF-16 units; they differ only
    for characters outside the Basic Multilingual Plane.
    """
    quoted = json.dumps(text, ensure_ascii=False)
    if len(quoted) <= budget:
        return quoted
    marker = "\n[... excerpt truncated ...]\n"
    keep = budget - len(json.dumps(marker, ensure_ascii=False)) - 2
    while keep > 0:
        head = keep // 3
        excerpt = json.dumps(text[:head] + marker + text[-(keep - head):], ensure_ascii=False)
        if len(excerpt) <= budget:
            return excerpt
        keep -= max(1, -(-(len(excerpt) - budget) // 6))
    return json.dumps(marker, ensure_ascii=False)


def bounded_recall_query(query: str) -> str:
    """plugin-memory's boundedRecallQuery: at most 2,000 characters, ending on a whole word."""
    if len(query) <= AGENT_RECALL_QUERY_CHARS:
        return query
    head = query[:AGENT_RECALL_QUERY_CHARS + 1]
    end = max(head.rfind(" "), head.rfind("\n"))
    return (head[:end] if end > 0 else head[:-1]).strip()


# --- upstream (past.dev) modules -------------------------------------------------------------

def load_upstream(path: Path):
    path = path.resolve()
    missing = [name for name in UPSTREAM_MODULES if not (path / name).is_file()]
    if missing:
        raise SystemExit(f"--upstream {path} is missing {', '.join(missing)}")
    sys.path.insert(0, str(path))
    import dataset, exabase_prompts, llm, scoring  # noqa: E401,E402
    digests = {name: hashlib.sha256((path / name).read_bytes()).hexdigest() for name in UPSTREAM_MODULES}
    return dataset, exabase_prompts, llm, scoring, digests


def upstream_revision(path: Path) -> str | None:
    head = path.resolve().parent / ".git" / "HEAD"
    if not head.is_file():
        return None
    value = head.read_text().strip()
    if value.startswith("ref: "):
        ref = head.parent / value[5:]
        return ref.read_text().strip() if ref.is_file() else value
    return value


# --- Lobu transport ---------------------------------------------------------------------------

class Lobu:
    """Public REST tool calls against a loopback install, bootstrapped by /api/local-init."""

    def __init__(self, base_url: str):
        spec = importlib.util.spec_from_file_location("ontology_client", ROOT / "scripts/ontology-benchmark.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        client = module.Client(base_url)
        self.base, self.org, self.token = client.base, client.org, client.token
        self.calls = 0
        self._lock = threading.Lock()

    def call(self, tool: str, args: dict, attempts: int = 5):
        with self._lock:
            self.calls += 1
        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(
                f"{self.base}/api/{self.org}/{tool}", data=json.dumps(args).encode(),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token,
                         "X-Lobu-Client": "lobu-cli"})
            try:
                with urllib.request.urlopen(request, timeout=300) as response:
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:500]
                # Writes carry idempotency keys and reads have no side effects.
                if (exc.code < 500 and exc.code != 429) or attempt == attempts:
                    raise RuntimeError(f"Lobu {tool} failed ({exc.code}): {body}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == attempts:
                    raise RuntimeError(f"Lobu {tool} request failed: {exc}") from exc
            time.sleep(2 * attempt)

    def version(self) -> str | None:
        try:
            with urllib.request.urlopen(f"{self.base}/health", timeout=10) as response:
                return json.load(response).get("version")
        except Exception:  # noqa: BLE001 - informational only
            return None


# --- the run ----------------------------------------------------------------------------------

def log(message: str, conversation: str | None = None) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"{stamp} {'[' + conversation + '] ' if conversation else ''}{message}", flush=True)


class Run:
    passages: dict | None = None  # --passages settings

    def __init__(self, args, modules):
        self.args = args
        self.dataset, self.prompts, self.llm, self.scoring, self.digests = modules
        beam_usage.watch_openrouter(self.llm)
        if args.llm == "codex":
            # Scoring reads its judge through the upstream module at call time, so
            # answering and judging both move to the subscription.
            for name in ("complete_text", "complete_json", "stops_the_run", "close", "MODEL", "REASONING_EFFORT"):
                setattr(self.llm, name, getattr(codex_llm, name))
            self.llm.MODEL = f"{codex_llm.MODEL} (ChatGPT subscription, codex exec)"
        self.extract_llm = codex_llm if (args.extract_llm or args.llm) == "codex" else self.llm
        self.output = Path(args.output or ROOT / f"results/beam-{args.memory}-{args.split}")
        self.output.mkdir(parents=True, exist_ok=True)
        self.results = self.output / "results.jsonl"
        self.usage = beam_usage.open_log(self.output / "usage.jsonl")
        self.ledger_dir = self.output / "ledger"
        self.ledger_dir.mkdir(exist_ok=True)
        tag_file = self.output / "scope-tag.txt"
        if args.scope_tag:
            tag_file.write_text(args.scope_tag)
        if not tag_file.exists():
            tag_file.write_text(datetime.now(timezone.utc).strftime("%m%d-%H%M%S"))
        self.tag = tag_file.read_text().strip()
        # The ledger's passage rows hold to one split, so an output directory keeps its settings.
        settings = self.output / "passages.json"
        if args.passages:
            self.passages = {"thresholdChars": args.passage_threshold, "maxChars": args.passage_chars,
                             "overlapChars": PASSAGE_OVERLAP_CHARS}
            if settings.exists() and json.loads(settings.read_text()) != self.passages:
                raise SystemExit(f"{settings} records other passage settings; use a new --output")
            if not settings.exists() and any(self.ledger_dir.glob("*.jsonl")):
                raise SystemExit(f"{self.output} holds a turns-only ledger; use a new --output")
            settings.write_text(json.dumps(self.passages) + "\n")
        elif settings.exists():
            raise SystemExit(f"{self.output} holds a --passages load; pass --passages with its settings")
        self.lobu = Lobu(args.base_url) if args.memory in ("lobu", "fusion", "agent") else None
        self.fts_dir = Path(args.fts_dir) if args.fts_dir else self.output / "fts"
        import tiktoken
        self.encoding = tiktoken.get_encoding("o200k_base")

    def scope(self, conversation_id: str) -> str:
        kind = "-passages" if self.passages else ""
        return f"beam-{self.args.split}-{self.tag}{kind}-{conversation_id}"

    # --- write ----------------------------------------------------------------------------
    def ledger(self, conversation_id: str) -> Path:
        return self.ledger_dir / f"{conversation_id}.jsonl"

    def fts_store(self, conversation_id: str, readonly: bool = True) -> EventStore:
        return EventStore(self.fts_dir / f"{conversation_id}.sqlite", readonly=readonly)

    def ingest_fts(self, conversation) -> list:
        """The control: every turn appended to a fresh per-conversation FTS5 file."""
        path = self.fts_dir / f"{conversation.id}.sqlite"
        if path.exists():
            path.unlink()  # a cut-off control load is rebuilt, never appended to
        store = self.fts_store(conversation.id, readonly=False)
        for message in conversation.messages:
            # Millisecond precision, as Lobu returns occurred_at, so only ranking differs.
            occurred = message.timestamp.astimezone(timezone.utc).isoformat(timespec="milliseconds")
            store.append(message.message_id, message.content, {
                "occurred_at": occurred.replace("+00:00", "Z"), "source_id": message.message_id,
                "role": message.role, "author": message.author})
        log(f"{len(conversation.messages)} turns written to the FTS control", conversation.id)
        return []

    def ingest(self, conversation) -> list:
        """Every turn of one conversation, in order; resumable through the ledger."""
        if self.args.memory == "fts":
            return self.ingest_fts(conversation)
        if self.args.memory == "agent":
            return self.ingest_agent(conversation)
        ledger = self.ledger(conversation.id)
        done = {}
        if ledger.exists():
            for line in ledger.read_text().splitlines():
                row = json.loads(line)
                done[ledger_key(row["args"])] = row
        scope = self.scope(conversation.id)
        writes = []
        with ledger.open("a") as stream:
            def save(args: dict) -> int:
                if ledger_key(args) in done:
                    row = done[ledger_key(args)]
                    writes.append((row["args"], row["event_id"]))
                    return row["event_id"]
                saved = self.lobu.call("save_memory", args)
                if not isinstance(saved, dict) or not isinstance(saved.get("id"), int):
                    raise RuntimeError(f"save_memory returned no event id: {str(saved)[:300]}")
                stream.write(json.dumps({"event_id": saved["id"], "args": args}) + "\n")
                stream.flush()
                writes.append((args, saved["id"]))
                return saved["id"]

            for message in conversation.messages:
                args = {
                    "content": message.content,
                    "author": message.author,
                    "semantic_type": "note",
                    "occurred_at": self.dataset.utc_iso(message.timestamp),
                    "metadata": {"agent_id": scope, "source_id": message.message_id, "role": message.role,
                                 "author": message.author, "speaker": message.author,
                                 "session_id": message.session_id, "label": conversation.title},
                    "idempotency_key": hashlib.sha256(f"{scope}:{message.message_id}".encode()).hexdigest(),
                }
                turn = save(args)
                if not self.passages or len(message.content) <= self.passages["thresholdChars"]:
                    continue
                texts = split_passages(message.content, self.passages["maxChars"], self.passages["overlapChars"])
                for index, text in enumerate(texts):
                    save({**args, "content": text, "parent_event_id": turn,
                          "metadata": {**args["metadata"], "passage_of": turn, "passage": index,
                                       "passages": len(texts)},
                          "idempotency_key": hashlib.sha256(
                              f"{scope}:{message.message_id}:passage:{index}".encode()).hexdigest()})
        passages = sum(1 for args, _ in writes if "passage" in args["metadata"])
        log(f"{len(writes) - passages} turns{f' and {passages} passages' if passages else ''} written "
            f"({len(done)} already in the ledger)", conversation.id)
        return writes

    def ingest_agent(self, conversation) -> list:
        """The plugin's capture: one observation per answered user turn, in order; resumable."""
        ledger = self.ledger(conversation.id)
        done = {}
        if ledger.exists():
            for line in ledger.read_text().splitlines():
                row = json.loads(line)
                done[row["args"]["metadata"]["source_id"]] = row
        scope = self.scope(conversation.id)
        writes, user = [], None
        with ledger.open("a") as stream:
            for message in conversation.messages:
                if message.role == "user":
                    user = message  # a turn's prompt is its latest user message
                    continue
                if user is None:
                    continue  # agentEnd captures only a reply that follows a user message
                prompt, user = user, None
                if message.message_id in done:
                    row = done[message.message_id]
                    writes.append((row["args"], row["event_id"]))
                    continue
                args = {
                    "content": "\n".join([
                        AGENT_CAPTURE_HEADER,
                        f"User (verbatim excerpt): {quoted_excerpt(prompt.content, AGENT_EXCERPT_CHARS)}",
                        "Assistant (generated response, not user assertions): "
                        f"{quoted_excerpt(message.content, AGENT_EXCERPT_CHARS)}",
                    ]),
                    "semantic_type": "observation",
                    "payload_data": {"agent_id": scope, "conversation_id": conversation.id},
                    # The server sets metadata.agent_id from the agent's session; this replay
                    # has none, so it names the scope the same way.
                    "metadata": {"agent_id": scope, "source_id": message.message_id},
                    "occurred_at": self.dataset.utc_iso(message.timestamp),
                    "idempotency_key": hashlib.sha256(f"{scope}:agent:{message.message_id}".encode()).hexdigest(),
                }
                saved = self.lobu.call("save_memory", args)
                if not isinstance(saved, dict) or not isinstance(saved.get("id"), int):
                    raise RuntimeError(f"save_memory returned no event id: {str(saved)[:300]}")
                stream.write(json.dumps({"event_id": saved["id"], "args": args}) + "\n")
                stream.flush()
                writes.append((args, saved["id"]))
        log(f"{len(writes)} turn observations written ({len(done)} already in the ledger)", conversation.id)
        return writes

    # --- recall -----------------------------------------------------------------------------
    def ranked_items(self, conversation, question) -> list[dict]:
        """Retrieved turns, best first, all in one item shape for every memory backend."""
        if self.args.memory == "fts":
            return self.fts_items(conversation, question)
        if self.args.memory == "lobu":
            return self.lobu_items(conversation, question)
        if self.args.memory == "agent":
            return self.agent_items(conversation, question)
        scores, items = {}, {}
        for ranking in (self.lobu_items(conversation, question), self.fts_items(conversation, question)):
            for rank, item in enumerate(ranking, start=1):
                scores[item["sourceId"]] = scores.get(item["sourceId"], 0.0) + 1.0 / (60 + rank)
                items.setdefault(item["sourceId"], item)
        return [items[key] for key in sorted(scores, key=lambda key: -scores[key])]

    def until(self, question) -> str | None:
        return question.as_of if self.args.as_of == "past" else None

    def fts_items(self, conversation, question) -> list[dict]:
        rows = self.fts_store(conversation.id).search(question.text, 1000, mode="fts")
        until = self.until(question)
        if until:  # the control's date bound, applied before the result limit as a WHERE would
            bound = datetime.fromisoformat(until.replace("Z", "+00:00"))
            rows = [row for row in rows
                    if datetime.fromisoformat(row["metadata"]["occurred_at"].replace("Z", "+00:00")) <= bound]
        return [{"occurredAt": row["metadata"]["occurred_at"], "sourceId": row["metadata"]["source_id"],
                 "role": row["metadata"]["role"], "author": row["metadata"]["author"], "content": row["text"]}
                for row in rows[:SEARCH_LIMIT]]

    def lobu_items(self, conversation, question) -> list[dict]:
        scope = self.scope(conversation.id)
        search = {"query": question.text, "agent_id": scope, "limit": SEARCH_LIMIT, "min_similarity": 0.3}
        if self.until(question):
            search["until"] = self.until(question)
        ids = [hit["id"] for hit in self.lobu.call("read_knowledge", search).get("content", [])]
        if self.passages and self.args.passage_fusion:
            return self.fused_passage_items(conversation, question, ids)
        return self.passage_turns(scope, ids) if self.passages else self.expanded(scope, ids)

    def agent_items(self, conversation, question) -> list[dict]:
        """The plugin's own search_memory ranking at its result ceiling, expanded by id."""
        scope = self.scope(conversation.id)
        search = {"query": bounded_recall_query(question.text), "agent_id": scope,
                  **AGENT_RECALL, "content_limit": SEARCH_LIMIT}
        return self.expanded(scope, [hit["id"] for hit in self.lobu.call("search_memory", search).get("content", [])])

    def exact_rows(self, scope: str, ids: list[int]) -> dict[int, dict]:
        # An id read returns each id's whole supersede chain (so stale links resolve);
        # keep exactly the ids asked for.
        expanded = self.lobu.call("read_knowledge", {"content_ids": ids, "agent_id": scope, "limit": 2000})
        rows = {row["id"]: row for row in expanded.get("content", []) if row["id"] in set(ids)}
        if set(rows) != set(ids):
            raise RuntimeError("Lobu expansion omitted ranked event ids")
        return rows

    def expanded(self, scope: str, ids: list[int]) -> list[dict]:
        if len(set(ids)) != len(ids):
            raise RuntimeError("Lobu search returned duplicate event ids")
        if not ids:
            return []
        rows = self.exact_rows(scope, ids)
        return [self.item(rows[event_id], scope) for event_id in ids]

    def passage_turns(self, scope: str, ids: list[int]) -> list[dict]:
        """--passages: ranked hits with each passage replaced by its turn at its best rank, read whole."""
        if len(set(ids)) != len(ids):
            raise RuntimeError("Lobu search returned duplicate event ids")
        if not ids:
            return []
        rows = self.exact_rows(scope, ids)
        for row in rows.values():
            if (row.get("metadata") or {}).get("agent_id") != scope:
                raise RuntimeError("Lobu returned an event outside the conversation scope")
        turns = list(dict.fromkeys((rows[event_id].get("metadata") or {}).get("passage_of", event_id)
                                   for event_id in ids))
        missing = [turn for turn in turns if turn not in rows]
        if missing:
            rows.update(self.exact_rows(scope, missing))
        return [self.item(rows[turn], scope) for turn in turns]

    def fused_passage_items(self, conversation, question, passage_ids: list[int]) -> list[dict]:
        """--passage-fusion: RRF of the turns-only load's ranking and this load's, one item per turn.

        A turn whose best hit in this load is a passage enters as that passage, so a long turn
        costs the budget one passage instead of its whole text.
        """
        turns_scope = f"beam-{self.args.split}-{self.args.passage_fusion}-{conversation.id}"
        search = {"query": question.text, "agent_id": turns_scope, "limit": SEARCH_LIMIT, "min_similarity": 0.3}
        if self.until(question):
            search["until"] = self.until(question)
        turn_ids = [hit["id"] for hit in self.lobu.call("read_knowledge", search).get("content", [])]
        scores, chosen = {}, {}
        for scope, ids in ((turns_scope, turn_ids), (self.scope(conversation.id), passage_ids)):
            if len(set(ids)) != len(ids):
                raise RuntimeError("Lobu search returned duplicate event ids")
            rows = self.exact_rows(scope, ids) if ids else {}
            best = {}
            for event_id in ids:
                row = rows[event_id]
                if (row.get("metadata") or {}).get("agent_id") != scope:
                    raise RuntimeError("Lobu returned an event outside the conversation scope")
                best.setdefault(row["metadata"].get("source_id"), row)
            for rank, (source_id, row) in enumerate(best.items(), start=1):
                scores[source_id] = scores.get(source_id, 0.0) + 1.0 / (60 + rank)
                if source_id not in chosen or "passage" in row["metadata"]:
                    chosen[source_id] = (row, scope)
        return [self.item(*chosen[source_id]) for source_id in sorted(scores, key=lambda key: -scores[key])]

    @staticmethod
    def item(row: dict, scope: str) -> dict:
        meta = row.get("metadata") or {}
        if meta.get("agent_id") != scope:
            raise RuntimeError("Lobu returned an event outside the conversation scope")
        if row.get("payload_truncated") or row.get("attachments_truncated"):
            raise RuntimeError("Lobu exact expansion was truncated")
        content = row.get("payload_text") or row.get("text_content") or ""
        if meta.get("memory_id"):  # a fact memory: its kind and the turn it came from
            return {"eventId": row["id"], "occurredAt": row.get("occurred_at"), "sourceId": meta.get("source_id"),
                    "kind": row.get("semantic_type"), "content": content}
        return {"eventId": row["id"], "occurredAt": row.get("occurred_at"), "sourceId": meta.get("source_id"),
                "role": meta.get("role"), "author": row.get("author_name") or meta.get("author"), "content": content}

    def guidance_items(self, conversation, question) -> list[dict]:
        scope = self.scope(conversation.id)
        listing = {"agent_id": scope, "semantic_type": "guidance", "sort_by": "date", "sort_order": "asc",
                   "limit": 100}
        if self.until(question):
            listing["until"] = self.until(question)
        return [self.item(row, scope) for row in self.lobu.call("read_knowledge", listing).get("content", [])]

    def recall(self, conversation, question) -> dict:
        if self.args.memory == "agent" and self.args.agent_recall == "inject":  # the plugin's JSON result, as is
            return self.lobu.call("search_memory", {"query": bounded_recall_query(question.text),
                                                    "agent_id": self.scope(conversation.id), **AGENT_RECALL})
        rows = self.ranked_items(conversation, question)
        if self.args.always_guidance:
            head = self.guidance_items(conversation, question)
            first = {row["eventId"] for row in head}
            rows = head + [row for row in rows if row.get("eventId") not in first]
        results, used = [], 0
        for rank, ranked in enumerate(rows, start=1):
            item = {"rank": rank, **{key: value for key, value in ranked.items() if key != "eventId"}}
            cost = len(self.encoding.encode(json.dumps(item, ensure_ascii=False)))
            remaining = self.args.recall_budget - used
            if cost > remaining:
                if remaining < MIN_TRUNCATED_TOKENS:
                    break
                overhead = cost - len(self.encoding.encode(item["content"]))
                keep = max(0, remaining - overhead)
                item["content"] = self.encoding.decode(self.encoding.encode(item["content"])[:keep])
                item["truncated"] = True
                cost = len(self.encoding.encode(json.dumps(item, ensure_ascii=False)))
                results.append(item)
                used += cost
                break
            results.append(item)
            used += cost
        return {"results": results, "usedEvidenceTokens": used, "searched": len(rows)}

    async def answer(self, conversation, question, recall_slots) -> dict:
        try:
            async with recall_slots:
                recalled = await asyncio.to_thread(self.recall, conversation, question)
            context = json.dumps(recalled, ensure_ascii=False, separators=(",", ":"))
            prompt = self.prompts.answer_prompt(question.text, context, question.category, question.annotations)
            beam_usage.calling("answer", conversation.id, question.id)
            answer = (await self.llm.complete_text(prompt)).strip()
        except Exception as error:  # noqa: BLE001 - scored 0 and counted, as upstream does
            if self.llm.stops_the_run(error):
                raise
            log(f"{question.id}: failed, scored 0 ({str(error)[:160]})", conversation.id)
            return {"questionId": question.id, "conversationId": conversation.id, "category": question.category,
                    "question": question.text, "asOf": question.as_of, "goldAnswers": question.gold_answers,
                    "error": str(error)[:500], "judge": {"method": "failed"}, "score": 0.0}
        beam_usage.calling("judge", conversation.id, question.id)
        score, verdicts = await self.scoring.score_question(question, answer)
        return {"questionId": question.id, "conversationId": conversation.id, "category": question.category,
                "question": question.text, "asOf": question.as_of, "goldAnswers": question.gold_answers,
                "recall": recalled, "answer": answer, "judge": verdicts, "score": score}

    def saved_rows(self) -> list[dict]:
        if not self.results.exists():
            return []
        return [json.loads(line) for line in self.results.read_text("utf-8").splitlines() if line.strip()]


async def write_facts(run: Run, conversations: list, writes: dict) -> dict:
    """Fact memories for each conversation, then their indexing receipts; returns per-conversation stats."""
    slots = asyncio.Semaphore(run.args.conversations_at_once)

    async def one(conversation):
        async with slots:
            started = time.monotonic()
            turn_events = {args["metadata"]["source_id"]: event_id for args, event_id in writes[conversation.id]
                           if "passage" not in args["metadata"]}
            writer = FactWriter(run, conversation, turn_events)
            facts = await writer.write()
            receipt = await asyncio.to_thread(wait_indexed, run.lobu.call, facts, run.args.index_wait_seconds, 10)
            stats = writer.stats()
            log(f"facts: {stats['memories']} memories ({stats['current']} current, {stats['retired']} retired), "
                f"{receipt['events']} certified, {time.monotonic() - started:.0f}s", conversation.id)
            return conversation.id, stats

    return dict(await asyncio.gather(*(one(c) for c in conversations)))


async def score_all(run: Run, conversations: list) -> None:
    recall_slots = asyncio.Semaphore(run.args.recalls_at_once)
    conversation_slots = asyncio.Semaphore(run.args.conversations_at_once)
    lock = asyncio.Lock()

    async def one(conversation):
        async with conversation_slots:
            started = time.monotonic()
            questions = [q for q in conversation.questions
                         if not run.args.categories or q.category in run.args.categories]
            # A task group, not gather: a run-stopping failure cancels the other questions too.
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(run.answer(conversation, q, recall_slots)) for q in questions]
            rows = [task.result() for task in tasks]
            async with lock:
                with run.results.open("a", encoding="utf-8") as stream:
                    stream.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
            mean = sum(r["score"] for r in rows) / len(rows) if rows else 0.0
            log(f"scored: mean {mean:.3f} over {len(rows)} questions in {time.monotonic() - started:.0f}s",
                conversation.id)

    async with asyncio.TaskGroup() as group:
        for conversation in conversations:
            group.create_task(one(conversation))


async def finish(run: Run, conversations: list, writes: dict) -> dict:
    """Fact memories (with --facts) and scoring share one event loop: upstream's client is per loop."""
    try:
        facts = await write_facts(run, conversations, writes) if run.args.facts else {}
        if run.args.phase in ("all", "score"):
            log(f"phase 3: scoring {len(conversations)} conversations")
            await score_all(run, conversations)
        return facts
    finally:
        await run.llm.close()
        await run.extract_llm.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream", required=True, type=Path, help="pastdotdev/benchmarks/beam checkout")
    parser.add_argument("--memory", choices=["lobu", "agent", "fts", "fusion"], default="lobu")
    parser.add_argument("--fts-dir", help="existing FTS control files (required for --memory fusion)")
    parser.add_argument("--base-url", help="disposable loopback Lobu install (--memory lobu)")
    parser.add_argument("--split", choices=["100k", "500k", "1m", "10m"], default="100k")
    parser.add_argument("--conversations", type=int, help="only the first N conversations")
    parser.add_argument("--output")
    parser.add_argument("--phase", choices=["ingest", "score", "all"], default="all")
    parser.add_argument("--write-workers", type=int, default=6)
    parser.add_argument("--conversations-at-once", type=int, default=4)
    parser.add_argument("--recalls-at-once", type=int, default=4)
    parser.add_argument("--index-wait-seconds", type=float, default=6 * 3600)
    parser.add_argument("--agent-recall", choices=["inject", "expand"], default="inject",
                        help="--memory agent: the plugin's search_memory JSON as is, or that ranking expanded by id")
    parser.add_argument("--recall-budget", type=int, default=EVIDENCE_TOKENS,
                        help="evidence tokens to fill in rank order (every mode but the plugin's own injection)")
    parser.add_argument("--as-of", choices=["end", "past"], default="end",
                        help="ask at the end of the conversation, or at past.dev's as-of moment via the memory's date bound")
    parser.add_argument("--categories", type=lambda text: set(text.split(",")),
                        help="score only these categories (comma separated)")
    parser.add_argument("--scope-tag", help="reuse an earlier Lobu run's scopes (its scope-tag.txt) without writing")
    parser.add_argument("--llm", choices=["openrouter", "codex"], default="openrouter",
                        help="answer and judge through past.dev's OpenRouter calls or a ChatGPT subscription")
    parser.add_argument("--extract-llm", choices=["openrouter", "codex"],
                        help="the model transport that writes fact memories (default: --llm)")
    parser.add_argument("--facts", action="store_true", help="write fact memories next to the turns (--memory lobu)")
    parser.add_argument("--always-guidance", action="store_true",
                        help="put every current guidance memory first in the evidence (needs a --facts load)")
    parser.add_argument("--passages", action="store_true",
                        help="also write each long turn as passage events and recall their turns (--memory lobu)")
    parser.add_argument("--passage-threshold", type=int, default=PASSAGE_THRESHOLD_CHARS,
                        help="--passages: split turns longer than this many characters")
    parser.add_argument("--passage-chars", type=int, default=PASSAGE_CHARS,
                        help="--passages: the longest passage, in characters")
    parser.add_argument("--passage-fusion", metavar="TAG",
                        help="--passages: fuse with the turns-only load at this scope tag; passage hits enter as passages")
    args = parser.parse_args()
    if (args.facts or args.always_guidance) and args.memory != "lobu":
        raise SystemExit("--facts and --always-guidance need --memory lobu")
    if args.passages and args.memory != "lobu":
        raise SystemExit("--passages needs --memory lobu")
    if args.passage_fusion and not args.passages:
        raise SystemExit("--passage-fusion needs --passages")
    if args.passages and not PASSAGE_OVERLAP_CHARS < args.passage_chars <= args.passage_threshold:
        raise SystemExit(f"--passage-chars must exceed the {PASSAGE_OVERLAP_CHARS}-character overlap "
                         "and be at most --passage-threshold")
    if args.agent_recall == "expand" and args.memory != "agent":
        raise SystemExit("--agent-recall expand needs --memory agent")
    if args.memory == "agent" and args.as_of == "past":
        raise SystemExit("--memory agent asks at the end: search_memory has no date bound")
    if args.memory in ("lobu", "fusion", "agent") and not args.base_url:
        raise SystemExit(f"--memory {args.memory} needs --base-url")
    if args.memory == "fusion" and not (args.scope_tag and args.fts_dir):
        raise SystemExit("--memory fusion reads existing loads: pass --scope-tag and --fts-dir")
    uses_openrouter = args.llm == "openrouter" if args.phase != "ingest" else False
    uses_openrouter |= args.facts and (args.extract_llm or args.llm) == "openrouter"
    if uses_openrouter and not os.environ.get("OPENROUTER_API_KEY", "").strip():
        raise SystemExit("Set OPENROUTER_API_KEY, or pass --llm codex / --extract-llm codex")

    modules = load_upstream(args.upstream)
    injects = args.memory == "agent" and args.agent_recall == "inject"
    run = Run(args, modules)
    dataset = run.dataset
    rows, revision = dataset.load_rows(args.split)
    if args.conversations:
        rows = rows[:args.conversations]
    conversations = [dataset.build_conversation(row) for row in rows]
    scored = {row["conversationId"] for row in run.saved_rows()}
    pending = [c for c in conversations if c.id not in scored]
    log(f"BEAM {args.split} (revision {revision[:12]}), scope tag {run.tag}: {len(conversations)} conversations, "
        f"{len(scored & {c.id for c in conversations})} already scored, {len(pending)} to run")

    if pending:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=args.write_workers) as pool:
            writes = dict(zip([c.id for c in pending], pool.map(run.ingest, pending)))
        log(f"phase 1: {sum(len(w) for w in writes.values())} {'events' if run.passages else 'turns'} written in "
            f"{time.monotonic() - started:.0f}s")
        started = time.monotonic()
        for conversation in pending if args.memory in ("lobu", "fusion", "agent") else []:
            receipt = wait_indexed(run.lobu.call, writes[conversation.id], args.index_wait_seconds, recheck_seconds=10)
            log(f"indexed: {receipt['events']} events certified after {time.monotonic() - started:.0f}s",
                conversation.id)
        facts = asyncio.run(finish(run, pending, writes))
        if facts:
            facts_file = run.output / "facts-stats.json"
            known = json.loads(facts_file.read_text()) if facts_file.exists() else {}
            facts_file.write_text(json.dumps({**known, **facts}, indent=2) + "\n")

    rows_out = [row for row in run.saved_rows() if row["conversationId"] in {c.id for c in conversations}]
    end_times = {c.id: dataset.utc_iso(max(m.timestamp for m in c.messages)) for c in conversations}
    summary = {
        "dataset": "BEAM", "split": args.split, "datasetRevision": revision,
        "conversations": len(conversations), "memorySystem": args.memory,
        "lobuVersion": run.lobu.version() if run.lobu else None,
        "ftsDir": str(run.fts_dir) if args.memory in ("fts", "fusion") else None,
        **run.scoring.summarize(rows_out),
        "answerModel": run.llm.MODEL, "judgeModel": run.llm.MODEL, "reasoningEffort": run.llm.REASONING_EFFORT,
        "extractionModel": (f"{codex_llm.MODEL} (ChatGPT subscription, codex exec)" if run.extract_llm is codex_llm
                            else run.llm.MODEL) if args.facts else None,
        "recall": {"tool": {"lobu": "read_knowledge search + exact expansion", "fts": "sqlite fts5 bm25",
                            "fusion": "rrf(k=60) of read_knowledge search and sqlite fts5 bm25",
                            "agent": "plugin-memory 27.0.0 replay: search_memory " + json.dumps(AGENT_RECALL)
                            if injects else "plugin-memory search_memory ranking + exact read_knowledge expansion"
                            }[args.memory],
                   "searchLimit": AGENT_RECALL["content_limit"] if injects else SEARCH_LIMIT,
                   "maxEvidenceTokens": None if injects else args.recall_budget, "tokenizer": "o200k_base",
                   "asOf": args.as_of, "categories": sorted(args.categories) if args.categories else "all",
                   **({"passageFusion": args.passage_fusion} if args.passage_fusion else {}),
                   "questionsPastDevAsksEarlier": sum(1 for c in conversations for q in c.questions
                                                      if q.as_of != end_times[c.id])},
        "upstream": {"repository": "https://github.com/pastdotdev/benchmarks", "path": "beam",
                     "revision": upstream_revision(args.upstream), "sha256": run.digests},
        "prompts": {"source": run.prompts.SOURCE_URL, "sha256": run.prompts.SOURCE_SHA256},
        **({"passages": run.passages} if run.passages else {}),
        "facts": {"written": args.facts, "alwaysGuidance": args.always_guidance,
                  "perConversation": json.loads((run.output / "facts-stats.json").read_text())
                  if (run.output / "facts-stats.json").exists() else None},
        "usage": beam_usage.totals(run.usage.path, {c.id for c in conversations},
                                   {row["conversationId"] for row in rows_out}),
        "scopeTag": run.tag, "lobuCalls": run.lobu.calls if run.lobu else 0, "harnessVersion": HARNESS_VERSION,
        "finishedAt": dataset.utc_iso(datetime.now(timezone.utc)),
    }
    (run.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", "utf-8")
    for category, value in summary["categories"].items():
        print(f"  {category:<26} {value['mean']:.3f}  ({value['questions']} questions)")
    if summary["questions"]:
        print(f"\n  mean over questions        {summary['microAverage']:.4f}  ({summary['questions']} questions)")


if __name__ == "__main__":
    main()
