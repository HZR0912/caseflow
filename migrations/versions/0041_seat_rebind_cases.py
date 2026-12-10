"""Persist scoped seat rebind intake independently of procurement revisions."""

from alembic import op

revision = "0041_seat_rebind_cases"
down_revision = "0040_policy_context_prefix"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_seat_rebind_cases (
            id uuid PRIMARY KEY,
            tenant text NOT NULL,
            source_request_id text NOT NULL REFERENCES approval_requests(id),
            order_id text NOT NULL,
            seat_id text NOT NULL,
            requester text NOT NULL,
            business_key uuid NOT NULL,
            input_hash text NOT NULL,
            sealed_selection bytea NOT NULL,
            status text NOT NULL CHECK (status IN ('pending_asset_review','submitted','rejected')),
            asset_request_id text UNIQUE REFERENCES approval_requests(id),
            handler text,
            handler_key uuid,
            handler_input_hash text,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (tenant, requester, business_key),
            UNIQUE (tenant, handler, handler_key),
            CHECK (num_nonnulls(handler, handler_key, handler_input_hash) IN (0,3)),
            CHECK (handler IS NULL OR status = 'submitted'),
            CHECK ((status = 'submitted') = (asset_request_id IS NOT NULL))
        );
        CREATE INDEX seat_rebind_source_status_idx
            ON procurement_seat_rebind_cases (tenant,source_request_id,status);
    """)


def downgrade():
    op.drop_table("procurement_seat_rebind_cases")
