#!/usr/bin/env python3
"""TCP proxy exposing llama-server (127.0.0.1:8091, loopback-only by design)
on the podman bridge gateway so containers (e.g. n8n) can reach it, without
widening llama-server's own bind. Mirrors react_server.py's JARVIS_BIND_EXTRA
convention: the extra address is the podman bridge gateway, not LAN-routable.
"""
import asyncio
import os

TARGET_HOST = "127.0.0.1"
TARGET_PORT = int(os.environ.get("LLAMA_PORT", "8091"))
LISTEN_HOST = os.environ.get("JARVIS_BIND_EXTRA", "").strip()
LISTEN_PORT = TARGET_PORT


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
    except OSError:
        writer.close()
        return
    await asyncio.gather(
        pipe(reader, upstream_writer),
        pipe(upstream_reader, writer),
    )


async def main() -> None:
    if not LISTEN_HOST:
        print("[LLAMA-PROXY] JARVIS_BIND_EXTRA not set, nothing to do")
        return
    server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT)
    print(f"[LLAMA-PROXY] {LISTEN_HOST}:{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
