"""The loopback proxy that guards a rendering browser's destinations. Offline."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_network
from urllib.parse import urlsplit

import pytest

from crawler_cli.destination_policy import DestinationPolicy
from crawler_cli.destination_proxy import DestinationProxy


@asynccontextmanager
async def _guarded(host: str = "127.0.0.1"):
    """A proxy permitting only 127.0.0.1, and a target listening on *host*."""
    log: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = await reader.read(65536)
        log.append(data)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nKeep-Alive: timeout=5\r\n\r\nok")
        await writer.drain()
        writer.close()

    target = await asyncio.start_server(handle, host, 0)
    proxy = DestinationProxy(
        DestinationPolicy(allow_private_network=True, allow_networks=(ip_network("127.0.0.1/32"),))
    )
    url = urlsplit(await proxy.start())
    try:
        yield (url.hostname, url.port), target.sockets[0].getsockname()[1], log
    finally:
        await proxy.close()
        target.close()


async def _exchange(proxy: tuple, request: str) -> bytes:
    reader, writer = await asyncio.open_connection(*proxy)
    writer.write(request.encode())
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_plain_request_is_forwarded_as_a_single_exchange() -> None:
    async with _guarded() as (proxy, port, log):
        head = f"GET http://127.0.0.1:{port}/a?b=1 HTTP/1.1\r\nHost: x\r\nProxy-Connection: keep-alive\r\n\r\n"
        response = await _exchange(proxy, head)
    assert response.endswith(b"\r\n\r\nok") and b"Keep-Alive" not in response
    assert b"Connection: close" in response
    assert log[0].startswith(b"GET /a?b=1 HTTP/1.1\r\n") and b"Proxy-Connection" not in log[0]


@pytest.mark.asyncio
async def test_tunnel_reaches_a_permitted_address() -> None:
    async with _guarded() as (proxy, port, log):
        reader, writer = await asyncio.open_connection(*proxy)
        writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
        assert b"200" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.write(b"opaque")
        assert (await asyncio.wait_for(reader.read(), 5)).endswith(b"ok")
        writer.close()
    assert log == [b"opaque"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_line", ["CONNECT 127.0.0.2:{port}", "GET http://127.0.0.2:{port}/", "GET ftp://127.0.0.1:{port}/"]
)
async def test_denied_destination_receives_nothing(request_line: str) -> None:
    async with _guarded("127.0.0.2") as (proxy, port, log):
        response = await _exchange(proxy, request_line.format(port=port) + " HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 403")
    assert log == []
