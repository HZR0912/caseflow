"""Persist bounded execution grants without changing historical plans or receipts."""

from alembic import op

revision = "0012_execution_authorizations"
down_revision = "0011_audit_events"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE execution_authorizations (
            request_id text PRIMARY KEY REFERENCES approval_requests(id) ON DELETE CASCADE,
            tenant text NOT NULL,
            plan_hash text NOT NULL,
            credential text NOT NULL,
            approved_by text NOT NULL,
            authorized_by text NOT NULL,
            issued_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            CHECK (expires_at > issued_at)
        )
    """)


def downgrade():
    op.execute("DROP TABLE execution_authorizations")
