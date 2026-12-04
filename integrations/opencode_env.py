"""Opt-in per-process OpenCode isolation for concurrent benchmark sessions.

OpenCode keeps sessions in one local SQLite database per data directory.
Many concurrent `opencode run` processes sharing it fail with "Failed to execute
statement". With BENCH_OPENCODE_ISOLATED=1 each process gets a private data
directory inside its own temporary root, and the existing OpenCode Go API key
is passed to it through the environment only. The key is read from the
operator's own OpenCode auth file on the same machine at call time; it is
never written to disk, logged, captured (request headers are not recorded) or
put into model input.
"""
from __future__ import annotations
import json
import os
from pathlib import Path

KEY_ENV = 'BENCH_OPENCODE_GO_KEY'


def isolated() -> bool:
    return os.environ.get('BENCH_OPENCODE_ISOLATED') == '1'


def apply(env: dict, config: dict, root: Path) -> None:
    """Mutate a child environment and generated OpenCode config in place."""
    if not isolated():
        return
    data = Path(root) / 'data'
    data.mkdir(exist_ok=True)
    env['XDG_DATA_HOME'] = str(data)
    if not env.get(KEY_ENV):
        auth = Path(os.environ.get('BENCH_OPENCODE_AUTH_FILE', Path.home() / '.local/share/opencode/auth.json'))
        entry = json.loads(auth.read_text()).get('opencode-go') or {}
        if entry.get('type') != 'api' or not entry.get('key'):
            raise RuntimeError('Isolated OpenCode needs an existing OpenCode Go API login')
        env[KEY_ENV] = entry['key']
    config.setdefault('provider', {}).setdefault('opencode-go', {}).setdefault('options', {})['apiKey'] = '{env:' + KEY_ENV + '}'
