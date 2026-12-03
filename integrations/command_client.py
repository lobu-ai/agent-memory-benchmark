"""Bounded, serialized client for the repository's existing JSONL adapters."""
import json
import os
import selectors
import subprocess
import tempfile
import threading


class CommandClient:
    def __init__(self, argv, timeout=180):
        if not isinstance(argv, list) or not argv or not all(isinstance(v, str) for v in argv):
            raise ValueError('argv must be a non-empty string array')
        self.errors = tempfile.TemporaryFile()
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.errors, bufsize=0)
        self.timeout = timeout
        self.lock = threading.Lock()
        self.sequence = 0
        self.buffer = b''

    def call(self, action, payload):
        with self.lock:
            self.sequence += 1
            request_id = self.sequence
            data = (json.dumps({'id': request_id, 'action': action, 'payload': payload}) + '\n').encode()
            self.process.stdin.write(data)
            self.process.stdin.flush()
            import time
            deadline = time.monotonic() + self.timeout
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                while b'\n' not in self.buffer:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        self.close()
                        raise TimeoutError(f'Command adapter {action} timed out')
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError(f'Command adapter exited during {action}')
                    self.buffer += chunk
                    if len(self.buffer) > 16_000_000:
                        self.close()
                        raise ValueError('Command adapter response exceeded limit')
            line, self.buffer = self.buffer.split(b'\n', 1)
            response = json.loads(line)
            if response.get('id') != request_id or response.get('ok') is not True:
                raise RuntimeError(f'Command adapter {action} failed (request {request_id})')
            return response.get('result')

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout, self.errors):
            stream.close()
