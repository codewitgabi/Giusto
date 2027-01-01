"""create model prices table

Revision ID: e8f41b2c7d05
Revises: c3d90a6be157
Create Date: 2027-01-01 23:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e8f41b2c7d05"
down_revision: Union[str, Sequence[str], None] = "c3d90a6be157"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_unique_constraint(
        op.f("uq_connections_id_project_id"), "connections", ["id", "project_id"]
    )
    op.create_table(
        "model_prices",
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("model", sa.String(length=200), nullable=False),
        sa.Column(
            "input_usd_per_million",
            sa.Numeric(precision=18, scale=6),
            nullable=False,
        ),
        sa.Column(
            "output_usd_per_million",
            sa.Numeric(precision=18, scale=6),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "input_usd_per_million >= 0 AND output_usd_per_million >= 0",
            name=op.f("ck_model_prices_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["connection_id", "project_id"],
            ["connections.id", "connections.project_id"],
            name=op.f("fk_model_prices_connection_id_connections"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_model_prices_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_prices")),
        sa.UniqueConstraint(
            "connection_id", "model", name=op.f("uq_model_prices_connection_id_model")
        ),
    )
    op.create_index(
        op.f("ix_model_prices_project_id"), "model_prices", ["project_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_model_prices_project_id"), table_name="model_prices")
    op.drop_table("model_prices")
    op.drop_constraint(
        op.f("uq_connections_id_project_id"), "connections", type_="unique"
    )
