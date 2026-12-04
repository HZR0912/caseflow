"""Add retrieval-only context to policy chunks without changing citations."""

from alembic import op

revision = "0040_policy_context_prefix"
down_revision = "0039_procurement_budget_readback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE policy_chunks ADD COLUMN context_prefix TEXT NOT NULL DEFAULT ''")


def downgrade() -> None:
    op.execute("ALTER TABLE policy_chunks DROP COLUMN context_prefix")
