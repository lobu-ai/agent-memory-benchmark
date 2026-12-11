#!/usr/bin/env python3
"""Local OpenAI-compatible reverse proxy in front of OpenCode Go.

Each memory system's extraction LLM points at this proxy, so every system uses
the same model through the same endpoint as the benchmark's reader. The proxy:

- forwards /v1/* to https://opencode.ai/inference/go/openai/v1/*;
- replaces any client Authorization header with the key read from --key-file
  (read once at startup, never logged);
- adds the x-opencode-session header OpenCode Go requires (one id per client
  TCP connection, rotated each minute) and a fixed User-Agent that Cloudflare
  accepts;
- streams the upstream response body through unbuffered, so SSE works.

Standard library only. Listen on loopback and on the Docker bridge address so
containers can reach it; never on a pod or cluster address.
"""
from __future__ import annotations

import argparse
import http.client
import json
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

UPSTREAM = "https://opencode.ai/inference/go/openai/v1"
USER_AGENT = "agent-memory-benchmark/0.1"
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "user-agent",
    "accept-encoding",
    "x-opencode-session",
}

API_KEY = ""
UP = urlsplit(UPSTREAM)
LOG_LOCK = threading.Lock()


def log(event: dict) -> None:
    event["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with LOG_LOCK:
        sys.stderr.write(json.dumps(event) + "\n")
        sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "locomo-opencode-proxy"

    def setup(self) -> None:
        super().setup()
        self.connection_id = uuid.uuid4().hex[:12]

    def log_message(self, fmt: str, *args) -> None:  # silence default access log
        return

    def session_id(self) -> str:
        return f"amb-{self.connection_id}-{int(time.time() // 60)}"

    def read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self) -> None:
        started = time.monotonic()
        path = self.path
        if path in ("/healthz", "/health"):
            self.reply(200, {"ok": True})
            return
        if not path.startswith("/v1/") and path != "/v1":
            self.reply(404, {"error": f"only /v1/* is proxied, got {path}"})
            return

        body = self.read_body()
        model = None
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    model = parsed.get("model")
            except ValueError:
                pass

        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["Authorization"] = f"Bearer {API_KEY}"
        headers["User-Agent"] = USER_AGENT
        headers["x-opencode-session"] = self.session_id()
        headers["Accept-Encoding"] = "identity"
        if body:
            headers["Content-Length"] = str(len(body))

        upstream_path = UP.path.rstrip("/") + path[len("/v1"):]
        conn = http.client.HTTPSConnection(UP.hostname, UP.port or 443, timeout=600)
        status = 0
        sent = 0
        try:
            conn.request(self.command, upstream_path, body=body or None, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            self.send_response(resp.status, resp.reason)
            length = resp.getheader("Content-Length")
            for key, value in resp.getheaders():
                if key.lower() in HOP_BY_HOP:
                    continue
                self.send_header(key, value)
            if length is not None:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                sent += len(chunk)
                if length is not None:
                    self.wfile.write(chunk)
                else:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            if length is None:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except Exception as exc:  # noqa: BLE001
            if status == 0:
                self.reply(502, {"error": f"upstream request failed: {type(exc).__name__}: {exc}"})
            else:
                self.close_connection = True
            log({"event": "error", "path": path, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            conn.close()
            log(
                {
                    "event": "request",
                    "method": self.command,
                    "path": path,
                    "model": model,
                    "status": status,
                    "bytes": sent,
                    "ms": round((time.monotonic() - started) * 1000),
                    "client": self.client_address[0],
                }
            )

    do_GET = handle_any
    do_POST = handle_any
    do_PUT = handle_any
    do_DELETE = handle_any
    do_PATCH = handle_any


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def main() -> int:
    global API_KEY
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", required=True)
    parser.add_argument(
        "--listen",
        action="append",
        required=True,
        help="host:port; repeat for several addresses",
    )
    args = parser.parse_args()
    with open(args.key_file, encoding="utf-8") as handle:
        API_KEY = handle.read().strip()
    if not API_KEY:
        raise SystemExit(f"empty key file {args.key_file}")

    servers = []
    for spec in args.listen:
        host, _, port = spec.rpartition(":")
        if host in ("", "0.0.0.0", "::", "[::]"):
            raise SystemExit(f"refusing to listen on every interface: {spec!r}")
        servers.append(Server((host, int(port)), Handler))
        log({"event": "listening", "address": spec, "upstream": UPSTREAM})
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
