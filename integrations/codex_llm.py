"""past.dev's model calls through an authenticated ChatGPT subscription (codex exec).

A drop-in for the upstream llm module's call surface (complete_text, complete_json,
stops_the_run, close, MODEL, REASONING_EFFORT): the same model with reasoning off,
JSON replies held to the caller's schema by --output-schema. Codex's coding-agent
instructions are replaced by a one-line neutral system prompt, and the features
that add tools are off; Codex still sends its fixed sandbox context with every
call, so scores from this transport are comparable with each other, not with
past.dev's direct OpenRouter calls.

A call that keeps failing (a usage limit, a lost login) stops the run instead of
scoring the question 0; a stopped run resumes per conversation.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

MODEL = "gpt-5.6-luna"
REASONING_EFFORT = "none"
TIMEOUT_SECONDS = 180
INSTRUCTIONS = "You are a helpful assistant.\n"
TOOL_FEATURES = ("shell_tool", "unified_exec", "plugins", "apps", "browser_use", "browser_use_external",
                 "in_app_browser", "computer_use", "image_generation", "view_image", "memories", "multi_agent",
                 "goals", "hooks", "skill_search", "tool_suggest")
RETRY_DELAYS_SECONDS = (2, 8, 30)
SLOTS = int(os.environ.get("BEAM_CODEX_SLOTS", "6"))
_slots: dict[int, asyncio.Semaphore] = {}  # one per event loop


class CodexStop(RuntimeError):
    """The subscription refused repeatedly: the setup is wrong or exhausted, not this question."""
    status = 402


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
                "-c", f'model_instructions_file="{instructions}"', "--json"]
        if schema is not None:
            path = Path(cwd) / "schema.json"
            path.write_text(json.dumps(schema))
            args += ["--output-schema", str(path)]
        process = await asyncio.create_subprocess_exec(
            *args, "-", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(prompt.encode()), TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("codex exec timed out")
    events = [json.loads(line) for line in stdout.decode().splitlines() if line.strip().startswith("{")]
    if process.returncode or not any(event.get("type") == "turn.completed" for event in events):
        failure = next((event.get("error", {}).get("message") for event in reversed(events)
                        if event.get("type") == "turn.failed"), None)
        raise RuntimeError(f"codex exec failed ({process.returncode}): {failure or stderr.decode()[-300:]}")
    items = [event["item"] for event in events if event.get("type") == "item.completed"]
    if any(item.get("type") not in ("reasoning", "agent_message") for item in items):
        raise RuntimeError("codex exec used a tool")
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
