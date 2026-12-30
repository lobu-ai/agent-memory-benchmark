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
  turn's time as occurred_at (stored_time: past.dev spaces a conversation's turns
  one microsecond apart, Lobu keeps milliseconds, so they are one millisecond
  apart here, in the same order and on the same day);
- wait: every event has a completed public indexing receipt (adapters/lobu_ready);
- recall: one public read_knowledge search with the question for `note` events,
  the turns (the same hybrid ranking search_memory returns), then exact
  read_knowledge expansion by id, filled in rank order into the same 8,000-token evidence budget past.dev asks
  its own recall for.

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

`--memory fts` is the reference control: the same turns in one SQLite FTS5 file
per conversation (integrations/event_store, BM25 over the question's words),
filled into the same budget with the same item shape. It is not a product.

`--llm codex` sends the same model's answer and judge calls through an authenticated ChatGPT subscription
instead (integrations/codex_llm). Scores from the two transports are comparable
within a transport, not across them.

Every model call's token use, as its transport reports it, is appended to
usage.jsonl in the output directory, and summary.json totals it per call kind
(integrations/beam_usage). A resumed run counts each call once.

A rerun into the same output directory resumes from its saved rows: a
conversation with rows is not asked again. run-settings.json records what those
rows were scored with, under summary.json's names (the Lobu version and build,
the models, the recall block, the scope tag, the harness version), and a resume
with other settings is refused. A directory from before that record is read
from its summary.json, and refused if it has no recall block. A setting a
directory does not record, or that this runner no longer has, counts as
LEGACY_SETTINGS gives it, the only behaviour there was.

By default every question is asked over the whole conversation (BEAM's own
protocol). past.dev asks knowledge_update questions as of the update turn
instead; the summary counts those questions. `--as-of past` asks each question
at past.dev's moment through the memory's own date bound: read_knowledge
`until` for Lobu, an occurred_at bound for the control. The moment is the time of
the turn past.dev asks at, mapped by stored_time like every turn.

    python integrations/beam_lobu.py --upstream ../pastdev-benchmarks/beam \
        --base-url http://localhost:8941 --split 100k
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import math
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
from integrations.beam_time import stored_iso, stored_time  # noqa: E402
from integrations import beam_usage, codex_llm  # noqa: E402
from integrations.event_store import EventStore  # noqa: E402

HARNESS_VERSION = "beam-lobu-2"
UPSTREAM_MODULES = ("dataset.py", "exabase_prompts.py", "llm.py", "scoring.py", "log.py")
EVIDENCE_TOKENS = 8_000  # past_api.RECALL_MAX_TOKENS
SEARCH_LIMIT = 50  # search_memory's content_limit ceiling (past.dev asks for up to 100)
MIN_TRUNCATED_TOKENS = 200
SETTINGS_FILE = "run-settings.json"
# A setting an older harness did not have, or this one no longer has: the only behaviour without it.
LEGACY_SETTINGS = {"lobuBuild": None, "extractionModel": None, "recall.evidence": "turns", "recall.asOf": "end",
                   "recall.categories": "all", "recall.claimLimit": None, "facts.written": False,
                   "facts.alwaysGuidance": False, "claims.written": False}

# @lobu/plugin-memory 27.0.0, replayed by --memory agent.
AGENT_CAPTURE_HEADER = ("Conversation excerpts, not a full transcript. "
                        "Use the original conversation transcript as primary evidence.")
