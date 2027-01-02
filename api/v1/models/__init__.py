"""Every model is imported here so Alembic can see its table."""

from api.v1.models.api_key import ApiKey
from api.v1.models.auth import AuthAction, AuthAttempt, User, UserSession
from api.v1.models.base import Base
from api.v1.models.connection import Connection, Provider
from api.v1.models.dataset import Dataset, DatasetVersion, TestCase
from api.v1.models.job import Job, JobStatus
from api.v1.models.model_price import ModelPrice
from api.v1.models.project import Project
from api.v1.models.prompt import Prompt, PromptVersion
from api.v1.models.rating import HumanRating
from api.v1.models.run import (
    OutputBasis,
    Result,
    Run,
    RunScorer,
    RunStatus,
    RunStopReason,
    RunVersion,
    Score,
    StopReason,
)
from api.v1.models.scorer import Scorer, ScorerVersion

__all__ = [
    "ApiKey",
    "AuthAction",
    "AuthAttempt",
    "Base",
    "Connection",
    "Dataset",
    "DatasetVersion",
    "HumanRating",
    "Job",
    "JobStatus",
    "ModelPrice",
    "OutputBasis",
    "Project",
    "Prompt",
    "PromptVersion",
    "Provider",
    "Result",
    "Run",
    "RunScorer",
    "RunStatus",
    "RunStopReason",
    "RunVersion",
    "Score",
    "Scorer",
    "ScorerVersion",
    "StopReason",
    "TestCase",
    "User",
    "UserSession",
]
