"""How the app is described in its OpenAPI file."""

from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic.alias_generators import to_camel


def operation_id(route: APIRoute) -> str:
    """
    Name an operation after its function: ``create_dataset`` is
    ``createDataset``. Clients call these names, so renaming a route's function
    breaks them, and no two routes may share one.
    """
    return to_camel(route.name)


def correct_stream_errors(app: FastAPI) -> None:
    """
    Describe a stream's errors as JSON, which is what the error handlers send.
    FastAPI gives them the same content type as the stream itself.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        document = generate()
        for operations in document["paths"].values():
            for operation in operations.values():
                for status, response in operation["responses"].items():
                    content = response.get("content", {})
                    if not status.startswith("2") and "text/event-stream" in content:
                        content["application/json"] = content.pop("text/event-stream")
        return document

    app.openapi = openapi
