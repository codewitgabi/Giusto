from fastapi import APIRouter

from api.response import ENVELOPE_OPTIONS

v1_router = APIRouter(prefix="/api/v1", **ENVELOPE_OPTIONS)
