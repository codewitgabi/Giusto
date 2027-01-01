import uuid

from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project, owned_project
from api.v1.models import ModelPrice, Project
from api.v1.schemas.model_price import (
    AcceptedSettingsOut,
    ModelOut,
    ModelPriceOut,
    ModelPriceSave,
)
from api.v1.services.model_price import ProjectModel, model_price_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}", tags=["Models"])


def _to_price_out(saved: ModelPrice, connection: str) -> ModelPriceOut:
    return ModelPriceOut(
        id=saved.id,
        connection=connection,
        model=saved.model,
        input_usd_per_million=saved.input_usd_per_million,
        output_usd_per_million=saved.output_usd_per_million,
        saved_at=saved.updated_at,
    )


def _to_model_out(found: ProjectModel) -> ModelOut:
    known = found.known
    settings = known.settings if known else None
    return ModelOut(
        connection=found.connection,
        model=found.model,
        name=known.name if known else None,
        context_window=known.context_window if known else None,
        input_usd_per_million=found.price.input_usd_per_million,
        output_usd_per_million=found.price.output_usd_per_million,
        changes_above_input_tokens=found.price.changes_above_input_tokens,
        is_own_price=found.is_own_price,
        settings=AcceptedSettingsOut.model_validate(settings) if settings else None,
    )


@router.get("/models", summary="List the models with a price")
async def list_models(
    project: Project = Depends(current_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ModelOut]]:
    """
    These are suggestions, for each of the project's connections. Any other model
    works too, by its name, once the project enters its price.
    """
    models = await model_price_service.list_models(session, project.id)
    return success_response("Models found", [_to_model_out(model) for model in models])


@router.get("/model-prices", summary="List the prices a project entered")
async def list_model_prices(
    project: Project = Depends(owned_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ModelPriceOut]]:
    rows = await model_price_service.list_own(session, project.id)
    return success_response("Prices found", [_to_price_out(*row) for row in rows])


@router.put("/model-prices", summary="Save or replace a model's price")
async def save_model_price(
    body: ModelPriceSave,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ModelPriceOut]:
    """
    This is used instead of the known price, if there is one. Results keep the cost
    they had. Giving the connection another address removes its prices.
    """
    saved = await model_price_service.save(
        session,
        project.id,
        body.connection,
        body.model,
        input_usd_per_million=body.input_usd_per_million,
        output_usd_per_million=body.output_usd_per_million,
    )
    return success_response("Price saved", _to_price_out(saved, body.connection))


@router.delete("/model-prices/{price_id}", summary="Remove a price a project entered")
async def remove_model_price(
    price_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    if not await model_price_service.remove(session, project.id, price_id):
        raise APIError(404, "not_found")
    return success_response("Price removed", None)
