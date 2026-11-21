"""Link a fresh personnel review to a stopped P4 execution without copying approvals."""

from alembic import op

revision = "0025_personnel_role_replanning"
down_revision = "0024_bounded_member_creation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE personnel_requests ADD COLUMN parent_execution_id text "
        "REFERENCES approval_requests(id)"
    )


def downgrade():
    op.execute("ALTER TABLE personnel_requests DROP COLUMN parent_execution_id")
