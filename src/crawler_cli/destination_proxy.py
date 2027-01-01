"""A loopback forward proxy that applies the destination guard to a browser.

Playwright's request interception is not called again for a server redirect hop,
so it cannot guard where an iframe or other subresource ends up. A proxy sees
every connection the browser opens, including redirect hops, frames in other
processes, workers and WebSockets. Each connection goes to the address that was
checked, so a name cannot resolve differently between the check and the connect.

It checks destinations only; scope and robots admission stay with the caller.
"""

from __future__ import annotations

import asyncio
import contextlib
from urllib.parse import urlsplit

from .destination_policy import (
    DestinationPolicy,
    DestinationRejection,
    normalize_destination_url,
    resolve_destination,
    select_permitted_address,
)

_MAX_HEAD_BYTES = 256 * 1024
_HOP_HEADERS = ("connection:", "proxy-connection:", "keep-alive:")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def _first_of(*pipes: asyncio.Task) -> None:
    try:
        await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in pipes:
            task.cancel()
        await asyncio.gather(*pipes, return_exceptions=True)


def _closing_head(lines: list[str]) -> bytes:
    """A message head limited to this one exchange."""
    kept = [line for line in lines if line and not line.lower().startswith(_HOP_HEADERS)]
    return ("\r\n".join([*kept, "Connection: close"]) + "\r\n\r\n").encode("latin-1")


class DestinationProxy:
    def __init__(self, policy: DestinationPolicy) -> None:
        self.policy = policy
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> str:
        """Listen on an ephemeral loopback port and return the proxy URL."""
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=_MAX_HEAD_BYTES)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._server = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass  # a broken or unusable exchange is simply closed
        finally:
            self._tasks.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        lines = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
        tunnel = method == "CONNECT"

        async def refuse(status: str) -> None:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()

        try:
            _url, hostname, port = normalize_destination_url(f"https://{target}/" if tunnel else target)
            address = select_permitted_address(await resolve_destination(hostname, port), self.policy)
        except DestinationRejection:
            await refuse("403 Forbidden")
            return
        try:
            upstream_reader, upstream = await asyncio.open_connection(address, port, limit=_MAX_HEAD_BYTES)
        except OSError:
            await refuse("502 Bad Gateway")
            return
        try:
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await _first_of(
                    asyncio.create_task(_pipe(reader, upstream)), asyncio.create_task(_pipe(upstream_reader, writer))
                )
                return
            headers = lines[1:]
            names = {line.split(":", 1)[0].lower(): line.split(":", 1)[-1].strip() for line in headers if line}
            if "transfer-encoding" in names:
                await refuse("501 Not Implemented")
                return
            parts = urlsplit(target)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            upstream.write(_closing_head([f"{method} {path} {version}", *headers]))
            remaining = int(names.get("content-length") or 0)
            while remaining > 0:
                chunk = await reader.read(min(remaining, 65536))
                if not chunk:
                    return
                upstream.write(chunk)
                remaining -= len(chunk)
            await upstream.drain()
            # The browser must not reuse this connection: a later request on it would skip the check.
            response = (await upstream_reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            writer.write(_closing_head(response))
            await _first_of(asyncio.create_task(_pipe(upstream_reader, writer)), asyncio.create_task(reader.read()))
        finally:
            upstream.close()
