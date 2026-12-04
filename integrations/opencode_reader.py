"""Fresh OpenCode v2 reader. No file, network, MCP, or agent tools.

Uses existing provider authorization, but an empty global config directory and
an empty project directory. Session exports supply usage; missing usage fails.
This is a reader, not a DolphinBench submission recorder.
"""
from __future__ import annotations
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import sys

if not __package__:
    # The TypeScript harness invokes this file by absolute path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DENY = [{"action": "*", "resource": "*", "effect": "deny"}]


def parse_export(document: dict, *, allow_truncated=False) -> dict:
    info = document.get("info", {})
    if info.get("outcome") != "succeeded":
        raise ValueError("OpenCode session did not succeed")
    assistants = [m for m in document.get("messages", []) if m.get("type") == "assistant"]
    if not assistants:
        raise ValueError("OpenCode export has no assistant response")
    for message in assistants:
        if message.get("finish") not in ({"stop", "end_turn"} | ({'length'} if allow_truncated else set())):
            raise ValueError("OpenCode response was incomplete or used tools")
        if any(p.get("type") != "text" and p.get("type") != "reasoning" for p in message.get("content", [])):
            raise ValueError("Reader used a tool or unsupported content")
    tokens = info.get("tokens")
    if not isinstance(tokens, dict):
        raise ValueError("Missing OpenCode usage")
    def count(value):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("Invalid OpenCode token usage")
        return value
    # OpenCode v2 reports fresh input separately from cache read/write; output
    # excludes reasoning in v2.0.32. Use session totals, including title calls.
    cache = tokens.get("cache", {})
    prompt = count(tokens.get("input")) + count(cache.get("read", 0)) + count(cache.get("write", 0))
    output = count(tokens.get("output")) + count(tokens.get('reasoning', 0))
    cost = info.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, (float, int)) or not math.isfinite(cost) or cost < 0:
        raise ValueError("Missing or invalid OpenCode reported cost")
    text = "".join(p.get("text", "") for p in assistants[-1].get("content", []) if p.get("type") == "text")
    truncated = any(m.get('finish') == 'length' for m in assistants)
    if not text.strip() and not (allow_truncated and truncated):
        raise ValueError("OpenCode returned no text")
    return {"text": text, "usage": {"promptTokens": prompt, "completionTokens": output,
            "totalTokens": prompt + output}, "costUsd": cost,
            "sessionId": info["id"], "model": info.get("model"), 'truncated': truncated,
            "accounting": "OpenCode reported session totals; includes auxiliary calls"}


def run_reader(prompt: str, model: str, timeout: float = 120, executable: str = "opencode", artifact_dir=None) -> dict:
    if not model or timeout <= 0:
        raise ValueError("model and positive timeout required")
    with tempfile.TemporaryDirectory(prefix="memory-reader-") as directory:
        root = Path(directory)
        (root / "config").mkdir()
        system = "Answer using only the supplied evidence. Follow the requested output format."
        if artifact_dir is not None:
            artifact_dir = Path(artifact_dir).resolve()
            artifact_dir.mkdir(parents=True, exist_ok=False)
        trace = (artifact_dir if artifact_dir is not None else root) / 'http.jsonl'
        config = {"agents": {"benchmark": {"mode": "primary", "system": system, "permissions": DENY}},
            "default_agent": "benchmark", "permissions": DENY, "instructions": [], "plugins": [
                {'package': str(Path(__file__).with_name('opencode-recorder')), 'options': {
                    'trace': str(trace), 'system': system, 'message': prompt, 'bridge': {'tools': []}}}],
            "mcp": {"servers": {}}, "snapshot": False}
        path = root / "opencode.json"
        # By default XDG_DATA_HOME stays in place, so existing provider
        # credentials are used where they are. BENCH_OPENCODE_ISOLATED=1 gives
        # this process a private data directory (see integrations/opencode_env.py).
        env = {**os.environ, 'PWD': str(root), "XDG_CONFIG_HOME": str(root / "config"),
               "OPENCODE_CONFIG_DIR": str(root / "config"),
               "OPENCODE_CONFIG": str(path), "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
               "OPENCODE_DISABLE_CLAUDE_CODE": "true", "OPENCODE_DISABLE_AUTOUPDATE": "true"}
        from integrations.opencode_env import apply
        apply(env, config, root)
        path.write_text(json.dumps(config))
        env.pop("OPENCODE_CONFIG_CONTENT", None)
        env.pop("OPENCODE_CLI_CONFIG_CONTENT", None)
        env.pop("OPENCODE_SESSION_ID", None)
        runtime_version = subprocess.run([executable, "--version"], text=True,
            capture_output=True, env=env, timeout=10, check=True).stdout.strip()
        if not runtime_version.startswith("opencode v2."):
            raise ValueError("This reader requires OpenCode v2")
        result = subprocess.run([executable, "run", "--standalone", "--agent", "benchmark",
            "--model", model, "--format", "json"], input=prompt, text=True,
            capture_output=True, cwd=root, env=env, timeout=timeout)
        if artifact_dir is not None:
            (artifact_dir / 'stdout.jsonl').write_text(result.stdout)
            (artifact_dir / 'stderr.txt').write_text(result.stderr)
        events = []
        for line in result.stdout.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
        sessions = {e["sessionID"] for e in events if isinstance(e, dict) and e.get("sessionID")}
        failure = (f"OpenCode exited {result.returncode}" if result.returncode else None) or (
            "OpenCode reader failed or attempted tool use" if any(e.get("type") in {"error", "tool_use"} for e in events) else None)
        if failure:
            if artifact_dir is not None and len(sessions) == 1:
                # Keep the failed session's actual reported usage/cost as evidence.
                failed = subprocess.run([executable, "session", "export", "--standalone", sessions.pop()],
                    text=True, capture_output=True, cwd=root, env=env, timeout=timeout)
                if failed.returncode == 0:
                    (artifact_dir / 'session.json').write_text(failed.stdout)
            raise ValueError(failure)
        if len(sessions) != 1:
            raise ValueError("Missing or ambiguous OpenCode session")
        exported = subprocess.run([executable, "session", "export", "--standalone", sessions.pop()],
            text=True, capture_output=True, cwd=root, env=env, timeout=timeout, check=True)
        if artifact_dir is not None:
            (artifact_dir / 'session.json').write_text(exported.stdout)
        answer = parse_export(json.loads(exported.stdout), allow_truncated=True)
        selected = answer.get("model") or {}
        actual = f"{selected.get('providerID')}/{selected.get('id')}"
        if actual != model.split('#')[0]:
            raise ValueError("OpenCode returned a different model than requested")
        answer["runtimeVersion"] = runtime_version
        from integrations.opencode_dolphin_runtime import captured_record
        captured = [json.loads(line) for line in trace.read_text().splitlines()]
        validated = captured_record(captured, json.loads(exported.stdout), model.split('#')[0], prompt, allow_length=True)
        answer['requestSettings'] = validated['settings']
        answer['httpTrace'] = captured
        answer['accounting'] = 'Actual HTTP response usage reconciled to OpenCode session totals; title calls disabled; output includes reasoning'
        return answer


if __name__ == "__main__":
    import sys
    request = json.load(sys.stdin)
    print(json.dumps(run_reader(request["prompt"], request["model"], request.get("timeoutSeconds", 120))))
