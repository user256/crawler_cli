"""The loopback proxy that guards a rendering browser's destinations. Offline."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from contextlib import asynccontextmanager
from ipaddress import ip_network
from urllib.parse import urlsplit

import pytest

from crawler_cli import destination_proxy
from crawler_cli.destination_policy import DestinationPolicy
from crawler_cli.destination_proxy import CHECK_URL, PRIME_URL, DestinationProxy

_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nKeep-Alive: timeout=5\r\n\r\nok"


@asynccontextmanager
async def _guarded(host: str = "127.0.0.1", reply: bytes | None = _OK):
    """A proxy permitting only 127.0.0.1, and a target listening on *host*.

    A target whose *reply* is ``None`` never answers.
    """
    log: list[bytes] = []
    held: list[asyncio.StreamWriter] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        log.append(await reader.read(65536))
        held.append(writer)
        if reply is None:
            return
        writer.write(reply)
        await writer.drain()
        writer.close()

    target = await asyncio.start_server(handle, host, 0)
    proxy = DestinationProxy(
        DestinationPolicy(allow_private_network=True, allow_networks=(ip_network("127.0.0.1/32"),))
    )
    url = urlsplit(await proxy.start())
    try:
        yield proxy, (url.hostname, url.port), target.sockets[0].getsockname()[1], log
    finally:
        await asyncio.wait_for(proxy.close(), 5)
        for writer in held:
            writer.close()
        target.close()


def _login(password: str) -> str:
    return "Proxy-Authorization: Basic " + base64.b64encode(f"probe:{password}".encode()).decode() + "\r\n"


async def _exchange(address: tuple, request: str) -> bytes:
    reader, writer = await asyncio.open_connection(*address)
    writer.write(request.encode())
    try:
        await writer.drain()
        return await asyncio.wait_for(reader.read(), 5)
    except ConnectionError:
        return b""
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_plain_request_is_forwarded_as_a_single_exchange_without_the_secret() -> None:
    async with _guarded() as (proxy, address, port, log):
        head = f"GET http://127.0.0.1:{port}/a?b=1 HTTP/1.1\r\nHost: x\r\nProxy-Connection: keep-alive\r\n"
        response = await _exchange(address, head + _login(proxy.password) + "\r\n")
        assert not proxy.limit_counts
    assert response.endswith(b"\r\n\r\nok") and b"Keep-Alive" not in response
    assert b"Connection: close" in response
    assert log[0].startswith(b"GET /a?b=1 HTTP/1.1\r\n")
    assert b"Proxy-" not in log[0] and proxy.password.encode() not in log[0]


@pytest.mark.asyncio
async def test_tunnel_reaches_a_permitted_address() -> None:
    async with _guarded() as (proxy, address, port, log):
        reader, writer = await asyncio.open_connection(*address)
        writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{_login(proxy.password)}\r\n".encode())
        assert b"200" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.write(b"opaque")
        assert (await asyncio.wait_for(reader.read(), 5)).endswith(b"ok")
        writer.close()
    assert log == [b"opaque"]


@pytest.mark.asyncio
@pytest.mark.parametrize("login", ["", _login("guess"), "Proxy-Authorization: Basic \xe9\r\n"])
@pytest.mark.parametrize("request_line", ["CONNECT 127.0.0.1:{port}", "GET http://127.0.0.1:{port}/"])
async def test_a_client_without_the_secret_reaches_nothing(login: str, request_line: str) -> None:
    async with _guarded() as (_proxy, address, port, log):
        response = await _exchange(address, request_line.format(port=port) + f" HTTP/1.1\r\n{login}\r\n")
    assert response.startswith(b"HTTP/1.1 407")
    assert log == []


@pytest.mark.asyncio
async def test_each_run_has_its_own_secret() -> None:
    policy = DestinationPolicy()
    assert DestinationProxy(policy).password != DestinationProxy(policy).password


@pytest.mark.asyncio
async def test_login_urls_are_answered_without_a_connection() -> None:
    async with _guarded() as (proxy, address, _port, log):
        login = _login(proxy.password)
        assert b" 200 " in await _exchange(address, f"GET {PRIME_URL} HTTP/1.1\r\n{login}\r\n")
        assert b" 401 " in await _exchange(address, f"GET {CHECK_URL} HTTP/1.1\r\n{login}\r\n")
        assert proxy.secret_offered is False
        leaked = login + login.removeprefix("Proxy-")
        await _exchange(address, f"GET {CHECK_URL} HTTP/1.1\r\n{leaked}\r\n")
        assert proxy.secret_offered is True
    assert log == []


@pytest.mark.asyncio
async def test_a_site_cannot_ask_for_the_proxy_secret() -> None:
    challenge = b'HTTP/1.1 407 x\r\nProxy-Authenticate: Basic realm="x"\r\n\r\n'
    async with _guarded(reply=challenge) as (proxy, address, port, _log):
        head = f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\n{_login(proxy.password)}\r\n"
        response = await _exchange(address, head)
    assert response.startswith(b"HTTP/1.1 502") and b"Proxy-Authenticate" not in response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_line", ["CONNECT 127.0.0.2:{port}", "GET http://127.0.0.2:{port}/", "GET ftp://127.0.0.1:{port}/"]
)
async def test_denied_destination_receives_nothing(request_line: str) -> None:
    async with _guarded("127.0.0.2") as (proxy, address, port, log):
        head = request_line.format(port=port) + f" HTTP/1.1\r\n{_login(proxy.password)}\r\n"
        response = await _exchange(address, head)
        assert not proxy.limit_counts
    assert response.startswith(b"HTTP/1.1 403")
    assert log == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bound,value,request_text,hit",
    [
        (
            "MAX_HEAD_BYTES",
            200,
            "GET http://127.0.0.1:{port}/ HTTP/1.1\r\nX: " + "a" * 400 + "\r\n{login}\r\n",
            "head_size",
        ),
        ("HEAD_TIMEOUT", 0.1, "GET http://127.0.0.1:{port}/ HTTP/1.1\r\n", "head_timeout"),
        (
            "MAX_REQUEST_BYTES",
            5,
            "POST http://127.0.0.1:{port}/ HTTP/1.1\r\nContent-Length: 6\r\n{login}\r\nabcdef",
            "body_size",
        ),
        ("MAX_RESPONSE_BYTES", 1, "GET http://127.0.0.1:{port}/ HTTP/1.1\r\n{login}\r\n", "body_size"),
        (
            "IDLE_TIMEOUT",
            0.1,
            "POST http://127.0.0.1:{port}/ HTTP/1.1\r\nContent-Length: 6\r\n{login}\r\nab",
            "idle_timeout",
        ),
    ],
)
async def test_every_bound_is_recorded(
    monkeypatch: pytest.MonkeyPatch, bound: str, value: float, request_text: str, hit: str
) -> None:
    monkeypatch.setattr(destination_proxy, bound, value)
    async with _guarded() as (proxy, address, port, _log):
        await _exchange(address, request_text.format(port=port, login=_login(proxy.password)))
        assert proxy.limit_counts == {hit: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("tunnel", [False, True])
async def test_an_unanswered_request_times_out(monkeypatch: pytest.MonkeyPatch, tunnel: bool) -> None:
    monkeypatch.setattr(destination_proxy, "TUNNEL_IDLE_TIMEOUT" if tunnel else "IDLE_TIMEOUT", 0.1)
    async with _guarded(reply=None) as (proxy, address, port, _log):
        login = _login(proxy.password)
        if tunnel:
            head = f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{login}\r\nhello"
        else:
            head = f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\n{login}\r\n"
        await _exchange(address, head)
        assert proxy.limit_counts == {"idle_timeout": 1}


@pytest.mark.asyncio
async def test_a_quiet_tunnel_the_server_has_answered_is_closed_without_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(destination_proxy, "TUNNEL_IDLE_TIMEOUT", 0.2)
    async with _guarded(reply=None) as (proxy, address, port, log):

        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(await reader.read(100))
            await reader.read()

        echo = await asyncio.start_server(answer, "127.0.0.1", 0)
        port = echo.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection(*address)
        writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{_login(proxy.password)}\r\n".encode())
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"hello")
        await reader.readexactly(5)
        writer.write(b"ack")
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        echo.close()
        assert not proxy.limit_counts


def test_a_tunnel_outlasts_every_wait_of_a_render() -> None:
    assert destination_proxy.TUNNEL_IDLE_TIMEOUT >= 4 * destination_proxy.IDLE_TIMEOUT


@pytest.mark.asyncio
async def test_an_unused_connection_is_closed_without_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A browser's spare connection loses no request, however long the render takes."""
    monkeypatch.setattr(destination_proxy, "HEAD_TIMEOUT", 0.05)
    monkeypatch.setattr(destination_proxy, "IDLE_TIMEOUT", 0.2)
    async with _guarded() as (proxy, address, _port, _log):
        reader, writer = await asyncio.open_connection(*address)
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        assert not proxy.limit_counts


