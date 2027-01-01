"""add run estimates

Runs can't have been set up before this, so the new columns need no values for old rows.

Revision ID: 6b5df97e75bd
Revises: e8f41b2c7d05
Create Date: 2027-01-02 00:07:37.393063

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "6b5df97e75bd"
down_revision: Union[str, Sequence[str], None] = "e8f41b2c7d05"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "run_versions",
        sa.Column(
            "provider",
            sa.Enum(
                "openai",
                "gemini",
                "anthropic",
                "custom",
                name="provider",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=False,
        ),
    )
    op.add_column(
        "run_versions", sa.Column("base_url", sa.String(length=500), nullable=True)
    )
    op.add_column(
        "run_versions",
        sa.Column("estimated_input_tokens", sa.BigInteger(), nullable=False),
    )
    op.add_column(
        "run_versions",
        sa.Column("estimated_output_tokens", sa.BigInteger(), nullable=False),
    )
    op.add_column(
        "run_versions",
        sa.Column(
            "output_basis",
            sa.Enum(
                "past_answers",
                "guess",
                name="output_basis",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=False,
        ),
    )
    op.add_column(
        "run_versions",
        sa.Column(
            "estimated_cost_usd", sa.Numeric(precision=24, scale=9), nullable=False
        ),
    )
    op.add_column(
        "run_versions",
        sa.Column("highest_cost_usd", sa.Numeric(precision=24, scale=9), nullable=True),
    )
    op.add_column("runs", sa.Column("parallel_calls", sa.Integer(), nullable=False))
    op.create_check_constraint(
        op.f("ck_runs_parallel_calls_positive"), "runs", "parallel_calls > 0"
    )
    op.alter_column("runs", "max_cost_usd", new_column_name="max_average_cost_usd")
    op.alter_column("runs", "max_latency_ms", new_column_name="max_p95_latency_ms")
    op.alter_column(
        "runs",
        "spending_cap_usd",
        existing_type=sa.NUMERIC(precision=18, scale=9),
        type_=sa.Numeric(precision=24, scale=9),
        nullable=False,
    )
    op.alter_column(
        "runs",
        "estimated_cost_usd",
        existing_type=sa.NUMERIC(precision=18, scale=9),
        type_=sa.Numeric(precision=24, scale=9),
        nullable=False,
    )
    op.alter_column(
        "runs",
        "actual_cost_usd",
        existing_type=sa.NUMERIC(precision=18, scale=9),
        type_=sa.Numeric(precision=24, scale=9),
        existing_nullable=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.alter_column(
        "runs",
        "actual_cost_usd",
        existing_type=sa.NUMERIC(precision=24, scale=9),
        type_=sa.Numeric(precision=18, scale=9),
        existing_nullable=False,
    )
    op.alter_column(
        "runs",
        "estimated_cost_usd",
        existing_type=sa.NUMERIC(precision=24, scale=9),
        type_=sa.Numeric(precision=18, scale=9),
        nullable=True,
    )
    op.alter_column(
        "runs",
        "spending_cap_usd",
        existing_type=sa.NUMERIC(precision=24, scale=9),
        type_=sa.Numeric(precision=18, scale=9),
        nullable=True,
    )
    op.alter_column("runs", "max_p95_latency_ms", new_column_name="max_latency_ms")
    op.alter_column("runs", "max_average_cost_usd", new_column_name="max_cost_usd")
    op.drop_column("runs", "parallel_calls")
    op.drop_column("run_versions", "highest_cost_usd")
    op.drop_column("run_versions", "estimated_cost_usd")
    op.drop_column("run_versions", "output_basis")
    op.drop_column("run_versions", "estimated_output_tokens")
    op.drop_column("run_versions", "estimated_input_tokens")
    op.drop_column("run_versions", "base_url")
    op.drop_column("run_versions", "provider")