AGENT_EXCERPT_CHARS = 800
AGENT_RECALL = {"include_content": True, "content_limit": 6, "include_connections": False, "limit": 3}
AGENT_RECALL_QUERY_CHARS = 2_000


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

    def call(self, tool: str, args: dict, attempts: int = 5, deadline: float = math.inf):
        """`deadline` is a time.monotonic() moment after which no request starts, waits or is retried."""
        with self._lock:
            self.calls += 1
        for attempt in range(1, attempts + 1):
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError(f"Lobu {tool} did not finish before the deadline")
            request = urllib.request.Request(
                f"{self.base}/api/{self.org}/{tool}", data=json.dumps(args).encode(),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token,
                         "X-Lobu-Client": "lobu-cli"})
            try:
                with urllib.request.urlopen(request, timeout=min(300, left)) as response:
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:500]
                # Writes carry idempotency keys and reads have no side effects.
                if (exc.code < 500 and exc.code != 429) or attempt == attempts:
                    raise RuntimeError(f"Lobu {tool} failed ({exc.code}): {body}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == attempts:
                    raise RuntimeError(f"Lobu {tool} request failed: {exc}") from exc
            time.sleep(max(0, min(2 * attempt, deadline - time.monotonic())))

    def version(self) -> str | None:
        try:
            with urllib.request.urlopen(f"{self.base}/health", timeout=10) as response:
                return json.load(response).get("version")
        except Exception:  # noqa: BLE001 - informational only
            return None


# --- the run ----------------------------------------------------------------------------------

def resumed_at(row: dict, message) -> None:
    """A ledger row is resumed only if it stored the turn at the time this harness stores it."""
    if row["args"]["occurred_at"] != stored_iso(message.timestamp):
        raise RuntimeError(f"ledger row for {message.message_id} stores occurred_at {row['args']['occurred_at']}, "
                           f"not {stored_iso(message.timestamp)}: it is an older load; ingest a fresh one")


def flattened(settings: dict, prefix: str = "") -> dict:
    """{"recall": {"asOf": ...}} as {"recall.asOf": ...}, the names a refusal quotes."""
    flat = {}
    for key, value in settings.items():
        if isinstance(value, dict):
            flat.update(flattened(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def check_resume(output: Path, settings: dict) -> None:
    """Rows in one output directory come from one set of settings: refuse a resume with others, then record them."""
    record, results = output / SETTINGS_FILE, output / "results.jsonl"
    if results.exists() and results.read_text("utf-8").strip():
        if record.exists():
            source, recorded = SETTINGS_FILE, json.loads(record.read_text("utf-8"))
        else:
            summary_file = output / "summary.json"
            source = "summary.json"
            recorded = json.loads(summary_file.read_text("utf-8")) if summary_file.exists() else {}
            if not isinstance(recorded.get("recall"), dict):
                raise SystemExit(f"{output} holds scored rows, but neither {SETTINGS_FILE} nor a summary.json recall "
                                 "block says what they were scored with: pass --output for a new directory")
        recorded = flattened(recorded)
        current = flattened(json.loads(json.dumps(settings)))
        unknown = [name for name in current if name not in recorded and name not in LEGACY_SETTINGS]
        if unknown:
            raise SystemExit(f"{output}/{source} does not record {', '.join(unknown)} for its scored rows: "
                             "pass --output for a new directory")
        names = list(current) + [name for name in LEGACY_SETTINGS if name in recorded and name not in current]
        then = {name: recorded.get(name, LEGACY_SETTINGS.get(name)) for name in names}
        now = {name: current.get(name, LEGACY_SETTINGS.get(name)) for name in names}
        changed = [f"{name} {then[name]!r} there, {now[name]!r} now" for name in names if then[name] != now[name]]
        if changed:
            raise SystemExit(f"{output} holds rows scored with other settings ({'; '.join(changed)}, per {source}): "
                             "pass --output for a new directory, or resume with the recorded settings")
    record.write_text(json.dumps(settings, indent=2) + "\n", "utf-8")


def log(message: str, conversation: str | None = None) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"{stamp} {'[' + conversation + '] ' if conversation else ''}{message}", flush=True)


class Run:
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
        self.output = Path(args.output or ROOT / f"results/beam-{args.memory}-{args.split}")
        self.output.mkdir(parents=True, exist_ok=True)
        self.results = self.output / "results.jsonl"
        tag_file = self.output / "scope-tag.txt"
        self.tag = args.scope_tag or (tag_file.read_text().strip() if tag_file.exists()
                                      else datetime.now(timezone.utc).strftime("%m%d-%H%M%S"))
        self.lobu = Lobu(args.base_url) if args.memory in ("lobu", "agent") else None
        self.settings = self.scoring_settings()
        check_resume(self.output, self.settings)  # before this run writes anything here
        tag_file.write_text(self.tag)
        self.usage = beam_usage.open_log(self.output / "usage.jsonl")
        self.ledger_dir = self.output / "ledger"
        self.ledger_dir.mkdir(exist_ok=True)
        self.fts_dir = self.output / "fts"
        import tiktoken
        self.encoding = tiktoken.get_encoding("o200k_base")

    def scoring_settings(self) -> dict:
        """What a scored row depends on besides its question, as summary.json names it."""
        args = self.args
        injects = args.memory == "agent" and args.agent_recall == "inject"
        return {
            "split": args.split, "memorySystem": args.memory,
            "lobuVersion": self.lobu.version() if self.lobu else None, "lobuBuild": args.lobu_build,
            "answerModel": self.llm.MODEL, "reasoningEffort": self.llm.REASONING_EFFORT,
            "recall": {"tool": {"lobu": "read_knowledge search + exact expansion",
                                "fts": "sqlite fts5 bm25",
                                "agent": "plugin-memory 27.0.0 replay: search_memory " + json.dumps(AGENT_RECALL)
                                if injects else "plugin-memory search_memory ranking + exact read_knowledge expansion"
                                }[args.memory],
                       "searchLimit": AGENT_RECALL["content_limit"] if injects else SEARCH_LIMIT,
                       "maxEvidenceTokens": None if injects else args.recall_budget, "tokenizer": "o200k_base",
                       "asOf": args.as_of, "categories": sorted(args.categories) if args.categories else "all"},
            "scopeTag": self.tag, "harnessVersion": HARNESS_VERSION,
        }

    def scope(self, conversation_id: str) -> str:
        return f"beam-{self.args.split}-{self.tag}-{conversation_id}"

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
            # The time Lobu stores, so only ranking differs.
            store.append(message.message_id, message.content, {
                "occurred_at": stored_iso(message.timestamp), "source_id": message.message_id,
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
                done[row["args"]["metadata"]["source_id"]] = row
        scope = self.scope(conversation.id)
        writes = []
        with ledger.open("a") as stream:
            for message in conversation.messages:
                if message.message_id in done:
                    row = done[message.message_id]
                    resumed_at(row, message)
                    writes.append((row["args"], row["event_id"]))
                    continue
                args = {
                    "content": message.content,
                    "author": message.author,
                    "semantic_type": "note",
                    "occurred_at": stored_iso(message.timestamp),
                    "metadata": {"agent_id": scope, "source_id": message.message_id, "role": message.role,
                                 "author": message.author, "speaker": message.author,
                                 "session_id": message.session_id, "label": conversation.title},
                    "idempotency_key": hashlib.sha256(f"{scope}:{message.message_id}".encode()).hexdigest(),
                }
                saved = self.lobu.call("save_memory", args)
                if not isinstance(saved, dict) or not isinstance(saved.get("id"), int):
                    raise RuntimeError(f"save_memory returned no event id: {str(saved)[:300]}")
                stream.write(json.dumps({"event_id": saved["id"], "args": args}) + "\n")
                stream.flush()
                writes.append((args, saved["id"]))
        log(f"{len(writes)} turns written ({len(done)} already in the ledger)", conversation.id)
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
                    resumed_at(row, message)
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
                    "occurred_at": stored_iso(message.timestamp),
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
        return self.agent_items(conversation, question)

    def until(self, question) -> str | None:
        return stored_iso(question.as_of) if self.args.as_of == "past" else None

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
        search = {"query": question.text, "agent_id": scope, "limit": SEARCH_LIMIT, "min_similarity": 0.3,
                  "semantic_type": "note"}  # the turns, whatever else the scope holds
        if self.until(question):
            search["until"] = self.until(question)
        return self.expanded(scope, [hit["id"] for hit in self.lobu.call("read_knowledge", search).get("content", [])])

    def agent_items(self, conversation, question) -> list[dict]:
        """The plugin's own search_memory ranking at its result ceiling, expanded by id."""
        scope = self.scope(conversation.id)
        search = {"query": bounded_recall_query(question.text), "agent_id": scope,
                  **AGENT_RECALL, "content_limit": SEARCH_LIMIT}
        return self.expanded(scope, [hit["id"] for hit in self.lobu.call("search_memory", search).get("content", [])])

    def expanded(self, scope: str, ids: list[int]) -> list[dict]:
        if len(set(ids)) != len(ids):
            raise RuntimeError("Lobu search returned duplicate event ids")
        if not ids:
            return []
        # An id read returns each id's whole supersede chain (so stale links resolve);
        # keep exactly the ids the search ranked.
        expanded = self.lobu.call("read_knowledge", {"content_ids": ids, "agent_id": scope, "limit": 2000})
        rows = {row["id"]: row for row in expanded.get("content", []) if row["id"] in set(ids)}
        if set(rows) != set(ids):
            raise RuntimeError("Lobu expansion omitted ranked event ids")
        return [self.item(rows[event_id], scope) for event_id in ids]

    @staticmethod
    def item(row: dict, scope: str) -> dict:
        meta = row.get("metadata") or {}
        if meta.get("agent_id") != scope:
            raise RuntimeError("Lobu returned an event outside the conversation scope")
        if row.get("payload_truncated") or row.get("attachments_truncated"):
            raise RuntimeError("Lobu exact expansion was truncated")
        content = row.get("payload_text") or row.get("text_content") or ""
        return {"eventId": row["id"], "occurredAt": row.get("occurred_at"), "sourceId": meta.get("source_id"),
                "role": meta.get("role"), "author": row.get("author_name") or meta.get("author"), "content": content}

    def recall(self, conversation, question) -> dict:
        if self.args.memory == "agent" and self.args.agent_recall == "inject":  # the plugin's JSON result, as is
            return self.lobu.call("search_memory", {"query": bounded_recall_query(question.text),
                                                    "agent_id": self.scope(conversation.id), **AGENT_RECALL})
        rows = self.ranked_items(conversation, question)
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


async def finish(run: Run, conversations: list) -> None:
    """Scoring in one event loop that closes upstream's client after it: the client is per loop."""
    try:
        if run.args.phase in ("all", "score"):
            log(f"phase 3: scoring {len(conversations)} conversations")
            await score_all(run, conversations)
    finally:
        await run.llm.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream", required=True, type=Path, help="pastdotdev/benchmarks/beam checkout")
    parser.add_argument("--memory", choices=["lobu", "agent", "fts"], default="lobu")
    parser.add_argument("--base-url", help="disposable loopback Lobu install (--memory lobu)")
    parser.add_argument("--split", choices=["100k", "500k", "1m", "10m"], default="100k")
    parser.add_argument("--conversations", type=int, help="only the first N conversations")
    parser.add_argument("--conversation-ids", type=lambda text: text.split(","),
                        help="only these conversations (comma separated ids), for a slice that is not the first N")
    parser.add_argument("--output")
    parser.add_argument("--phase", choices=["ingest", "score", "all"], default="all")
    parser.add_argument("--write-workers", type=int, default=6)
    parser.add_argument("--conversations-at-once", type=int, default=4)
    parser.add_argument("--recalls-at-once", type=int, default=4)
    parser.add_argument("--index-wait-seconds", type=float, default=6 * 3600)
    parser.add_argument("--agent-recall", choices=["inject", "expand"], default="inject",
                        help="--memory agent: the plugin's search_memory JSON as is, or that ranking expanded by id")
    parser.add_argument("--lobu-build",
                        help="the Lobu build under test, recorded in summary.json, when its version does not name it "
                             "(a patched or unreleased build, or a changed service)")
    parser.add_argument("--recall-budget", type=int, default=EVIDENCE_TOKENS,
                        help="evidence tokens to fill in rank order (every mode but the plugin's own injection)")
    parser.add_argument("--as-of", choices=["end", "past"], default="end",
                        help="ask at the end of the conversation, or at past.dev's as-of moment via the memory's date bound")
    parser.add_argument("--categories", type=lambda text: set(text.split(",")),
                        help="score only these categories (comma separated)")
    parser.add_argument("--scope-tag", help="reuse an earlier Lobu run's scopes (its scope-tag.txt) without writing")
    parser.add_argument("--llm", choices=["openrouter", "codex"], default="openrouter",
                        help="answer and judge through past.dev's OpenRouter calls or a ChatGPT subscription")
    args = parser.parse_args()
    if args.agent_recall == "expand" and args.memory != "agent":
        raise SystemExit("--agent-recall expand needs --memory agent")
    if args.memory == "agent" and args.as_of == "past":
        raise SystemExit("--memory agent asks at the end: search_memory has no date bound")
    if args.memory in ("lobu", "agent") and not args.base_url:
        raise SystemExit(f"--memory {args.memory} needs --base-url")
    uses_openrouter = args.llm == "openrouter" and args.phase != "ingest"
    if uses_openrouter and not os.environ.get("OPENROUTER_API_KEY", "").strip():
        raise SystemExit("Set OPENROUTER_API_KEY, or pass --llm codex")

    modules = load_upstream(args.upstream)
    run = Run(args, modules)
    dataset = run.dataset
    rows, revision = dataset.load_rows(args.split)
    if args.conversations:
        rows = rows[:args.conversations]
    conversations = [dataset.build_conversation(row) for row in rows]
    if args.conversation_ids:
        unknown = set(args.conversation_ids) - {c.id for c in conversations}
        if unknown:
            raise SystemExit(f"--conversation-ids: no conversation {', '.join(sorted(unknown))} in this selection")
        conversations = [c for c in conversations if c.id in set(args.conversation_ids)]
    for conversation in conversations:
        turns = conversation.messages
        if ([m.message_id for m in sorted(turns, key=lambda m: m.timestamp)]
                != [m.message_id for m in sorted(turns, key=lambda m: stored_time(m.timestamp))]
                or any(stored_time(m.timestamp).date() != m.timestamp.date() for m in turns)):
            raise SystemExit(f"conversation {conversation.id}: millisecond turn times would reorder it or move a day")
    scored = {row["conversationId"] for row in run.saved_rows()}
    pending = [c for c in conversations if c.id not in scored]
    log(f"BEAM {args.split} (revision {revision[:12]}), scope tag {run.tag}: {len(conversations)} conversations, "
        f"{len(scored & {c.id for c in conversations})} already scored, {len(pending)} to run")

    if pending:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=args.write_workers) as pool:
            writes = dict(zip([c.id for c in pending], pool.map(run.ingest, pending)))
        log(f"phase 1: {sum(len(w) for w in writes.values())} turns written in {time.monotonic() - started:.0f}s")
        started = time.monotonic()
        for conversation in pending if args.memory in ("lobu", "agent") else []:
            receipt = wait_indexed(run.lobu.call, writes[conversation.id], args.index_wait_seconds, recheck_seconds=10)
            log(f"indexed: {receipt['events']} events certified after {time.monotonic() - started:.0f}s",
                conversation.id)
        asyncio.run(finish(run, pending))

    rows_out = [row for row in run.saved_rows() if row["conversationId"] in {c.id for c in conversations}]
    end_times = {c.id: dataset.utc_iso(max(m.timestamp for m in c.messages)) for c in conversations}
    settings = run.settings
    summary = {
        "dataset": "BEAM", "split": args.split, "datasetRevision": revision,
        "conversations": len(conversations), "memorySystem": args.memory,
        "lobuVersion": settings["lobuVersion"], "lobuBuild": settings["lobuBuild"],
        "ftsDir": str(run.fts_dir) if args.memory == "fts" else None,
        **run.scoring.summarize(rows_out),
        "answerModel": settings["answerModel"], "judgeModel": run.llm.MODEL,
        "reasoningEffort": settings["reasoningEffort"],
        "recall": {**settings["recall"],
                   "questionsPastDevAsksEarlier": sum(1 for c in conversations for q in c.questions
                                                      if q.as_of != end_times[c.id])},
        "upstream": {"repository": "https://github.com/pastdotdev/benchmarks", "path": "beam",
                     "revision": upstream_revision(args.upstream), "sha256": run.digests},
        "prompts": {"source": run.prompts.SOURCE_URL, "sha256": run.prompts.SOURCE_SHA256},
        "usage": beam_usage.totals(run.usage.path, {c.id for c in conversations},
                                   {row["conversationId"] for row in rows_out}),
        "scopeTag": run.tag, "lobuCalls": run.lobu.calls if run.lobu else 0, "harnessVersion": HARNESS_VERSION,
        # When the last scored row was written, so a summary rewritten later without scoring keeps the run's time.
        "finishedAt": dataset.utc_iso(datetime.fromtimestamp(run.results.stat().st_mtime, timezone.utc)
                                      if run.results.exists() else datetime.now(timezone.utc)),
    }
    (run.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", "utf-8")
    for category, value in summary["categories"].items():
        print(f"  {category:<26} {value['mean']:.3f}  ({value['questions']} questions)")
    if summary["questions"]:
        print(f"\n  mean over questions        {summary['microAverage']:.4f}  ({summary['questions']} questions)")


if __name__ == "__main__":
    main()
