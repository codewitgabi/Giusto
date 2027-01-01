from fastapi import APIRouter, Depends, Response

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import (
    SESSION_COOKIE,
    client_address,
    current_user,
    session_cookie,
)
from api.v1.models import User
from api.v1.schemas.auth import SignInRequest, SignUpRequest, UserOut
from api.v1.services.auth import SESSION_LIFETIME, auth_service
from api.v1.utils.config import config

router = APIRouter(prefix="/auth", tags=["Auth"])

COOKIE_OPTIONS = {
    "httponly": True,
    "secure": config.SESSION_COOKIE_SECURE,
    "samesite": "lax",
}


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        **COOKIE_OPTIONS,
    )


@router.post("/sign-up", status_code=201, summary="Create an account and sign in")
async def sign_up(
    body: SignUpRequest,
    response: Response,
    address: str = Depends(client_address),
    old_token: str | None = Depends(session_cookie),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[UserOut]:
    user, token = await auth_service.sign_up(
        session,
        body.email,
        body.password.get_secret_value(),
        address=address,
        old_token=old_token,
    )
    _set_cookie(response, token)
    return success_response("Account created", UserOut.model_validate(user))


@router.post("/sign-in", summary="Sign in")
async def sign_in(
    body: SignInRequest,
    response: Response,
    address: str = Depends(client_address),
    old_token: str | None = Depends(session_cookie),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[UserOut]:
    user, token = await auth_service.sign_in(
        session,
        body.email,
        body.password.get_secret_value(),
        address=address,
        old_token=old_token,
    )
    _set_cookie(response, token)
    return success_response("Signed in", UserOut.model_validate(user))


@router.post("/sign-out", summary="Sign out of this browser")
async def sign_out(
    response: Response,
    token: str | None = Depends(session_cookie),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    if token:
        await auth_service.sign_out(session, token)
    response.delete_cookie(SESSION_COOKIE, **COOKIE_OPTIONS)
    return success_response("Signed out", None)


@router.post("/sign-out-everywhere", summary="Sign out of every browser")
async def sign_out_everywhere(
    response: Response,
    user: User = Depends(current_user),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    await auth_service.sign_out_everywhere(session, user.id)
    response.delete_cookie(SESSION_COOKIE, **COOKIE_OPTIONS)
    return success_response("Signed out everywhere", None)


@router.get("/me", summary="Get the signed-in user")
async def get_current_user(
    user: User = Depends(current_user),
) -> SuccessResponse[UserOut]:
    return success_response("Signed in", UserOut.model_validate(user))
