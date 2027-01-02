"""add run outcomes

Revision ID: 4c7f0614b268
Revises: 6b5df97e75bd
Create Date: 2027-01-02 00:34:18.340273

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "4c7f0614b268"
down_revision: Union[str, Sequence[str], None] = "6b5df97e75bd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "results",
        sa.Column(
            "stop_reason",
            sa.Enum(
                "finished",
                "length",
                "blocked",
                "unknown",
                name="stop_reason",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=True,
        ),
    )
    op.add_column("results", sa.Column("model", sa.String(length=200), nullable=True))
    op.alter_column(
        "results",
        "cost_usd",
        existing_type=sa.NUMERIC(precision=18, scale=9),
        type_=sa.Numeric(precision=24, scale=9),
        existing_nullable=True,
    )
    op.add_column(
        "runs",
        sa.Column(
            "stop_reason",
            sa.Enum(
                "spending_cap_reached",
                "too_many_failures",
                "connection_changed",
                "price_missing",
                "key_unreadable",
                "key_refused",
                "out_of_credit",
                "model_not_found",
                "unsupported_setting",
                "address_not_allowed",
                "job_failed",
                name="stop_reason",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=True,
        ),
    )
    # The defaults are only for runs that were set up before this.
    op.add_column(
        "runs",
        sa.Column(
            "has_default_cap",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "runs",
        sa.Column(
            "unreported_cost_usd",
            sa.Numeric(precision=24, scale=9),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.alter_column("runs", "has_default_cap", server_default=None)
    op.alter_column("runs", "unreported_cost_usd", server_default=None)
    op.create_index(
        "ix_runs_running",
        "runs",
        ["id"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_runs_running",
        table_name="runs",
        postgresql_where=sa.text("status = 'running'"),
    )
    op.drop_column("runs", "unreported_cost_usd")
    op.drop_column("runs", "has_default_cap")
    op.drop_column("runs", "stop_reason")
    op.alter_column(
        "results",
        "cost_usd",
        existing_type=sa.Numeric(precision=24, scale=9),
        type_=sa.NUMERIC(precision=18, scale=9),
        existing_nullable=True,
    )
    op.drop_column("results", "model")
    op.drop_column("results", "stop_reason")
