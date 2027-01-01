"""Checks that routes share: who is asking, and where the request comes from."""

import uuid
from collections.abc import Awaitable, Callable
from ipaddress import IPv6Address, ip_address, ip_network

from fastapi import Depends, Request
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer

from api.database import AppSession, get_db
from api.v1.models import Project, User
from api.v1.services.api_key import api_key_service
from api.v1.services.auth import auth_service
from api.v1.services.project import project_service
from api.v1.utils.config import config
from api.v1.utils.exceptions import APIError

SESSION_COOKIE = "giusto_session"

type ProjectAccess = Callable[[AppSession], Awaitable[Project]]

session_cookie = APIKeyCookie(
    name=SESSION_COOKIE, scheme_name="Session", auto_error=False
)
api_key_header = HTTPBearer(scheme_name="ApiKey", auto_error=False)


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
    """Return the signed-in user, or answer 401. An API key isn't enough."""
    user = await auth_service.find_user(session, token) if token else None
    if user is None:
        raise APIError(401, "not_signed_in")
    return user


async def owned_project(
    project_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AppSession = Depends(get_db),
) -> Project:
    """
    Return the project in the route's path, for its owner only. Someone else's
    project answers 404, the same as one that doesn't exist, so its id gives
    nothing away.
    """
    project = await project_service.find_owned(session, user.id, project_id)
    if project is None:
        raise APIError(404, "not_found")
    return project


async def sent_api_key(
    request: Request,
    bearer: HTTPAuthorizationCredentials | None = Depends(api_key_header),
) -> str | None:
    """
    Return the API key the request came with, or None if it has no
    ``Authorization`` header. A malformed header answers 401, so that a
    program's mistake isn't hidden by the session cookie.
    """
    if bearer:
        return bearer.credentials
    if "authorization" in request.headers:
        raise APIError(
            401,
            "invalid_api_key",
            "Send the API key as `Authorization: Bearer <key>`",
        )
    return None


async def project_access(
    project_id: uuid.UUID,
    token: str | None = Depends(session_cookie),
    api_key: str | None = Depends(sent_api_key),
) -> ProjectAccess:
    """
    Return a function that finds the project for its owner or one of its API
    keys, and raises the same errors as ``owned_project`` for anyone else. A
    stream calls it as it goes, since it can outlive the caller's access.
    """

    async def find_project(session: AppSession) -> Project:
        # A request that sends a key is judged by the key alone.
        if api_key is None:
            user = await current_user(token, session)
            return await owned_project(project_id, user, session)
        project = await api_key_service.find_project(session, api_key)
        if project is None:
            raise APIError(401, "invalid_api_key", "The API key isn't valid")
        if project.id != project_id:
            raise APIError(404, "not_found")
        return project

    return find_project


async def current_project(
    find_project: ProjectAccess = Depends(project_access),
    session: AppSession = Depends(get_db),
) -> Project:
    """Return the project in the route's path, for its owner or its API keys."""
    return await find_project(session)
