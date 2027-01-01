import pytest

from api.database import database_url


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+asyncpg"])
def test_provider_url_is_adapted_for_asyncpg(scheme):
    url = database_url(
        f"{scheme}://user:pw@host/app?sslmode=require&channel_binding=require"
    )

    assert url.drivername == "postgresql+asyncpg"
    assert dict(url.query) == {"ssl": "require"}
