#!/usr/bin/env python3
"""Tiny asyncio mock OpenAI-compatible upstream for benchmarks.

Usage: python3 bench/mock_upstream.py PORT DELAY_MS

Answers every POST with a fixed chat completion after sleeping DELAY_MS.
Point a provider's base_url at http://127.0.0.1:PORT/v1 with model "mock/bench".
"""
import asyncio
import json
import sys

PORT = int(sys.argv[1])
DELAY = float(sys.argv[2]) / 1000.0

BODY = json.dumps({
    "id": "mock-1",
    "object": "chat.completion",
    "model": "mock/bench",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "bench-ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
}).encode()


async def handle(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        cl = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                cl = int(line.split(b":", 1)[1].strip())
        if cl:
            await reader.readexactly(cl)
        await asyncio.sleep(DELAY)
        resp = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % len(BODY)) + BODY
        writer.write(resp)
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def main():
    server = await asyncio.start_server(handle, "127.0.0.1", PORT, backlog=4096)
    async with server:
        await server.serve_forever()


asyncio.run(main())
