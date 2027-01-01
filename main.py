from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.database import db
from api.openapi import correct_stream_errors, operation_id
from api.redis import redis_db
from api.v1.dependencies import check_origin
from api.v1.middlewares.body_limit import BodyLimitMiddleware
from api.v1.middlewares.errors import register_error_handlers
from api.v1.middlewares.logging import LoggingMiddleware
from api.v1.routes import v1_router
from api.v1.routes.health import router as health_router
from api.v1.services.providers import provider_service
from api.v1.utils.config import config
from api.v1.utils.logger import setup_logger

setup_logger(config.LOG_LEVEL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()
    redis_db.open()
    try:
        yield
    finally:
        await provider_service.close()
        await redis_db.close()
        await db.disconnect()


app = FastAPI(
    title="Giusto API",
    version="0.1.0",
    lifespan=lifespan,
    generate_unique_id_function=operation_id,
)

# The middleware added last runs first, so logging covers every request.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "Retry-After"],
)
app.add_middleware(LoggingMiddleware)

register_error_handlers(app)

app.include_router(health_router)
app.include_router(v1_router, dependencies=[Depends(check_origin)])
correct_stream_errors(app)

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=config.PORT,
        forwarded_allow_ips=config.FORWARDED_ALLOW_IPS,
        # Otherwise an open stream would keep the server from stopping.
        timeout_graceful_shutdown=10,
    )
