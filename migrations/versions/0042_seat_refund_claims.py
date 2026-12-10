"""Track seat refund reservations separately from financial settlement."""

from alembic import op

revision = "0042_seat_refund_claims"
down_revision = "0041_seat_rebind_cases"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE procurement_manual_reviews
          ADD COLUMN version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
          ADD COLUMN decision_actor text,
          ADD COLUMN decision_at timestamptz,
          ADD COLUMN decision_reason text,
          ADD COLUMN approved_cents bigint,
          ADD COLUMN resolve_key uuid,
          ADD COLUMN resolve_hash text,
          ADD COLUMN execution_request_id text UNIQUE REFERENCES approval_requests(id),
          ADD CONSTRAINT procurement_manual_reviews_resolution_check CHECK (
            (decision_actor IS NULL AND decision_at IS NULL AND decision_reason IS NULL
             AND approved_cents IS NULL AND resolve_key IS NULL AND resolve_hash IS NULL
             AND execution_request_id IS NULL)
            OR
            (decision_actor IS NOT NULL AND length(btrim(decision_actor)) > 0
             AND decision_at IS NOT NULL AND decision_reason IS NOT NULL
             AND length(btrim(decision_reason)) > 0
             AND resolve_key IS NOT NULL AND resolve_hash IS NOT NULL
             AND length(btrim(resolve_hash)) > 0
             AND (approved_cents IS NULL AND execution_request_id IS NULL
                  OR approved_cents IS NOT NULL AND approved_cents > 0
                     AND approved_cents <= amount_cents AND execution_request_id IS NOT NULL))
          );

        CREATE TABLE procurement_seat_refund_cases (
          id uuid PRIMARY KEY,
          tenant text NOT NULL,
          source_request_id text NOT NULL REFERENCES approval_requests(id),
          order_id text NOT NULL,
          requester text NOT NULL,
          business_key uuid NOT NULL,
          input_hash text NOT NULL CHECK (length(btrim(input_hash)) > 0),
          reason text NOT NULL CHECK (length(btrim(reason)) > 0),
          payment_receipt_key text NOT NULL CHECK (length(btrim(payment_receipt_key)) > 0),
          source_plan_hash text NOT NULL CHECK (length(btrim(source_plan_hash)) > 0),
          seat_units bigint NOT NULL CHECK (seat_units > 0),
          cap_cents bigint NOT NULL CHECK (cap_cents > 0),
          version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
          status text NOT NULL CHECK (status IN (
            'pending_stop','manual_review_required','awaiting_approval','rejected','refunded'
          )),
          review_id text UNIQUE REFERENCES procurement_manual_reviews(id),
          refund_request_id text UNIQUE REFERENCES approval_requests(id),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant, requester, business_key),
          UNIQUE (id, tenant, order_id)
        );
        CREATE INDEX procurement_seat_refund_cases_source_idx
          ON procurement_seat_refund_cases (tenant, source_request_id);

        CREATE TABLE procurement_seat_refund_claims (
          id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          case_id uuid NOT NULL,
          tenant text NOT NULL,
          order_id text NOT NULL,
          seat_id text CHECK (length(btrim(seat_id)) > 0),
          units bigint NOT NULL CHECK (units > 0),
          asset_request_id text REFERENCES approval_requests(id),
          stop_receipt_key text CHECK (length(btrim(stop_receipt_key)) > 0),
          state text NOT NULL DEFAULT 'reserved'
            CHECK (state IN ('reserved','refunded','released')),
          FOREIGN KEY (case_id, tenant, order_id)
            REFERENCES procurement_seat_refund_cases(id, tenant, order_id),
          CHECK (seat_id IS NULL OR units = 1),
          CHECK (seat_id IS NOT NULL OR (asset_request_id IS NULL AND stop_receipt_key IS NULL))
        );
        CREATE UNIQUE INDEX procurement_seat_refund_claims_unassigned_idx
          ON procurement_seat_refund_claims (case_id) WHERE seat_id IS NULL;
        CREATE UNIQUE INDEX procurement_seat_refund_claims_seat_idx
          ON procurement_seat_refund_claims (tenant, order_id, seat_id)
          WHERE seat_id IS NOT NULL AND state IN ('reserved','refunded');
        CREATE INDEX procurement_seat_refund_claims_capacity_idx
          ON procurement_seat_refund_claims (tenant, order_id, state);
    """)


def downgrade():
    op.drop_table("procurement_seat_refund_claims")
    op.drop_table("procurement_seat_refund_cases")
    op.execute("""
        ALTER TABLE procurement_manual_reviews
          DROP CONSTRAINT procurement_manual_reviews_resolution_check,
          DROP COLUMN execution_request_id,
          DROP COLUMN resolve_hash,
          DROP COLUMN resolve_key,
          DROP COLUMN approved_cents,
          DROP COLUMN decision_reason,
          DROP COLUMN decision_at,
          DROP COLUMN decision_actor,
          DROP COLUMN version;
    """)
