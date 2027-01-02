from fastapi import APIRouter

from api.response import ENVELOPE_OPTIONS
from api.v1.routes.api_key import router as api_key_router
from api.v1.routes.auth import router as auth_router
from api.v1.routes.connection import router as connection_router
from api.v1.routes.dataset import router as dataset_router
from api.v1.routes.model_price import router as model_price_router
from api.v1.routes.project import router as project_router
from api.v1.routes.prompt import router as prompt_router
from api.v1.routes.run import router as run_router
from api.v1.routes.scorer import router as scorer_router

v1_router = APIRouter(prefix="/api/v1", **ENVELOPE_OPTIONS)

v1_router.include_router(auth_router)
v1_router.include_router(project_router)
v1_router.include_router(api_key_router)
v1_router.include_router(connection_router)
v1_router.include_router(model_price_router)
v1_router.include_router(dataset_router)
v1_router.include_router(prompt_router)
v1_router.include_router(scorer_router)
v1_router.include_router(run_router)
