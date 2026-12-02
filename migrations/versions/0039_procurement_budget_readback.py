"""Private, version-bound procurement overage summary for conversation readback."""

from alembic import op

revision = "0039_procurement_budget_readback"
down_revision = "0038_procurement_late_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE memory_sessions ADD COLUMN procurement_budget_summary text")


def downgrade():
    op.execute("ALTER TABLE memory_sessions DROP COLUMN procurement_budget_summary")
