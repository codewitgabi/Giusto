import uuid
from collections.abc import Sequence

from sqlalchemy import select

from api.database import AppSession
from api.v1.models import Project


class ProjectService:
    async def create(
        self, session: AppSession, owner_id: uuid.UUID, name: str
    ) -> Project:
        project = Project(owner_id=owner_id, name=name)
        session.add(project)
        await session.commit()
        return project

    async def list_owned(
        self, session: AppSession, owner_id: uuid.UUID
    ) -> Sequence[Project]:
        """Return a user's projects, newest first."""
        projects = await session.scalars(
            select(Project)
            .where(Project.owner_id == owner_id)
            .order_by(Project.created_at.desc(), Project.id)
        )
        return projects.all()

    async def find_owned(
        self, session: AppSession, owner_id: uuid.UUID, project_id: uuid.UUID
    ) -> Project | None:
        """Return a project, or None if it's missing or someone else's."""
        return await session.scalar(
            select(Project).where(
                Project.id == project_id, Project.owner_id == owner_id
            )
        )

    async def rename(self, session: AppSession, project: Project, name: str) -> Project:
        project.name = name
        await session.commit()
        return project


project_service = ProjectService()

__all__ = ["project_service"]
