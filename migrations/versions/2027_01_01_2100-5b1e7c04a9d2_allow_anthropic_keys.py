"""allow anthropic keys

Revision ID: 5b1e7c04a9d2
Revises: 2d142d78c7dd
Create Date: 2027-01-01 21:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b1e7c04a9d2"
down_revision: Union[str, Sequence[str], None] = "2d142d78c7dd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONSTRAINT = op.f("ck_provider_keys_provider")


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint(CONSTRAINT, "provider_keys", type_="check")
    op.create_check_constraint(
        CONSTRAINT, "provider_keys", "provider IN ('openai', 'gemini', 'anthropic')"
    )


def downgrade() -> None:
    """Downgrade schema."""
    # The old constraint refuses these rows, so they can't be kept.
    op.execute("DELETE FROM provider_keys WHERE provider = 'anthropic'")
    op.drop_constraint(CONSTRAINT, "provider_keys", type_="check")
    op.create_check_constraint(
        CONSTRAINT, "provider_keys", "provider IN ('openai', 'gemini')"
    )
