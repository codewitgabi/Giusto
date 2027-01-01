"""How the app is described in its OpenAPI file."""

from fastapi.routing import APIRoute
from pydantic.alias_generators import to_camel


def operation_id(route: APIRoute) -> str:
    """
    Name an operation after its function: ``create_dataset`` is
    ``createDataset``. Clients call these names, so renaming a route's function
    breaks them, and no two routes may share one.
    """
    return to_camel(route.name)
