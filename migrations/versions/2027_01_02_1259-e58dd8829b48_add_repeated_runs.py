"""add repeated runs

Revision ID: e58dd8829b48
Revises: a4466be55b93
Create Date: 2027-01-02 12:59:02.843853

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e58dd8829b48"
down_revision: Union[str, Sequence[str], None] = "a4466be55b93"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("runs", sa.Column("repeated_from_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("runs", "repeated_from_id")
