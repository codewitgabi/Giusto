"""add answer reuse

Revision ID: a4466be55b93
Revises: 9b5131b4470e
Create Date: 2027-01-02 12:09:24.141726

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a4466be55b93"
down_revision: Union[str, Sequence[str], None] = "9b5131b4470e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "results", sa.Column("call_key", sa.LargeBinary(length=32), nullable=True)
    )
    op.add_column("results", sa.Column("reused_from_id", sa.Uuid(), nullable=True))
    op.create_index(
        "ix_results_reusable",
        "results",
        ["project_id", "call_key", "created_at"],
        unique=False,
        postgresql_where=sa.text("error IS NULL AND reused_from_id IS NULL"),
    )
    op.create_index(
        "uq_results_reused_from",
        "results",
        ["run_id", "reused_from_id"],
        unique=True,
        postgresql_where=sa.text("reused_from_id IS NOT NULL"),
    )
    # The defaults are only for the runs that exist. Their cost was estimated without
    # reusing anything.
    op.add_column(
        "run_versions",
        sa.Column(
            "estimated_reused_answers",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "runs",
        sa.Column(
            "reuse_answers",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.alter_column("run_versions", "estimated_reused_answers", server_default=None)
    op.add_column(
        "runs", sa.Column("reuse_since", sa.DateTime(timezone=True), nullable=True)
    )
    for name in ("input_tokens_per_answer", "output_tokens_per_answer"):
        op.add_column("run_versions", sa.Column(name, sa.BigInteger(), nullable=True))
    op.execute("""
        UPDATE run_versions
        SET input_tokens_per_answer = ceil(estimated_input_tokens / answers.count),
            output_tokens_per_answer = ceil(estimated_output_tokens / answers.count)
        FROM (
            SELECT runs.id, greatest(runs.repeats * count(test_cases.id), 1)::numeric
                AS count
            FROM runs
            LEFT JOIN test_cases
                ON test_cases.dataset_version_id = runs.dataset_version_id
            GROUP BY runs.id
        ) AS answers
        WHERE answers.id = run_versions.run_id
        """)
    for name in ("input_tokens_per_answer", "output_tokens_per_answer"):
        op.alter_column("run_versions", name, nullable=False)
    op.alter_column("runs", "reuse_answers", server_default=None)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("run_versions", "output_tokens_per_answer")
    op.drop_column("run_versions", "input_tokens_per_answer")
    op.drop_column("runs", "reuse_since")
    op.drop_column("runs", "reuse_answers")
    op.drop_column("run_versions", "estimated_reused_answers")
    op.drop_index(
        "uq_results_reused_from",
        table_name="results",
        postgresql_where=sa.text("reused_from_id IS NOT NULL"),
    )
    op.drop_index(
        "ix_results_reusable",
        table_name="results",
        postgresql_where=sa.text("error IS NULL AND reused_from_id IS NULL"),
    )
    op.drop_column("results", "reused_from_id")
    op.drop_column("results", "call_key")
