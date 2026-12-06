#!/usr/bin/env python3
"""Forward the pod's Docker bridge address to the loopback-only Lobu server.

Agent containers reach Lobu at http://<bridge>:<port>; nothing outside the pod
can, since the bridge address exists only inside it. Lobu itself keeps its
default loopback bind. Usage: lobu-bridge.py <bridge-ip> <port>
"""
import asyncio
import sys


async def pipe(reader, writer):
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def handle(client_reader, client_writer, port):
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection('127.0.0.1', port)
    except OSError:
        client_writer.close()
        return
    await asyncio.gather(pipe(client_reader, upstream_writer), pipe(upstream_reader, client_writer))


async def main(host, port):
    server = await asyncio.start_server(lambda r, w: handle(r, w, port), host, port)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1], int(sys.argv[2])))
