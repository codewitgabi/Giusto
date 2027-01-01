import uuid
from typing import Annotated

from pydantic import AfterValidator, EmailStr, Field, SecretStr

from api.v1.schemas.common import CamelModel, UTCDateTime

PASSWORD_MAX_LENGTH = 128

Email = Annotated[EmailStr, Field(max_length=254), AfterValidator(str.lower)]


def _is_encodable(password: SecretStr) -> SecretStr:
    # JSON can hold half of a character pair, which can't be hashed.
    try:
        password.get_secret_value().encode()
    except UnicodeEncodeError:
        raise ValueError("The password has an invalid character") from None
    return password


Password = Annotated[
    SecretStr, Field(max_length=PASSWORD_MAX_LENGTH), AfterValidator(_is_encodable)
]


class SignUpRequest(CamelModel):
    email: Email
    password: Password = Field(min_length=12)


class SignInRequest(CamelModel):
    email: Email
    password: Password


class UserOut(CamelModel):
    id: uuid.UUID
    email: str
    created_at: UTCDateTime
