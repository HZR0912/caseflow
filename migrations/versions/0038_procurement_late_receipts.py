"""Record matched supplier receipts received after manual procurement closure."""

from alembic import op

revision = "0038_procurement_late_receipts"
down_revision = "0037_procurement_manual_closures"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_late_receipts (
            id bigserial PRIMARY KEY,
            request_id text NOT NULL REFERENCES procurement_manual_closures(request_id)
                ON DELETE CASCADE,
            tenant text NOT NULL,
            batch_request_id text NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
            step_id text NOT NULL,
            order_id text NOT NULL,
            item_id text NOT NULL,
            person_id text NOT NULL,
            identity_user_id text NOT NULL,
            seat_id text NOT NULL,
            receipt_key text NOT NULL,
            receipt_fingerprint text NOT NULL,
            delivered_at timestamptz,
            received_at timestamptz NOT NULL DEFAULT now(),
            recorded_by text NOT NULL,
            UNIQUE (tenant, request_id, receipt_key),
            UNIQUE (tenant, request_id, order_id, item_id, person_id),
            UNIQUE (tenant, request_id, batch_request_id, step_id)
        )
    """)


def downgrade():
    op.execute("DROP TABLE procurement_late_receipts")
