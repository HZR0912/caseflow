"""Store procurement manual closure separately from execution and supplier evidence."""

from alembic import op

revision = "0037_procurement_manual_closures"
down_revision = "0036_assistant_routings"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_manual_closures (
            request_id text PRIMARY KEY REFERENCES approval_requests(id) ON DELETE CASCADE,
            tenant text NOT NULL,
            actor text NOT NULL,
            reason text NOT NULL,
            closed_at timestamptz NOT NULL DEFAULT now(),
            operation_key text NOT NULL,
            input_hash text NOT NULL,
            snapshot_version integer NOT NULL DEFAULT 1,
            closure_snapshot jsonb NOT NULL,
            UNIQUE (tenant, actor, operation_key)
        )
    """)


def downgrade():
    op.execute("DROP TABLE procurement_manual_closures")
