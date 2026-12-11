"""Run upstream's Hermes adapters on a ChatGPT subscription instead of Azure.

For local reproduction only; the result is not an official DolphinBench
configuration:

- Hermes reaches the same model through ChatGPT's Codex backend (provider
  ``openai-codex``), whose context window is 272K rather than Azure's 1.05M.
- Hermes records subscription usage as ``included`` at $0, so reported cost is
  $0. Token usage is still recorded per response.
- Upstream's fixed Azure judge is replaced separately, with
  ``scripts/run-dolphin-full.py --judge-model codex/gpt-5.6-sol``.

Sign-in: one ChatGPT login stored in ``$DOLPHIN_HERMES_AUTH_HOME``, made with
``python -m integrations.hermes_chatgpt login --hermes-python <python>``. It runs
a Codex CLI device login into a private temporary folder, hands the tokens to
Hermes's store with Hermes's own import, and deletes the temporary copy, so
Hermes alone holds that refresh token. (Codes from Hermes's own device flow at
the pinned revision were refused by OpenAI on 2026-12-06; Codex CLI codes were
accepted.) Before each agent turn the controller refreshes
that token if it expires within two hours, under a file lock, and copies it
into the turn's container profile only. Hermes refreshes only within two
minutes of expiry, so a turn never refreshes and the single-use refresh token
stays with the controller. No token is written to the run directory.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

from harness.adapters.hermes import HermesAdapter
from harness.adapters.hermes_lobu import HermesLobuAdapter
from reference.execution import hermes_agent

CODEX_BASE_URL = 'https://chatgpt.com/backend-api/codex'
CONTEXT_LENGTH = 272_000
REFRESH_SKEW_SECONDS = 2 * 3600
AUTH_ENV = 'DOLPHIN_HERMES_AUTH_HOME'
REFRESH_SCRIPT = (
    'import json, sys\n'
    'from hermes_cli.auth import resolve_codex_runtime_credentials\n'
    'credentials = resolve_codex_runtime_credentials(refresh_if_expiring=True, refresh_skew_seconds=int(sys.argv[1]))\n'
    'print(json.dumps({"token": bool(credentials.get("api_key")), "source": credentials.get("source")}))\n'
)


def auth_home() -> Path:
    value = os.environ.get(AUTH_ENV, '')
    if not value:
        raise ValueError(f'Set {AUTH_ENV} to the folder holding the Hermes ChatGPT login')
    path = Path(value).resolve()
    if not (path / 'auth.json').is_file():
        raise ValueError(f'No Hermes login in {path}; run `python -m integrations.hermes_chatgpt login`')
    return path


def hermes_env(home: Path) -> dict:
    # An empty CODEX_HOME stops Hermes from importing (and later invalidating)
    # the Codex CLI login that the judge uses.
    return {'PATH': os.environ.get('PATH', ''), 'HOME': str(home), 'HERMES_HOME': str(home),
            'CODEX_HOME': str(home / 'no-codex-cli')}


@contextmanager
def locked(path: Path, mode):
    with (path / '.controller.lock').open('a') as handle:
        fcntl.flock(handle, mode)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def access_token_expiry(home: Path) -> float | None:
    """Expiry of the stored ChatGPT access token, read from its JWT; None if unreadable."""
    try:
        store = json.loads((home / 'auth.json').read_text())
        token = store['providers']['openai-codex']['tokens']['access_token']
        payload = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        return float(claims['exp'])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def refresh_login(python: str) -> dict:
    """Refresh the controller's token when it expires within two hours."""
    home = auth_home()
    with locked(home, fcntl.LOCK_SH):
        expiry = access_token_expiry(home)
    if expiry is not None and expiry > time.time() + REFRESH_SKEW_SECONDS:
        return {'token': True, 'refreshed': False}
    with locked(home, fcntl.LOCK_EX):
        result = subprocess.run([python, '-I', '-c', REFRESH_SCRIPT, str(REFRESH_SKEW_SECONDS)],
                                env=hermes_env(home), capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f'Hermes ChatGPT login could not be refreshed: {result.stderr.strip()[-500:]}')
    status = json.loads(result.stdout.strip().splitlines()[-1])
    expiry = access_token_expiry(home)
    if not status.get('token') or expiry is None or expiry <= time.time() + REFRESH_SKEW_SECONDS:
        raise RuntimeError('Hermes ChatGPT login has no access token valid for the next two hours')
    return {**status, 'refreshed': True}


