"""Lobu memory provider for Hermes Agent.

Install by copying this directory to ``$HERMES_HOME/plugins/lobu/``, setting
``memory.provider: lobu`` in ``config.yaml``, writing ``$HERMES_HOME/lobu.json``
and exporting ``LOBU_API_TOKEN``. It uses only the Python standard library.

``lobu.json``::

    {"base_url": "https://lobu.example", "workspace": "acme", "agent_id": "hermes"}

Optional keys: ``auto_recall`` (true), ``auto_capture`` (true),
``max_recall_results`` (40), ``recall_chars`` (2000), ``recall_budget_chars``
(32000), ``search_results`` (20), ``api_timeout`` (30) and
``read_only`` (false).

Every completed turn is saved as one append-only Lobu event in the ``agent_id``
scope, and built-in memory additions are mirrored. Before each model call the
provider searches that scope and injects the best matches. The agent can also
call ``lobu_search``, ``lobu_read`` and ``lobu_save``. Each write is recorded in
``$HERMES_HOME/lobu/writes.jsonl`` with its event ID and exact arguments, so a
caller can confirm indexing by repeating the idempotent save.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider

try:
    from tools.registry import tool_error
except ImportError:  # outside Hermes
    def tool_error(message, **extra) -> str:
        return json.dumps({"error": str(message), **extra}, ensure_ascii=False)

try:  # Present only in a Hermes checkout carrying the DolphinBench patch.
    from agent.benchmark_memory import (
        memory_is_read_only, seed_item, seed_item_has_receipt, write_seed_receipt,
    )
except ImportError:
    memory_is_read_only = seed_item = seed_item_has_receipt = write_seed_receipt = None

logger = logging.getLogger(__name__)

SEED_RECEIPTS_ENV = "DOLPHINBENCH_LOBU_SEED_RECEIPTS"
# The public REST tools expect a named client.
CLIENT_HEADER = "lobu-cli"
DEFAULTS = {
    "base_url": "", "workspace": "", "agent_id": "hermes", "auto_recall": True,
    "auto_capture": True, "max_recall_results": 40, "recall_chars": 2000,
    "recall_budget_chars": 32000, "search_results": 20,
    "api_timeout": 30.0, "read_only": False,
}
MAX_RESULTS = 50  # search_memory returns at most 50 content results.
PREFETCH_TIMEOUT = 3.5  # Two calls must fit inside Hermes's eight-second recall budget.
TIMESTAMP = re.compile(r"\[(\d{4}-\d{2}-\d{2}(?:[T ][0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?)?)\]\s*")

RECALL_GUIDANCE = (
    "Lobu is your long-term memory of the user. Memories that match each message are added to it "
    "automatically, but that is a single search on the whole message and it can miss what the task "
    "depends on. Before you act on anything from earlier conversations (people, projects, decisions, "
    "preferences, standing rules and their exceptions, dates, numbers, commitments or exact wording), "
    "check that the memories shown state it. For each fact that is missing, unclear or contradicted, "
    "call lobu_search with one short, specific query for that fact, and search again with narrower or "
    "different words if the results do not hold it. When memories disagree, go by their dates and by "
    "the conditions they state. Use lobu_read to read a memory in full. When you write or send "
    "something that rests on these memories, carry over the specifics they give for it: who decided, "
    "owns or did it, and the exact names, dates, numbers, amounts, conditions, exceptions and outcomes, "
    "copied as the memory states them. Do not round, rename or generalize them, and do not add a "
    "detail that no memory states.")

SEARCH_SCHEMA = {
    "name": "lobu_search",
    "description": (
        "Search long-term memory in Lobu for what was said in earlier conversations. Write one "
        "short, specific query naming the person, project, decision, date, number or wording that "
        "identifies the fact you need, and call lobu_search again for each further fact. Returns "
        "the best matching dated memories with their IDs."),
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "description": "One short, specific query for one fact."},
        "limit": {"type": "integer", "description": "Maximum results, 1 to 50. Default 20."},
    }, "required": ["query"]},
}
READ_SCHEMA = {
    "name": "lobu_read",
    "description": "Read the complete text of memories by the IDs lobu_search returned.",
    "parameters": {"type": "object", "properties": {
        "ids": {"type": "array", "items": {"type": "integer"}, "description": "Memory IDs, at most 20."},
    }, "required": ["ids"]},
}
SAVE_SCHEMA = {
    "name": "lobu_save",
    "description": "Save a fact, preference or decision to long-term memory in Lobu.",
    "parameters": {"type": "object", "properties": {
        "content": {"type": "string", "description": "The memory to save, written so it stands on its own."},
    }, "required": ["content"]},
}


def load_config(hermes_home: str) -> dict:
    config = dict(DEFAULTS)
    path = Path(hermes_home) / "lobu.json"
    if path.is_file():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("lobu.json must contain a JSON object")
        config.update({key: value for key, value in saved.items() if key in DEFAULTS})
    config["base_url"] = str(config["base_url"]).rstrip("/")
    config["max_recall_results"] = max(1, min(int(config["max_recall_results"]), MAX_RESULTS))
    config["search_results"] = max(1, min(int(config["search_results"]), MAX_RESULTS))
    return config


class LobuClient:
    """The public Lobu REST tools, scoped to one workspace."""

    def __init__(self, base_url: str, workspace: str, token: str, timeout: float):
        if urllib.parse.urlsplit(base_url).scheme not in {"http", "https"}:
            raise ValueError("Lobu base_url must be an HTTP(S) URL")
        self.url = f"{base_url}/api/{urllib.parse.quote(workspace, safe='')}/"
        self.token, self.timeout = token, timeout

    def call(self, tool: str, args: dict, *, timeout: Optional[float] = None) -> dict:
        request = urllib.request.Request(
            self.url + tool, data=json.dumps(args).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token,
                     "X-Lobu-Client": CLIENT_HEADER})
        with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            raise RuntimeError(f"Lobu {tool} returned an unexpected response")
        return result


class LobuMemoryProvider(MemoryProvider):
    def __init__(self):
        self._config = dict(DEFAULTS)
        self._client: Optional[LobuClient] = None
        self._home = ""
        self._session_id = ""
        self._turns = 0
        self._narrative_time: Optional[str] = None
        self._write_enabled = True
        self._lock = threading.Lock()
        self._threads: List[threading.Thread] = []

    @property
    def name(self) -> str:
        return "lobu"

    def is_available(self) -> bool:
        return bool(os.environ.get("LOBU_API_TOKEN", "").strip())

    def unavailable_reason(self) -> str:
        return "Set LOBU_API_TOKEN and write lobu.json with base_url, workspace and agent_id."

    def get_config_schema(self):
        return [
            {"key": "api_token", "description": "Lobu API token", "secret": True,
             "required": True, "env_var": "LOBU_API_TOKEN"},
            {"key": "base_url", "description": "Lobu server URL", "required": True},
            {"key": "workspace", "description": "Lobu workspace slug", "required": True},
            {"key": "agent_id", "description": "Memory scope for this agent", "default": "hermes"},
        ]

    def save_config(self, values, hermes_home):
        path = Path(hermes_home) / "lobu.json"
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        saved.update({key: value for key, value in values.items() if key in DEFAULTS})
        path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")

    def initialize(self, session_id: str, **kwargs) -> None:
        self._home = kwargs.get("hermes_home") or os.environ.get("HERMES_HOME", "")
        self._session_id, self._turns, self._narrative_time = session_id, 0, None
        self._config = load_config(self._home)
        self._write_enabled = kwargs.get("agent_context", "") not in {"cron", "flush", "subagent"}
        self._client = None
        token = os.environ.get("LOBU_API_TOKEN", "").strip()
        if token and self._config["base_url"] and self._config["workspace"]:
            self._client = LobuClient(self._config["base_url"], self._config["workspace"], token,
                                      float(self._config["api_timeout"]))
        else:
            logger.warning("Lobu memory is inactive: lobu.json needs base_url and workspace")

    # -- state -------------------------------------------------------------

    def on_turn_start(self, turn_number: int, message: str, **kwargs) -> None:
        # A dated message sets the time for every save in its turn, including
        # built-in memory mirrors and explicit saves.
        stamp = TIMESTAMP.match((message or "").strip())
        if stamp:
            self._narrative_time = stamp.group(1)

    def _read_only(self) -> bool:
        if self._config["read_only"] or os.environ.get("LOBU_MEMORY_READ_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
        return bool(memory_is_read_only and memory_is_read_only("lobu"))

    def _can_write(self) -> bool:
        return bool(self._client and self._write_enabled and not self._read_only())

    @property
    def _scope(self) -> str:
        return str(self._config["agent_id"])

    # -- reads -------------------------------------------------------------

    def _search(self, query: str, limit: int, *, timeout: Optional[float] = None) -> List[dict]:
        """Rank through public search, then read the complete text of each hit."""
        hits = self._client.call("search_memory", {
            "query": query, "agent_id": self._scope, "include_content": True,
            "include_public_catalogs": False, "include_connections": False,
            "content_limit": limit, "limit": limit}, timeout=timeout).get("content") or []
        ids = [hit["id"] for hit in hits if isinstance(hit.get("id"), int)]
        scores = {hit["id"]: hit.get("match_score", hit.get("similarity")) for hit in hits if hit.get("id") in ids}
        rows = {row["id"]: row for row in self._read(ids, timeout=timeout)}
        return [{**rows[i], "score": scores[i]} for i in ids if i in rows]

    def _read(self, ids: List[int], *, timeout: Optional[float] = None) -> List[dict]:
        if not ids:
            return []
        rows = self._client.call("read_knowledge", {
            "content_ids": ids, "agent_id": self._scope, "limit": len(ids)}, timeout=timeout).get("content") or []
        memories = []
        for row in rows:
            metadata = row.get("metadata") or {}
            text = row.get("payload_text") or row.get("text_content") or ""
            # Never show the agent a memory from another scope.
            if metadata.get("agent_id") != self._scope or not text:
                continue
            memories.append({"id": row["id"], "text": text,
                             "occurred_at": row.get("occurred_at") or metadata.get("narrative_time")})
        return memories

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not self._client or not self._config["auto_recall"] or not (query or "").strip():
            return ""
        try:
            memories = self._search(query[:2000], self._config["max_recall_results"], timeout=PREFETCH_TIMEOUT)
        except Exception:
            logger.warning("Lobu recall failed", exc_info=True)
            return ""
        if not memories:
            return ""
        cap, budget = int(self._config["recall_chars"]), int(self._config["recall_budget_chars"])
        lines = ["## Lobu memory",
                 "Saved memories that match this message, best match first, each with its date. This is one "
                 "search on the whole message, so a detail the task depends on may be missing: use lobu_search "
                 "for it, and lobu_read for the full text of an ID."]
        used = sum(len(line) + 1 for line in lines)
        for memory in memories:
            text = memory["text"] if len(memory["text"]) <= cap else memory["text"][:cap] + " …"
            when = f" ({str(memory['occurred_at'])[:10]})" if memory.get("occurred_at") else ""
            line = f"- [{memory['id']}]{when} {text}"
            # Keep rank order: stop at the first memory that does not fit.
            if used + len(line) + 1 > budget and len(lines) > 2:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    # -- writes ------------------------------------------------------------

    def _save(self, content: str, kind: str, key: str, *, occurred_at: Optional[str] = None,
              seed_item_id: Optional[str] = None) -> int:
        metadata = {"agent_id": self._scope, "source": "hermes", "kind": kind, "session_id": self._session_id}
        if seed_item_id:
            metadata["seed_item_id"] = seed_item_id
        args = {"content": content, "semantic_type": "note" if kind == "turn" else "fact", "metadata": metadata,
                "idempotency_key": hashlib.sha256(f"{self._scope}:{kind}:{key}".encode()).hexdigest()}
        occurred_at = occurred_at or self._narrative_time
        if occurred_at:
            args["occurred_at"] = occurred_at.replace(" ", "T")
        saved = self._client.call("save_memory", args)
        if not isinstance(saved.get("id"), int):
            raise RuntimeError("Lobu did not return a durable event ID")
        ledger = Path(self._home) / "lobu" / "writes.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event_id": saved["id"], "created": saved.get("created"), "args": args},
                                    sort_keys=True) + "\n")
        return saved["id"]

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "") -> None:
        # Hermes calls this on its serialized background worker, so the save runs
        # here and is finished when the worker drains.
        if not self._can_write() or not self._config["auto_capture"]:
            return
        user, assistant = (user_content or "").strip(), (assistant_content or "").strip()
        if not user:
            return
        seed = seed_item(SEED_RECEIPTS_ENV) if seed_item else None
        if seed and seed_item_has_receipt(SEED_RECEIPTS_ENV, "lobu"):
            return
        self._turns += 1
        stamp = TIMESTAMP.match(user)
        if stamp:
            self._narrative_time = stamp.group(1)
        content = f"User: {user}" + (f"\n\nAssistant: {assistant}" if assistant else "")
        key = seed[1] if seed else f"{session_id or self._session_id}:{self._turns}"
        event_id = self._save(content, "turn", key, occurred_at=stamp.group(1) if stamp else None,
                              seed_item_id=seed[1] if seed else None)
        if seed:
            write_seed_receipt(SEED_RECEIPTS_ENV, "lobu", details={
                "agent_id": self._scope, "event_id": event_id, "hermes_session_id": self._session_id})

    def on_memory_write(self, action: str, target: str, content: str) -> None:
        text = (content or "").strip()
        if action != "add" or not text or not self._can_write():
            return

        def run():
            try:
                self._save(text, "builtin_memory", f"{target}:{text}")
            except Exception:
                logger.warning("Lobu could not mirror a built-in memory write", exc_info=True)

        thread = threading.Thread(target=run, name="lobu-memory-write")
        self._threads.append(thread)
        thread.start()

    def shutdown(self) -> None:
        for thread in self._threads:
            thread.join(timeout=float(self._config["api_timeout"]))
        self._threads = []

    # -- model-facing surface ----------------------------------------------

    def system_prompt_block(self) -> str:
        if not self._client:
            return ""
        if self._read_only():
            return ("# Lobu memory\n" + RECALL_GUIDANCE)
        return ("# Lobu memory\nConversations are saved automatically. " + RECALL_GUIDANCE +
                " Use lobu_save to save a fact, preference or decision worth keeping.")

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        if self._read_only():
            return [SEARCH_SCHEMA, READ_SCHEMA]
        return [SEARCH_SCHEMA, READ_SCHEMA, SAVE_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if not self._client:
            return tool_error("Lobu memory is not configured")
        try:
            if tool_name == "lobu_search":
                query = str(args.get("query") or "").strip()
                if not query:
                    return tool_error("query is required")
                limit = max(1, min(int(args.get("limit") or self._config["search_results"]), MAX_RESULTS))
                return json.dumps({"results": self._search(query, limit)}, ensure_ascii=False)
            if tool_name == "lobu_read":
                ids = [value for value in args.get("ids") or [] if isinstance(value, int)][:20]
                if not ids:
                    return tool_error("ids must be a list of memory IDs")
                return json.dumps({"memories": self._read(ids)}, ensure_ascii=False)
            if tool_name == "lobu_save":
                if not self._can_write():
                    return tool_error("Lobu memory is read-only in this session.")
                content = str(args.get("content") or "").strip()
                if not content:
                    return tool_error("content is required")
                return json.dumps({"saved": True, "id": self._save(content, "explicit", f"{self._session_id}:{content}")})
        except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as exc:
            return tool_error(f"Lobu request failed: {exc}")
        return tool_error(f"Unknown tool: {tool_name}")


def register(ctx) -> None:
    ctx.register_memory_provider(LobuMemoryProvider())
