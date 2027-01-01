"""The error envelope and request ids that every client relies on."""

import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from api.database import db
from api.response import ErrorResponse, ValidationErrorResponse
from api.v1.middlewares.errors import register_error_handlers
from api.v1.schemas.common import CamelModel
from api.v1.utils.exceptions import APIError

router = APIRouter()


@router.get("/api-error")
async def raise_api_error():
    raise APIError(409, "spending_cap_reached", spent="4.10")


class Limit(CamelModel):
    max_cost: int


@router.get("/api-error/extras")
async def raise_api_error_with_extras():
    raise APIError(409, "over_limit", limit=Limit(max_cost=5), success=True)


@router.get("/crash")
async def crash():
    raise RuntimeError("secret detail")


@router.get("/validated")
async def validated(limit: int):
    return limit


@router.get("/sql/{case}")
async def run_sql(case: str):
    statements = {
        "duplicate": ["INSERT INTO t VALUES (1), (1)"],
        "null": ["INSERT INTO t VALUES (NULL)"],
        "bad-value": ["SELECT 1 / 0"],
        "timeout": ["SET LOCAL statement_timeout = 50", "SELECT pg_sleep(2)"],
        "frozen": ["DO $$ BEGIN RAISE USING ERRCODE = 'restrict_violation'; END $$"],
    }
    async with db.session() as session:
        await session.execute(
            text("CREATE TEMP TABLE t (id int PRIMARY KEY) ON COMMIT DROP")
        )
        for statement in statements[case]:
            await session.execute(text(statement))


@router.get("/database-down")
async def query_unreachable_database():
    engine = create_async_engine("postgresql+asyncpg://nobody@127.0.0.1:1/none")
    async with engine.connect():
        pass


@pytest.fixture
async def failing_client(app):
    failing_app = FastAPI()
    register_error_handlers(failing_app)
    failing_app.include_router(router)
    transport = ASGITransport(app=failing_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


async def test_unknown_route_uses_the_envelope(client):
    response = await client.get("/api/v1/nope")

    assert response.status_code == 404
    assert response.json() == {
        "success": False,
        "status_code": 404,
        "message": "Not Found",
        "error": "not_found",
    }


async def test_api_error_carries_its_code_and_fields(failing_client):
    response = await failing_client.get("/api-error")

    assert response.status_code == 409
    assert response.json() == {
        "success": False,
        "status_code": 409,
        "message": "Spending cap reached",
        "error": "spending_cap_reached",
        "spent": "4.10",
    }


async def test_extra_fields_are_camel_case_and_cannot_claim_success(failing_client):
    response = await failing_client.get("/api-error/extras")

    assert response.status_code == 409
    assert response.json()["limit"] == {"maxCost": 5}
    assert response.json()["success"] is False


async def test_errors_match_the_shape_in_the_contract(failing_client):
    plain = await failing_client.get("/api-error")
    invalid = await failing_client.get("/validated", params={"limit": "many"})

    ErrorResponse.model_validate(plain.json())
    ValidationErrorResponse.model_validate(invalid.json())


async def test_validation_error_names_the_field(failing_client):
    response = await failing_client.get("/validated", params={"limit": "many"})

    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "validation_failed"
    assert body["errors"][0]["field"] == "limit"


async def test_unexpected_error_hides_its_detail(failing_client):
    response = await failing_client.get("/crash")

    assert response.status_code == 500
    assert response.json()["error"] == "internal_error"
    assert "secret detail" not in response.text


@pytest.mark.parametrize(
    ("case", "status_code"),
    [
        ("duplicate", 409),
        ("null", 400),
        ("bad-value", 400),
        ("timeout", 504),
        ("frozen", 409),
    ],
)
async def test_database_errors_map_to_a_status(failing_client, case, status_code):
    response = await failing_client.get(f"/sql/{case}")

    assert response.status_code == status_code, response.text


async def test_unreachable_database_is_503(failing_client):
    response = await failing_client.get("/database-down")

    assert response.status_code == 503
    assert response.json()["error"] == "service_unavailable"


async def test_request_id_is_reused_or_created(client):
    reused = await client.get("/health", headers={"X-Request-ID": "req-123"})
    created = await client.get("/health")

    assert reused.headers["X-Request-ID"] == "req-123"
    assert len(created.headers["X-Request-ID"]) == 36