_original_copy = hermes_agent.copy_regular_tree


def copy_with_login(source: Path, target: Path):
    """Upstream copies each turn's profile into its container payload here; add the login to that copy."""
    _original_copy(source, target)
    parts = Path(target).parts
    if len(parts) >= 5 and parts[-5:-1] == ('payload', 'output', 'home', 'profiles'):
        home = auth_home()
        with locked(home, fcntl.LOCK_SH):
            login = (home / 'auth.json').read_bytes()
        descriptor = os.open(Path(target) / 'auth.json', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(login)


class ChatGPTSubscription:
    """Mixin: point the generated profiles at ChatGPT and supply the login per turn."""

    def _use_chatgpt(self):
        for files in self.generated_templates.values():
            config = yaml.safe_load(files['config.yaml'])
            config['model'].update(provider='openai-codex', base_url=CODEX_BASE_URL, context_length=CONTEXT_LENGTH)
            files['config.yaml'] = yaml.safe_dump(config, sort_keys=False)
        hermes_agent.copy_regular_tree = copy_with_login
        auth_home()

    def identity(self):
        value = super().identity()
        value['chatgpt_subscription'] = {
            'provider': 'openai-codex', 'base_url': CODEX_BASE_URL, 'context_length': CONTEXT_LENGTH,
            'login': 'Hermes device login, refreshed by the controller', 'official': False}
        return value

    def _attempt(self, request, number):
        # prepare_reference already checked that the hermes script runs on this interpreter.
        shebang = Path(self.binary).read_text().splitlines()[0]
        refresh_login(shebang[2:].strip())
        return super()._attempt(request, number)


class HermesChatGPTAdapter(ChatGPTSubscription, HermesAdapter):
    def __init__(self, options, work_dir):
        super().__init__(options, work_dir)
        self._use_chatgpt()


class HermesLobuChatGPTAdapter(ChatGPTSubscription, HermesLobuAdapter):
    def __init__(self, options, work_dir):
        super().__init__(options, work_dir)
        self._use_chatgpt()


IMPORT_SCRIPT = (
    'from hermes_cli.auth import _import_codex_cli_tokens, _save_codex_tokens\n'
    'tokens = _import_codex_cli_tokens()\n'
    'if not tokens: raise SystemExit("The Codex CLI login left no usable tokens")\n'
    '_save_codex_tokens(tokens, tokens.get("last_refresh"))\n'
    'print("Saved the Hermes ChatGPT login.")\n'
)


def login(hermes_python: str, home: Path):
    import shutil
    import tempfile
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix='codex-login-', dir=home))
    try:
        # The Codex CLI prints the URL and code to approve in a browser.
        subprocess.run(['codex', 'login', '--device-auth'], env={**os.environ, 'CODEX_HOME': str(staging)}, check=True)
        subprocess.run([hermes_python, '-I', '-u', '-c', IMPORT_SCRIPT],
                       env={**hermes_env(home), 'CODEX_HOME': str(staging)}, check=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Manage the Hermes ChatGPT login used by the controller.')
    parser.add_argument('command', choices=['login', 'status'])
    parser.add_argument('--hermes-python', required=True, help='Python interpreter of the pinned Hermes install')
    args = parser.parse_args()
    home = Path(os.environ.get(AUTH_ENV, '')).resolve()
    if not os.environ.get(AUTH_ENV):
        parser.error(f'Set {AUTH_ENV}')
    if args.command == 'login':
        login(args.hermes_python, home)
    status = refresh_login(args.hermes_python)
    expiry = access_token_expiry(home)
    print(json.dumps({**status, 'expires_in_hours': round((expiry - time.time()) / 3600, 1) if expiry else None}))


if __name__ == '__main__':
    main()
