"""Private loopback transport for the supplied DolphinBench mock MCP only."""
import asyncio
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import sys
import threading

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(apps):
    async with AsyncExitStack() as stack:
        read, write = await stack.enter_async_context(stdio_client(StdioServerParameters(
            command=apps['command'], args=apps['args'], env=apps['env'])))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        catalogue = await session.list_tools()
        names = {t.name for t in catalogue.tools}
        loop = asyncio.get_running_loop()
        token = secrets.token_urlsafe(32)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.headers.get('Authorization') != 'Bearer ' + token:
                    self.send_error(403)
                    return
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if body['name'] not in names:
                        raise ValueError('Tool is outside supplied mock catalogue')
                    result = asyncio.run_coroutine_threadsafe(session.call_tool(body['name'], body['arguments']), loop).result(120)
                    payload = json.dumps(result.model_dump(mode='json')).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception:
                    self.send_error(500, 'Mock MCP call failed')

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'token': token,
            'tools': [t.model_dump(mode='json') for t in catalogue.tools]}), flush=True)
        try:
            await asyncio.to_thread(sys.stdin.read)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    asyncio.run(main(json.loads(sys.stdin.readline())))
