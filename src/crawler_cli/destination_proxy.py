"""A loopback forward proxy that applies the destination guard to a browser.

Playwright's request interception is not called again for a server redirect hop,
so it cannot guard where an iframe or other subresource ends up. A proxy sees
every connection the browser opens, including redirect hops, frames in other
processes, workers and WebSockets. Each connection goes to the address that was
checked, so a name cannot resolve differently between the check and the connect.

Only a client holding the per-run secret is served. Connections, sizes and
waits are bounded; ``limit_counts`` counts every time a bound was reached, so a
render that lost something to one is not reported as measured.

It checks destinations only; scope and robots admission stay with the caller.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import secrets
from collections import Counter
from collections.abc import Callable
from urllib.parse import urlsplit

from .destination_policy import (
    DestinationPolicy,
    DestinationRejection,
    normalize_destination_url,
    resolve_destination,
    select_permitted_address,
)

USERNAME = "probe"
# Answered here, never resolved: the first lets the browser authenticate, the
# second checks that it does not offer the secret to a site asking for a login.
PRIME_URL = "http://probe-proxy-prime.invalid/"
CHECK_URL = "http://probe-proxy-check.invalid/"

MAX_CONNECTIONS = 128
MAX_HEAD_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 30.0
# Far longer than a render waits for anything, so a request still pending when a
# tunnel is closed has already left its render unsettled.
TUNNEL_IDLE_TIMEOUT = 120.0

_HOP_HEADERS = ("connection:", "proxy-connection:", "keep-alive:", "proxy-authorization:", "proxy-authenticate:")


def _closing_head(lines: list[str]) -> bytes:
    """A message head limited to this one exchange."""
    kept = [line for line in lines if line and not line.lower().startswith(_HOP_HEADERS)]
    return ("\r\n".join([*kept, "Connection: close"]) + "\r\n\r\n").encode("latin-1")


class _LimitReached(Exception):
    pass


class _Relay:
    """One client's traffic: bounded bytes each way, backpressure and an idle limit."""

    def __init__(self) -> None:
        self.last_active = asyncio.get_running_loop().time()
        self.client_sent = False
        self.server_sent = False

    async def send(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        writer.write(data)
        try:
            await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
        except TimeoutError:
            raise _LimitReached("idle_timeout") from None

    async def pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, limit: int, *, from_server: bool
    ) -> None:
        total = 0
        while data := await reader.read(65536):
            total += len(data)
            if total > limit:
                raise _LimitReached("body_size")
            self.last_active = asyncio.get_running_loop().time()
            if from_server:
                self.server_sent = True
            else:
                self.client_sent = True
            await self.send(writer, data)

    async def until_first_ends(
        self, *pipes: asyncio.Task, idle: float, unanswered: Callable[[], bool] = lambda: True
    ) -> None:
        """Wait for either direction to finish, or for both to go quiet."""
        try:
            while True:
                quiet = asyncio.get_running_loop().time() - self.last_active
                done, _ = await asyncio.wait(pipes, timeout=max(idle - quiet, 0), return_when=asyncio.FIRST_COMPLETED)
                if done:
                    for task in done:
                        task.result()
                    return
                if asyncio.get_running_loop().time() - self.last_active >= idle:
                    if unanswered():
                        raise _LimitReached("idle_timeout")
                    return
        finally:
            for task in pipes:
                task.cancel()
            await asyncio.gather(*pipes, return_exceptions=True)


