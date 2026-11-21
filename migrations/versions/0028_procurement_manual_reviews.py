"""Persist unsupported refund cases without inventing a financial effect."""

from alembic import op

revision = "0028_procurement_manual_reviews"
down_revision = "0027_procurement_integrity"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_manual_reviews (
          id text PRIMARY KEY, tenant text NOT NULL, request_id text NOT NULL
            REFERENCES approval_requests(id), order_id text NOT NULL,
          amount_cents bigint NOT NULL CHECK (amount_cents > 0),
          requester text NOT NULL, owner_id text NOT NULL,
          reason text NOT NULL, business_reason text NOT NULL,
          status text NOT NULL DEFAULT 'manual_review_required',
          created_at timestamptz NOT NULL DEFAULT now()
        );
    """)


def downgrade():
    op.drop_table("procurement_manual_reviews")
