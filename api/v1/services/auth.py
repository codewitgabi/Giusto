import uuid
from datetime import timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from api.database import AppSession
from api.v1.models import AuthAction, AuthAttempt, User, UserSession
from api.v1.models.base import utc_now
from api.v1.utils.config import config
from api.v1.utils.exceptions import APIError
from api.v1.utils.security import (
    DECOY_PASSWORD_HASH,
    hash_password,
    hash_token,
    new_token,
    verify_password,
)

SESSION_LIFETIME = timedelta(days=30)

ATTEMPT_WINDOW = timedelta(minutes=15)
# These count failed sign-ins. Each stops a different kind of guessing: many
# passwords for one account, one password for many accounts, and one account
# from many places. The last is high because reaching it locks out the owner.
MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS = 10
MAX_SIGN_INS_PER_ADDRESS = 50
MAX_SIGN_INS_PER_EMAIL = 100
# Counts every sign-up, whether or not it succeeds.
MAX_SIGN_UPS_PER_ADDRESS = 10


class AuthService:
    """Accounts, and the sessions that keep browsers signed in."""

    async def sign_up(
        self,
        session: AppSession,
        email: str,
        password: str,
        *,
        address: str,
        old_token: str | None = None,
    ) -> tuple[User, str]:
        """
        Create an account, and return it with a session token. This ends the
        session of ``old_token``, which the new token replaces in the browser.
        """
        if not config.ALLOW_SIGN_UP:
            raise APIError(403, "sign_up_closed")
        await self._record_attempt(session, AuthAction.SIGN_UP, email, address)
        # Ending the transaction frees its connection during the slow hashing.
        await session.commit()
        user = await self._add_user(session, email, password)
        if old_token:
            await self._end_session(session, old_token)
        token = self._start_session(session, user)
        await session.commit()
        return user, token

    async def create_user(self, session: AppSession, email: str, password: str) -> User:
        """Create an account even if sign-up is closed, for whoever runs Giusto."""
        user = await self._add_user(session, email, password)
        await session.commit()
        return user

    async def sign_in(
        self,
        session: AppSession,
        email: str,
        password: str,
        *,
        address: str,
        old_token: str | None = None,
    ) -> tuple[User, str]:
        """
        Return the account and a new session token if the password is right.
        This ends the session of ``old_token``, as in ``sign_up``.
        """
        await self._record_attempt(session, AuthAction.SIGN_IN, email, address)
        password_hash = await session.scalar(
            select(User.password_hash).where(User.email == email)
        )
        # Ending the transaction frees its connection during the slow check.
        await session.commit()
        correct = await verify_password(password, password_hash or DECOY_PASSWORD_HASH)

        # Locked and read again, in case the password was reset during the check.
        user = await session.scalar(
            select(User).where(User.email == email).with_for_update()
        )
        if not correct or user is None or user.password_hash != password_hash:
            raise APIError(401, "wrong_credentials", "Wrong email or password")

        await session.execute(
            delete(AuthAttempt).where(
                AuthAttempt.action == AuthAction.SIGN_IN,
                AuthAttempt.email_hash == hash_token(email),
                AuthAttempt.address == address,
            )
        )
        await session.execute(
            delete(UserSession).where(
                UserSession.user_id == user.id, UserSession.expires_at <= utc_now()
            )
        )
        if old_token:
            await self._end_session(session, old_token)
        token = self._start_session(session, user)
        await session.commit()
        return user, token

    async def find_user(self, session: AppSession, token: str) -> User | None:
        """Return the account a session token belongs to, unless it has ended."""
        return await session.scalar(
            select(User)
            .join(UserSession, UserSession.user_id == User.id)
            .where(
                UserSession.token_hash == hash_token(token),
                UserSession.expires_at > utc_now(),
            )
        )

    async def sign_out(self, session: AppSession, token: str) -> None:
        await self._end_session(session, token)
        await session.commit()

    async def sign_out_everywhere(
        self, session: AppSession, user_id: uuid.UUID
    ) -> None:
        await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
        await session.commit()

    async def reset_password(
        self, session: AppSession, email: str, password: str
    ) -> None:
        """
        Set a new password and sign the account out everywhere. Earlier failed
        sign-ins are forgotten, so the new password works at once.
        """
        password_hash = await hash_password(password)
        user = await session.scalar(
            select(User).where(User.email == email).with_for_update()
        )
        if user is None:
            raise APIError(404, "not_found", "No account has this email")
        user.password_hash = password_hash
        await session.flush()
        await session.execute(
            delete(AuthAttempt).where(
                AuthAttempt.action == AuthAction.SIGN_IN,
                AuthAttempt.email_hash == hash_token(email),
            )
        )
        await self.sign_out_everywhere(session, user.id)

    async def _add_user(self, session: AppSession, email: str, password: str) -> User:
        user = User(email=email, password_hash=await hash_password(password))
        session.add(user)
        try:
            await session.flush()
        except IntegrityError as error:
            raise APIError(
                409, "email_taken", "An account already has this email"
            ) from error
        return user

    def _start_session(self, session: AppSession, user: User) -> str:
        token = new_token()
        session.add(
            UserSession(
                user_id=user.id,
                token_hash=hash_token(token),
                expires_at=utc_now() + SESSION_LIFETIME,
            )
        )
        return token

    async def _end_session(self, session: AppSession, token: str) -> None:
        await session.execute(
            delete(UserSession).where(UserSession.token_hash == hash_token(token))
        )

    async def _record_attempt(
        self, session: AppSession, action: AuthAction, email: str, address: str
    ) -> None:
        """
        Count an attempt before its password is hashed, or answer 429. Counting
        first means attempts sent at the same time can't all pass the limit.
        """
        now = utc_now()
        email_hash = hash_token(email)
        # One attempt at a time for each address and email, until the transaction
        # ends. The order is always the same, so two can't wait for each other.
        for key in (f"address:{address}", f"email:{email_hash}"):
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0)))
            )
        recent = (
            await session.execute(
                select(
                    AuthAttempt.email_hash, AuthAttempt.address, AuthAttempt.created_at
                )
                .where(
                    AuthAttempt.action == action,
                    AuthAttempt.created_at > now - ATTEMPT_WINDOW,
                    or_(
                        AuthAttempt.email_hash == email_hash,
                        AuthAttempt.address == address,
                    ),
                )
                .order_by(AuthAttempt.created_at)
            )
        ).all()
        same_address = [a for a in recent if a.address == address]
        same_email = [a for a in recent if a.email_hash == email_hash]
        same_both = [a for a in same_address if a.email_hash == email_hash]
        if action == AuthAction.SIGN_UP:
            limits = [(same_address, MAX_SIGN_UPS_PER_ADDRESS)]
        else:
            limits = [
                (same_both, MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS),
                (same_address, MAX_SIGN_INS_PER_ADDRESS),
                (same_email, MAX_SIGN_INS_PER_EMAIL),
            ]
        for attempts, limit in limits:
            if len(attempts) >= limit:
                wait = attempts[0].created_at + ATTEMPT_WINDOW - now
                raise APIError(
                    429,
                    "too_many_attempts",
                    "Too many attempts. Try again later.",
                    headers={"Retry-After": str(int(wait.total_seconds()) + 1)},
                )

        session.add(AuthAttempt(action=action, email_hash=email_hash, address=address))
        await session.flush()
        # Old attempts are removed a few at a time. Skipping locked ones keeps
        # two requests from waiting for each other.
        expired = (
            select(AuthAttempt.id)
            .where(AuthAttempt.created_at <= now - ATTEMPT_WINDOW)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
        await session.execute(
            delete(AuthAttempt)
            .where(AuthAttempt.id.in_(expired))
            .execution_options(synchronize_session=False)
        )


auth_service = AuthService()

__all__ = ["auth_service"]
