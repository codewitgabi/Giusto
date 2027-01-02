"""add run cancelling

Revision ID: 9b5131b4470e
Revises: 4c7f0614b268
Create Date: 2027-01-02 11:47:11.405095

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "9b5131b4470e"
down_revision: Union[str, Sequence[str], None] = "4c7f0614b268"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # The default is only for the runs that exist.
    op.add_column(
        "runs",
        sa.Column(
            "is_cancelling",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.alter_column("runs", "is_cancelling", server_default=None)
    op.add_column("runs", sa.Column("job_id", sa.Uuid(), nullable=True))
    # So that runs which are underway go on.
    op.execute(
        "UPDATE runs SET job_id = jobs.id FROM jobs "
        "WHERE jobs.kind = 'runs.answer' AND jobs.payload->>'run_id' = runs.id::text"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("runs", "job_id")
    op.drop_column("runs", "is_cancelling")
