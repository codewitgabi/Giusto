"""Custom addresses must not lead into the server's own network."""

import asyncio
import json

import httpx2
import pytest

from api.v1.models import Provider
from api.v1.services.providers import (
    Access,
    ErrorCode,
    Message,
    ModelCall,
    ProviderError,
)
from api.v1.services.providers import network
from api.v1.services.providers.network import AddressNotAllowed, PublicTransport
from api.v1.services.providers.service import ProviderService
from api.v1.utils.config import config

CALL = ModelCall(model="local", messages=[Message(role="user", content="hi")])


@pytest.fixture
async def service(monkeypatch):
    """The real service and network, as these tests call only this computer."""
    monkeypatch.setattr(
        ProviderService, "_custom_transport", lambda self: PublicTransport()
    )
    real = ProviderService()
    yield real
    await real.close()


@pytest.fixture
async def local_server():
    """A small HTTP server on this computer, which counts its visitors."""
    visits = []
    options = {"headers": "", "body": None}

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        visits.append(head.decode())
        answer = {
            "id": "c",
            "object": "chat.completion",
            "created": 1,
            "model": "local",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "hello"},
                }
            ],
        }
        body = options["body"] or json.dumps(answer).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + options["headers"].encode()
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        try:
            await writer.drain()
        except ConnectionError:
            pass
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    server.visits, server.options = visits, options
    server.port = server.sockets[0].getsockname()[1]
    yield server
    server.close()


def _access(server, scheme="http", host="127.0.0.1") -> Access:
    return Access(Provider.CUSTOM, "key", f"{scheme}://{host}:{server.port}/v1")


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
async def test_this_computer_cant_be_called(service, local_server, scheme, host):
    access = _access(local_server, scheme, host)
    for attempt in (service.call(CALL, access), service.check_key(access)):
        with pytest.raises(ProviderError) as caught:
            await attempt
        assert caught.value.code is ErrorCode.ADDRESS_NOT_ALLOWED
        assert not caught.value.retryable
    assert local_server.visits == []


async def test_it_can_when_the_servers_owner_allows_it(
    service, local_server, monkeypatch
):
    monkeypatch.setattr(config, "ALLOW_PRIVATE_ADDRESSES", True)
    access = _access(local_server)
    await service.check_key(access)
    answer = await service.call(CALL, access)
    assert answer.text == "hello"
    assert answer.tokens is None
    assert len(local_server.visits) == 2


async def test_a_name_that_leads_inside_is_refused(monkeypatch, local_server):
    """Even if it also leads somewhere public, as it could change between calls."""

    async def lead(host, port, **options):
        return [(2, 1, 6, "", (ip, port)) for ip in ("93.184.216.34", "127.0.0.1")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lead)
    async with httpx2.AsyncClient(transport=PublicTransport()) as http:
        with pytest.raises(AddressNotAllowed):
            await http.get(f"https://inside.example:{local_server.port}/")
    assert local_server.visits == []


async def test_an_address_that_never_answers_doesnt_block_the_others(
    service, local_server, monkeypatch
):
    async def lead(host, port, **options):
        return [(23, 1, 6, "", (ip, port)) for ip in ("fd12::1", "fd12::2")] + [
            (2, 1, 6, "", ("127.0.0.1", port))
        ]

    connect = network.httpcore2.AnyIOBackend.connect_tcp

    async def connect_tcp(self, host, port, timeout=None, *args):
        if host.startswith("fd12"):
            await asyncio.sleep(timeout)
            raise network.httpcore2.ConnectTimeout
        return await connect(self, host, port, timeout, *args)

    monkeypatch.setattr(config, "ALLOW_PRIVATE_ADDRESSES", True)
    monkeypatch.setattr(network, "NEXT_ADDRESS_SECONDS", 0.1)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lead)
    monkeypatch.setattr(network.httpcore2.AnyIOBackend, "connect_tcp", connect_tcp)
    async with asyncio.timeout(5):
        # IPv4 gets its turn second, and not after every IPv6 address.
        assert network._alternate(["fd12::1", "fd12::2", "127.0.0.1"]) == [
            "fd12::1",
            "127.0.0.1",
            "fd12::2",
        ]
        answer = await service.call(CALL, _access(local_server, host="both.example"))
    assert answer.text == "hello"


async def test_a_huge_or_compressed_answer_is_cut_off(
    service, local_server, monkeypatch
):
    monkeypatch.setattr(config, "ALLOW_PRIVATE_ADDRESSES", True)
    monkeypatch.setattr(network, "MAX_RESPONSE_BYTES", 1000)
    local_server.options["body"] = b" " * 2000
    with pytest.raises(ProviderError):
        await service.call(CALL, _access(local_server))

    local_server.options.update(body=b"x", headers="Content-Encoding: gzip\r\n")
    with pytest.raises(ProviderError):
        await service.call(CALL, _access(local_server))


@pytest.mark.parametrize(
    "address, public, private",
    [
        ("93.184.216.34", True, True),
        ("2606:4700::1111", True, True),
        ("127.0.0.1", False, True),
        ("10.1.2.3", False, True),
        ("172.16.0.1", False, True),
        ("192.168.1.1", False, True),
        ("100.64.0.1", False, True),
        ("0.0.0.0", False, True),
        ("::1", False, True),
        ("fd12::1", False, True),
        ("224.0.0.1", False, True),
        ("::ffff:10.0.0.1", False, True),
        ("64:ff9b::a00:1", False, True),
        ("2002:a00:1::", False, True),
        # Cloud servers find their own credentials at these.
        ("169.254.169.254", False, False),
        ("::ffff:169.254.169.254", False, False),
        ("fe80::1", False, False),
        ("fd00:ec2::254", False, False),
        ("100.100.100.200", False, False),
        ("168.63.129.16", False, False),
        ("192.0.0.192", False, False),
        ("fd20:ce::254", False, False),
        ("64:ff9b::a9fe:a9fe", False, False),
        ("2002:a9fe:a9fe::", False, False),
        ("::a9fe:a9fe", False, False),
    ],
)
def test_which_addresses_can_be_called(monkeypatch, address, public, private):
    assert network.may_call(address) is public
    monkeypatch.setattr(config, "ALLOW_PRIVATE_ADDRESSES", True)
    assert network.may_call(address) is private


@pytest.mark.parametrize("custom", [True, False])
async def test_no_call_waits_for_another_to_free_a_connection(monkeypatch, custom):
    """The wait would count towards its response time."""
    monkeypatch.setattr(config, "ALLOW_PRIVATE_ADDRESSES", True)
    calls = 130
    together = asyncio.Barrier(calls)

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        # No one is answered until everyone has arrived.
        await together.wait()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=calls)
    port = server.sockets[0].getsockname()[1]
    client = httpx2.AsyncClient(
        transport=PublicTransport() if custom else None,
        limits=network.CONNECTION_LIMITS,
        trust_env=False,
        timeout=None,
    )
    async with server, client, asyncio.timeout(20):
        answers = await asyncio.gather(
            *[client.get(f"http://127.0.0.1:{port}/") for _ in range(calls)]
        )
    assert {answer.status_code for answer in answers} == {200}