@pytest.mark.asyncio
async def test_rejected_connections_are_counted_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(destination_proxy, "MAX_CONNECTIONS", 0)
    async with _guarded() as (proxy, address, _port, _log):
        for _ in range(200):
            await _exchange(address, "")
        assert proxy.limit_counts == {"connections": 200}
        grown = [name for name, value in vars(proxy).items() if isinstance(value, (list, dict, set)) and len(value) > 8]
        assert grown == []


@pytest.mark.asyncio
async def test_connections_are_capped_and_close_leaves_no_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(destination_proxy, "MAX_CONNECTIONS", 2)
    before = asyncio.all_tasks()
    async with _guarded(reply=None) as (proxy, address, port, log):
        held = [await asyncio.open_connection(*address)]
        tunnel = await asyncio.open_connection(*address)
        tunnel[1].write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{_login(proxy.password)}\r\n".encode())
        await tunnel[0].readuntil(b"\r\n\r\n")
        held.append(tunnel)
        assert await _exchange(address, "GET http://x/ HTTP/1.1\r\n\r\n") == b""
        assert proxy.limit_counts == {"connections": 1}
        await asyncio.wait_for(proxy.close(), 5)
        for reader, writer in held:
            with contextlib.suppress(ConnectionError):
                assert await asyncio.wait_for(reader.read(), 5) == b""
            writer.close()
    await asyncio.sleep(0.05)
    assert asyncio.all_tasks() - before == set()
