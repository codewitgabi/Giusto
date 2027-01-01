"""The OpenAPI file that other repositories generate their clients from."""

import json

import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from api.openapi import operation_id
from api.response import ENVELOPE_OPTIONS, SuccessResponse, success_response
from api.v1.middlewares.errors import register_error_handlers
from api.v1.schemas.common import CamelModel
from scripts.export_openapi import CONTRACT_PATH, render_contract


def test_the_saved_contract_is_up_to_date():
    assert (
        CONTRACT_PATH.read_text(encoding="utf-8") == render_contract()
    ), "Run `uv run python -m scripts.export_openapi` and commit openapi.json"


def test_every_operation_has_its_own_name():
    paths = json.loads(render_contract())["paths"]
    names = [
        operation["operationId"]
        for operations in paths.values()
        for operation in operations.values()
    ]

    assert len(names) == len(set(names))


def test_a_streams_errors_are_described_as_json():
    paths = json.loads(render_contract())["paths"]
    responses = paths["/api/v1/projects/{project_id}/runs/{run_id}/progress"]["get"][
        "responses"
    ]

    content_types = {
        status: list(response["content"]) for status, response in responses.items()
    }
    assert content_types == {
        "200": ["text/event-stream"],
        "422": ["application/json"],
        "default": ["application/json"],
    }


class Widget(CamelModel):
    widget_id: int


@pytest.fixture
def sample_app() -> FastAPI:
    """An app with two routes, set up the way the real one is."""
    router = APIRouter()

    @router.post("/widgets", status_code=201)
    async def create_widget(widget_id: int) -> SuccessResponse[Widget]:
        return success_response("Widget created", Widget(widget_id=widget_id))

    @router.get("/widgets/broken")
    async def get_broken_widget() -> SuccessResponse[Widget]:
        return success_response("Widget found", {"widgetId": "private answer"})

    versioned = APIRouter(prefix="/api/v1", **ENVELOPE_OPTIONS)
    versioned.include_router(router)
    app = FastAPI(generate_unique_id_function=operation_id)
    register_error_handlers(app)
    app.include_router(versioned)
    return app


@pytest.fixture
async def sample_client(sample_app):
    transport = ASGITransport(app=sample_app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver/api/v1"
    ) as client:
        yield client


def _resolve(document: dict, schema: dict) -> dict:
    return document["components"]["schemas"][schema["$ref"].split("/")[-1]]


def test_a_route_describes_its_data_and_its_errors(sample_app):
    document = sample_app.openapi()
    operation = document["paths"]["/api/v1/widgets"]["post"]
    schemas = {
        status: _resolve(document, response["content"]["application/json"]["schema"])
        for status, response in operation["responses"].items()
    }

    assert operation["operationId"] == "createWidget"
    assert set(schemas) == {"201", "422", "default"}
    data = _resolve(document, schemas["201"]["properties"]["data"])
    assert set(data["properties"]) == {"widgetId"}
    assert "errors" in schemas["422"]["properties"]
    # Clients tell the two envelopes apart by ``success``, so it can't be optional.
    assert set(schemas["201"]["required"]) == {
        "success",
        "status_code",
        "message",
        "data",
    }
    assert set(schemas["default"]["required"]) == {
        "success",
        "status_code",
        "message",
        "error",
    }


async def test_a_response_matches_its_description(sample_client):
    response = await sample_client.post("/widgets", params={"widget_id": 7})

    assert response.status_code == 201
    assert response.json() == {
        "success": True,
        "status_code": 201,
        "message": "Widget created",
        "data": {"widgetId": 7},
    }


async def test_data_that_breaks_the_contract_is_not_logged(sample_client, caplog):
    response = await sample_client.get("/widgets/broken")

    assert response.status_code == 500
    assert response.json()["error"] == "internal_error"
    [record] = [r for r in caplog.records if r.name == "app.errors"]
    assert "widgetId" in str(record.errors)
    assert "private answer" not in str(record.__dict__) + response.text


def test_a_schemas_own_errors_do_not_hold_the_input():
    with pytest.raises(ValidationError) as error:
        Widget(widget_id="private answer")

    assert "private answer" not in str(error.value)
