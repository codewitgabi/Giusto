"""Checks that routes share: who is asking, and where the request comes from."""

from ipaddress import IPv6Address, ip_address, ip_network

from fastapi import Depends, Request
from fastapi.security import APIKeyCookie

from api.database import AppSession, get_db
from api.v1.models import User
from api.v1.services.auth import auth_service
from api.v1.utils.config import config
from api.v1.utils.exceptions import APIError

SESSION_COOKIE = "giusto_session"

session_cookie = APIKeyCookie(
    name=SESSION_COOKIE, scheme_name="Session", auto_error=False
)


async def check_origin(request: Request) -> None:
    """
    Refuse changes sent by another website's page, since the browser may attach
    the session cookie to them. Browsers always name the page's origin when a
    request can change something.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin")
    if origin is None:
        # Not a browser. Such clients have no reason to use the cookie.
        allowed = SESSION_COOKIE not in request.cookies
    else:
        # The API's own origin is for the "Try it out" buttons in /docs.
        own = f"{request.url.scheme}://{request.headers.get('host')}"
        allowed = origin in config.allowed_origins or origin == own
    if not allowed:
        raise APIError(403, "origin_not_allowed")


def client_address(request: Request) -> str:
    """
    Return the visitor's address, for limiting attempts. One person can usually
    use every IPv6 address that shares the first 64 bits, so those count as one.
    """
    host = request.client.host if request.client else "unknown"
    try:
        address = ip_address(host)
    except ValueError:
        return host[:100]
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network((int(address), 64), strict=False))
    return str(address)


async def current_user(
    token: str | None = Depends(session_cookie),
    session: AppSession = Depends(get_db),
) -> User:
    """Return the signed-in user, or answer 401."""
    user = await auth_service.find_user(session, token) if token else None
    if user is None:
        raise APIError(401, "not_signed_in")
    return user