class DestinationProxy:
    def __init__(self, policy: DestinationPolicy) -> None:
        self.policy = policy
        self.password = secrets.token_urlsafe(32)
        self._authorization = b"Basic " + base64.b64encode(f"{USERNAME}:{self.password}".encode())
        # Counters only: a hostile page or local process can hit a bound endlessly.
        self.limit_counts: Counter[str] = Counter()
        self.secret_offered: bool | None = None
        """Whether the login check saw the secret; ``None`` until it has run."""
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> str:
        """Listen on an ephemeral loopback port and return the proxy URL."""
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=MAX_HEAD_BYTES)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def close(self) -> None:
        if self._server is None:
            return
        server, self._server = self._server, None
        server.close()
        while self._tasks:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.difference_update(tasks)

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Not a coroutine, so a task is tracked before close() could miss it.
        if self._server is None:
            writer.transport.abort()
            return
        if len(self._tasks) >= MAX_CONNECTIONS:
            self.limit_counts["connections"] += 1
            writer.transport.abort()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda _: writer.close())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except _LimitReached as exc:
            self.limit_counts[str(exc)] += 1
            writer.transport.abort()
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass  # a broken or unusable exchange is simply closed
        except asyncio.CancelledError:
            writer.transport.abort()
            raise

    async def _head(self, reader: asyncio.StreamReader, timeout: float, slow: str, first: bytes = b"") -> list[str]:
        try:
            head = first + await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        except TimeoutError:
            raise _LimitReached(slow) from None
        except asyncio.LimitOverrunError:
            raise _LimitReached("head_size") from None
        if len(head) > MAX_HEAD_BYTES:
            raise _LimitReached("head_size")
        return head.decode("latin-1").split("\r\n")

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        relay = _Relay()
        # A browser opens spare connections it may never use; those lose nothing.
        try:
            first = await asyncio.wait_for(reader.read(1), IDLE_TIMEOUT)
        except TimeoutError:
            return
        if not first:
            return
        lines = await self._head(reader, HEAD_TIMEOUT, "head_timeout", first)
        method, target, version = lines[0].split(" ", 2)
        headers = lines[1:]
        names = {line.split(":", 1)[0].lower(): line.split(":", 1)[-1].strip() for line in headers if line}
        tunnel = method == "CONNECT"

        async def reply(status: str, extra: str = "") -> None:
            head = f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n"
            await relay.send(writer, head.encode())

        if not hmac.compare_digest(names.get("proxy-authorization", "").encode("latin-1"), self._authorization):
            await reply("407 Proxy Authentication Required", 'Proxy-Authenticate: Basic realm="probe"\r\n')
            return
        if target == PRIME_URL:
            await reply("200 OK", "Content-Type: text/html\r\n")
            return
        if target == CHECK_URL:
            offered = names.get("authorization", "").encode("latin-1") == self._authorization
            self.secret_offered = bool(self.secret_offered) or offered
            await reply("401 Unauthorized", 'WWW-Authenticate: Basic realm="probe-check"\r\n')
            return
        try:
            _url, hostname, port = normalize_destination_url(f"https://{target}/" if tunnel else target)
            answers = await asyncio.wait_for(resolve_destination(hostname, port), CONNECT_TIMEOUT)
            address = select_permitted_address(answers, self.policy)
            upstream_reader, upstream = await asyncio.wait_for(
                asyncio.open_connection(address, port, limit=MAX_HEAD_BYTES), CONNECT_TIMEOUT
            )
        except DestinationRejection:
            await reply("403 Forbidden")
            return
        except TimeoutError:
            self.limit_counts["connect_timeout"] += 1
            await reply("504 Gateway Timeout")
            return
        except OSError:
            await reply("502 Bad Gateway")
            return
        try:
            if tunnel:
                await relay.send(writer, b"HTTP/1.1 200 Connection established\r\n\r\n")
                # A tunnel is opaque: once the server has spoken, silence is ordinary
                # keep-alive (the browser holds such connections for itself too).
                await relay.until_first_ends(
                    asyncio.create_task(relay.pipe(reader, upstream, MAX_REQUEST_BYTES, from_server=False)),
                    asyncio.create_task(relay.pipe(upstream_reader, writer, MAX_RESPONSE_BYTES, from_server=True)),
                    idle=TUNNEL_IDLE_TIMEOUT,
                    unanswered=lambda: relay.client_sent and not relay.server_sent,
                )
                return
            if "transfer-encoding" in names:
                self.limit_counts["chunked_request"] += 1
                await reply("501 Not Implemented")
                return
            remaining = int(names.get("content-length") or 0)
            if remaining > MAX_REQUEST_BYTES:
                self.limit_counts["body_size"] += 1
                await reply("413 Content Too Large")
                return
            parts = urlsplit(target)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            await relay.send(upstream, _closing_head([f"{method} {path} {version}", *headers]))
            while remaining > 0:
                try:
                    chunk = await asyncio.wait_for(reader.read(min(remaining, 65536)), IDLE_TIMEOUT)
                except TimeoutError:
                    raise _LimitReached("idle_timeout") from None
                if not chunk:
                    return
                await relay.send(upstream, chunk)
                remaining -= len(chunk)
            # The browser must not reuse this connection: a later request on it would skip the check.
            response = await self._head(upstream_reader, IDLE_TIMEOUT, "idle_timeout")
            if response[0].split(" ")[1:2] == ["407"]:
                # Only this proxy may ask for the proxy secret.
                await reply("502 Bad Gateway")
                return
            await relay.send(writer, _closing_head(response))
            relay.last_active = asyncio.get_running_loop().time()
            # The server closes after this one reply, so silence means it is unfinished.
            await relay.until_first_ends(
                asyncio.create_task(relay.pipe(upstream_reader, writer, MAX_RESPONSE_BYTES, from_server=True)),
                asyncio.create_task(reader.read()),
                idle=IDLE_TIMEOUT,
            )
        finally:
            upstream.close()
