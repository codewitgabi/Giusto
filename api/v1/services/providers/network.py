"""
Keeps custom addresses, which anyone with an account can enter, away from the
server's own network. Addresses are checked as each connection is made, because a
name can lead somewhere else by then.
"""

import asyncio
import ipaddress
import itertools
import socket
import ssl
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpcore2
import httpx2

from api.v1.utils.config import config

MAX_RESPONSE_BYTES = 20_000_000

# Whoever makes calls limits how many there are. Waiting here for a connection would
# count towards an answer's response time.
CONNECTION_LIMITS = httpx2.Limits(
    max_connections=None, max_keepalive_connections=100, keepalive_expiry=5
)

# Never reachable: cloud servers find their own credentials here.
_METADATA = [
    ipaddress.ip_network(network)
    for network in (
        "169.254.0.0/16",
        "192.0.0.192/32",
        "fe80::/10",
        "fd00:ec2::/32",
        "fd20:ce::/32",
        "100.100.100.200/32",
        "168.63.129.16/32",
    )
]
# IPv6 addresses that end with an IPv4 one, which a network may lead to.
_DISGUISES = [
    ipaddress.ip_network(network)
    for network in ("::/96", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48")
]

# How long to try an address when there are others left.
NEXT_ADDRESS_SECONDS = 2


class AddressNotAllowed(Exception):
    """A custom address leads somewhere this server may not call."""


def may_call(address: str) -> bool:
    """Whether custom connections can reach an IP address."""
    ip = ipaddress.ip_address(address)
    inside = _ipv4_inside(ip)
    if any(form in network for form in (ip, inside) if form for network in _METADATA):
        return False
    if config.ALLOW_PRIVATE_ADDRESSES:
        return True
    return ip.is_global and not ip.is_multicast and inside is None


def _ipv4_inside(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    if ip.version == 4:
        return None
    if any(ip in network for network in _DISGUISES):
        return ipaddress.IPv4Address(ip.packed[-4:])
    return ip.sixtofour


def _alternate(addresses: list[str]) -> list[str]:
    """Take turns between IPv6 and IPv4, as one of them may not work here."""
    first = [a for a in addresses if (":" in a) == (":" in addresses[0])]
    second = [a for a in addresses if a not in first]
    pairs = itertools.zip_longest(first, second)
    return [address for pair in pairs for address in pair if address]


class _PublicBackend(httpcore2.AsyncNetworkBackend):
    """Opens connections only to allowed addresses."""

    def __init__(self) -> None:
        self._backend = httpcore2.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                found = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
        except (OSError, UnicodeError, TimeoutError) as error:
            raise httpcore2.ConnectError("The name wasn't found") from error
        addresses = list(dict.fromkeys(item[4][0] for item in found))
        if not addresses or not all(may_call(address) for address in addresses):
            raise AddressNotAllowed
        addresses = _alternate(addresses)
        for address in addresses:
            limit = timeout
            if address != addresses[-1]:
                limit = min(timeout or NEXT_ADDRESS_SECONDS, NEXT_ADDRESS_SECONDS)
            try:
                # The address that was checked, as the name could change by now.
                return await self._backend.connect_tcp(
                    address, port, limit, local_address, socket_options
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as error:
                failure = error
        raise failure

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _LimitedStream(httpx2.AsyncByteStream):
    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = 0
        async for chunk in self._stream:
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise httpx2.ReadError("The response is too long")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class PublicTransport(httpx2.AsyncHTTPTransport):
    """For custom addresses. It doesn't use a proxy, which would skip the checks."""

    def __init__(self) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=CONNECTION_LIMITS.max_connections,
            max_keepalive_connections=CONNECTION_LIMITS.max_keepalive_connections,
            keepalive_expiry=CONNECTION_LIMITS.keepalive_expiry,
            network_backend=_PublicBackend(),
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        # Without HTTPS, the key and the prompts could be read on the way.
        if request.url.scheme != "https" and not config.ALLOW_PRIVATE_ADDRESSES:
            raise AddressNotAllowed
        # A small compressed answer could fill the memory once it's opened.
        request.headers["accept-encoding"] = "identity"
        response = await super().handle_async_request(request)
        if response.headers.get("content-encoding", "identity") != "identity":
            await response.aclose()
            raise httpx2.ReadError("The response is compressed")
        response.stream = _LimitedStream(response.stream)
        return response
