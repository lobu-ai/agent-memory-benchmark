"""past.dev's model calls through an authenticated ChatGPT subscription (codex exec).

A drop-in for the upstream llm module's call surface (complete_text, complete_json,
stops_the_run, close, MODEL, REASONING_EFFORT): the same model with reasoning off,
JSON replies held to the caller's schema by --output-schema. Codex's coding-agent
instructions are replaced by a one-line neutral system prompt, and the features
that add tools are off; Codex still sends its fixed sandbox context with every
call, so scores from this transport are comparable with each other, not with
past.dev's direct OpenRouter calls.

A call that keeps failing (a usage limit, a lost login) stops the run instead of
scoring the question 0; a stopped run resumes per conversation. A reply that keeps
reaching for a tool fails only its own question, which upstream scores 0 and
counts; its events are kept under $BEAM_CODEX_DEBUG_DIR (default: the temp dir).
Every exec's reported token use goes to the run's usage log (integrations/beam_usage).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from integrations import beam_usage

MODEL = "gpt-5.6-luna"
REASONING_EFFORT = "none"
TIMEOUT_SECONDS = 180
INSTRUCTIONS = "You are a helpful assistant.\n"
TOOL_FEATURES = ("shell_tool", "unified_exec", "plugins", "apps", "browser_use", "browser_use_external",
                 "in_app_browser", "computer_use", "image_generation", "view_image", "memories", "multi_agent",
                 "goals", "hooks", "skill_search", "tool_suggest")
RETRY_DELAYS_SECONDS = (2, 8, 30)
EXTRA_CONFIG: tuple[str, ...] = ()  # more `-c key=value` settings a caller wants on every exec
SLOTS = int(os.environ.get("BEAM_CODEX_SLOTS", "6"))
_slots: dict[int, asyncio.Semaphore] = {}  # one per event loop


class CodexStop(RuntimeError):
    """The subscription refused repeatedly: the setup is wrong or exhausted, not this question."""
    status = 402


class CodexToolUse(RuntimeError):
    """The model answered this prompt with a tool call instead of text: a failure of this call only."""


def stops_the_run(error: BaseException) -> bool:
    return getattr(error, "status", None) in (401, 402, 403)


async def close() -> None:
    return None


async def _exec_once(prompt: str, schema: dict | None) -> str:
    command = os.environ.get("BENCH_CODEX_BIN", "codex")
    with TemporaryDirectory(prefix="beam-codex-") as cwd:
        instructions = Path(cwd) / "instructions.md"
        instructions.write_text(INSTRUCTIONS)
        args = [command, "exec", "--model", MODEL, "--ignore-user-config",
                *(flag for feature in TOOL_FEATURES for flag in ("--disable", feature)),
                "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "--cd", cwd,
                "-c", f'model_reasoning_effort="{REASONING_EFFORT}"',
                "-c", f'model_instructions_file="{instructions}"',
                *(part for setting in EXTRA_CONFIG for part in ("-c", setting)), "--json"]
        if schema is not None:
            path = Path(cwd) / "schema.json"
            path.write_text(json.dumps(schema))
            args += ["--output-schema", str(path)]
        process = await asyncio.create_subprocess_exec(
            *args, "-", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(prompt.encode()), TIMEOUT_SECONDS)
        except BaseException as error:  # a timeout, or a sibling's failure cancelling this call
            if process.returncode is None:
                process.kill()
            if isinstance(error, asyncio.TimeoutError):
                beam_usage.record("codex", MODEL, None)  # it may have spent tokens; none were reported
                raise RuntimeError("codex exec timed out") from None
            raise
    events = [json.loads(line) for line in stdout.decode().splitlines() if line.strip().startswith("{")]
    beam_usage.record("codex", MODEL, beam_usage.codex_tokens(
        next((event.get("usage") for event in events if event.get("type") == "turn.completed"), None)))
    if process.returncode or not any(event.get("type") == "turn.completed" for event in events):
        failure = next((event.get("error", {}).get("message") for event in reversed(events)
                        if event.get("type") == "turn.failed"), None)
        raise RuntimeError(f"codex exec failed ({process.returncode}): {failure or stderr.decode()[-300:]}")
    items = [event["item"] for event in events if event.get("type") == "item.completed"]
    # An error item is a transport notice (a rate-limited WebSocket falling back to
    # HTTPS, say), not a step of the model's: the reply that follows still counts.
    tools = sorted({item.get("type") for item in items} - {"reasoning", "agent_message", "error"})
    if tools:
        debug = Path(os.environ.get("BEAM_CODEX_DEBUG_DIR", gettempdir()))
        path = debug / f"beam-codex-tool-{hashlib.sha256(prompt.encode()).hexdigest()[:12]}.json"
        path.write_text(json.dumps({"prompt": prompt, "schema": schema, "events": events}, indent=1))
        raise CodexToolUse(f"codex exec used a tool ({', '.join(map(str, tools))}); events in {path}")
    messages = [item["text"] for item in items if item.get("type") == "agent_message"]
    if len(messages) != 1 or not messages[0].strip():
        raise RuntimeError("codex exec did not return exactly one reply")
    return messages[0]


async def _exec(prompt: str, schema: dict | None) -> str:
    slots = _slots.setdefault(id(asyncio.get_running_loop()), asyncio.Semaphore(SLOTS))
    async with slots:
        last = None
        for delay in (*RETRY_DELAYS_SECONDS, None):
            try:
                return await _exec_once(prompt, schema)
            except RuntimeError as error:
                last = error
                if delay is not None:
                    await asyncio.sleep(delay)
        if isinstance(last, CodexToolUse):
            raise last
        raise CodexStop(str(last)[:500])


async def complete_text(prompt: str) -> str:
    text = await _exec(prompt, None)
    if not text.strip():
        raise ValueError("The model returned an empty answer")
    return text


async def complete_json(prompt: str, schema: dict) -> dict:
    strict = {"type": "object", "properties": schema["properties"], "required": schema["required"],
              "additionalProperties": False}
    return json.loads(await _exec(prompt, strict))
