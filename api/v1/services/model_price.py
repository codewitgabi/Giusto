import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from api.database import AppSession
from api.v1.models import Connection, ModelPrice
from api.v1.models.base import utc_now
from api.v1.services.providers import Price, PricedModel, prices
from api.v1.utils.exceptions import APIError


@dataclass(frozen=True, slots=True)
class ProjectModel:
    """A model that a project can call, with the price it would pay."""

    connection: str
    model: str
    price: Price
    is_own_price: bool
    # None for a model that only the project knows.
    known: PricedModel | None


class ModelPriceService:
    async def find(
        self, session: AppSession, project_id: uuid.UUID, connection: str, model: str
    ) -> Price | None:
        """
        Return the price of a model: the project's own, or else the known one. None
        means that it's missing, and never that the model is free. Don't run
        anything with it until the person has entered a price.
        """
        row = (
            await session.execute(
                select(Connection, ModelPrice)
                .outerjoin(
                    ModelPrice,
                    (ModelPrice.connection_id == Connection.id)
                    & (ModelPrice.model == model),
                )
                .where(
                    Connection.project_id == project_id, Connection.name == connection
                )
            )
        ).one_or_none()
        if row is None:
            return None
        saved, own = row
        if own is not None:
            return await self._own_price(own)
        known = await asyncio.to_thread(
            prices.find_model, saved.provider, saved.base_url, model
        )
        return known.price if known else None

    async def list_models(
        self, session: AppSession, project_id: uuid.UUID
    ) -> list[ProjectModel]:
        """
        Return the models with a price, for each of the project's connections.
        Others can be called too, once the project enters their price.
        """
        connections = (
            await session.scalars(
                select(Connection)
                .where(Connection.project_id == project_id)
                .order_by(Connection.name)
            )
        ).all()
        own = {
            (price.connection_id, price.model): price
            for price, _ in await self.list_own(session, project_id)
        }

        models = []
        for connection in connections:
            known = {
                model.id: model
                for model in await asyncio.to_thread(
                    prices.all_models, connection.provider, connection.base_url
                )
            }
            names = {model for owner, model in own if owner == connection.id}
            for name in sorted(names | known.keys()):
                own_price = own.get((connection.id, name))
                models.append(
                    ProjectModel(
                        connection=connection.name,
                        model=name,
                        price=(
                            await self._own_price(own_price)
                            if own_price
                            else known[name].price
                        ),
                        is_own_price=own_price is not None,
                        known=known.get(name),
                    )
                )
        return models

    async def list_own(
        self, session: AppSession, project_id: uuid.UUID
    ) -> Sequence[tuple[ModelPrice, str]]:
        """Return the prices a project entered, each with its connection's name."""
        rows = await session.execute(
            select(ModelPrice, Connection.name)
            .join(Connection, Connection.id == ModelPrice.connection_id)
            .where(ModelPrice.project_id == project_id)
            .order_by(Connection.name, ModelPrice.model)
        )
        return [(price, name) for price, name in rows]

    async def save(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        connection: str,
        model: str,
        *,
        input_usd_per_million: Decimal,
        output_usd_per_million: Decimal,
    ) -> ModelPrice:
        """Save a project's own price for a model, replacing its last one."""
        # Locked, so the connection can't get a new address before this is saved.
        connection_id = await session.scalar(
            select(Connection.id)
            .where(Connection.project_id == project_id, Connection.name == connection)
            .with_for_update(read=True)
        )
        if connection_id is None:
            raise APIError(
                404, "connection_not_found", "The project has no such connection"
            )
        new = {
            "input_usd_per_million": input_usd_per_million,
            "output_usd_per_million": output_usd_per_million,
            "updated_at": utc_now(),
        }
        saved = await session.scalar(
            insert(ModelPrice)
            .values(
                project_id=project_id, connection_id=connection_id, model=model, **new
            )
            .on_conflict_do_update(
                index_elements=[ModelPrice.connection_id, ModelPrice.model], set_=new
            )
            .returning(ModelPrice),
            execution_options={"populate_existing": True},
        )
        await session.commit()
        return saved

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, price_id: uuid.UUID
    ) -> bool:
        """Delete a project's own price. Returns False if the project has no such one."""
        result = await session.execute(
            delete(ModelPrice).where(
                ModelPrice.project_id == project_id, ModelPrice.id == price_id
            )
        )
        await session.commit()
        return result.rowcount > 0

    async def _own_price(self, row: ModelPrice) -> Price:
        return await asyncio.to_thread(
            prices.own_price, row.input_usd_per_million, row.output_usd_per_million
        )


model_price_service = ModelPriceService()

__all__ = ["model_price_service"]
