"""Bind procurement revisions and refunds to one atomic business operation."""

from alembic import op

revision = "0029_procurement_operations"
down_revision = "0028_procurement_manual_reviews"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_operations (
          id text PRIMARY KEY,
          tenant text NOT NULL, requester text NOT NULL, business_key text NOT NULL,
          kind text NOT NULL CHECK (kind IN ('revise','refund')),
          parent_request_id text NOT NULL REFERENCES approval_requests(id),
          input_hash text NOT NULL,
          result_request_id text UNIQUE REFERENCES approval_requests(id),
          manual_review_id text UNIQUE REFERENCES procurement_manual_reviews(id),
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant,requester,business_key),
          CHECK ((result_request_id IS NULL) <> (manual_review_id IS NULL)),
          CHECK (result_request_id IS NULL OR parent_request_id <> result_request_id),
          CHECK (kind <> 'revise' OR result_request_id IS NOT NULL)
        );
        CREATE UNIQUE INDEX procurement_one_replacement
          ON procurement_operations(tenant,parent_request_id) WHERE kind='revise';
        CREATE TRIGGER procurement_operation_immutable BEFORE UPDATE OR DELETE
          ON procurement_operations
          FOR EACH ROW EXECUTE FUNCTION caseflow_immutable_financial_row();
    """)


def downgrade():
    op.drop_table("procurement_operations")
