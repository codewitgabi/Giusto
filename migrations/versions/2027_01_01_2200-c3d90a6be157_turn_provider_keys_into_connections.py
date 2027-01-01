"""turn provider keys into connections

Revision ID: c3d90a6be157
Revises: 5b1e7c04a9d2
Create Date: 2027-01-01 22:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c3d90a6be157"
down_revision: Union[str, Sequence[str], None] = "5b1e7c04a9d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD, NEW = "provider_keys", "connections"


def _rename(old: str, new: str) -> None:
    """Rename the table, and what's named after it."""
    op.rename_table(old, new)
    op.execute(f"ALTER INDEX ix_{old}_project_id RENAME TO ix_{new}_project_id")
    for name in ("pk_{}", "fk_{}_project_id_projects"):
        op.execute(
            f"ALTER TABLE {new} RENAME CONSTRAINT "
            f"{name.format(old)} TO {name.format(new)}"
        )


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint(op.f("ck_provider_keys_provider"), OLD, type_="check")
    op.drop_constraint(
        op.f("uq_provider_keys_project_id_provider"), OLD, type_="unique"
    )
    _rename(OLD, NEW)
    op.add_column(NEW, sa.Column("name", sa.String(length=50), nullable=True))
    op.add_column(NEW, sa.Column("base_url", sa.String(length=500), nullable=True))
    # The service expects this name for a key from before, or it couldn't be opened.
    op.execute("UPDATE connections SET name = provider")
    op.alter_column(NEW, "name", nullable=False)
    op.alter_column(NEW, "encrypted_key", nullable=True)
    op.create_unique_constraint(
        op.f("uq_connections_project_id_name"), NEW, ["project_id", "name"]
    )
    op.create_check_constraint(
        op.f("ck_connections_provider"),
        NEW,
        "provider IN ('openai', 'gemini', 'anthropic', 'custom')",
    )
    op.create_check_constraint(
        op.f("ck_connections_address"),
        NEW,
        "(provider = 'custom') = (base_url IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_connections_has_key"),
        NEW,
        "provider = 'custom' OR encrypted_key IS NOT NULL",
    )


def downgrade() -> None:
    """Downgrade schema."""
    # The old table has no place for these, and couldn't open their keys.
    op.execute("DELETE FROM connections WHERE name <> provider OR provider = 'custom'")
    for name in ("has_key", "address", "provider"):
        op.drop_constraint(op.f(f"ck_connections_{name}"), NEW, type_="check")
    op.drop_constraint(op.f("uq_connections_project_id_name"), NEW, type_="unique")
    op.alter_column(NEW, "encrypted_key", nullable=False)
    op.drop_column(NEW, "base_url")
    op.drop_column(NEW, "name")
    _rename(NEW, OLD)
    op.create_unique_constraint(
        op.f("uq_provider_keys_project_id_provider"), OLD, ["project_id", "provider"]
    )
    op.create_check_constraint(
        op.f("ck_provider_keys_provider"),
        OLD,
        "provider IN ('openai', 'gemini', 'anthropic')",
    )
