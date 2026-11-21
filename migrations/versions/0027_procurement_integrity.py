"""P7 immutable journal, truthful opening balances and linked request revisions."""

from alembic import op

revision = "0027_procurement_integrity"
down_revision = "0026_procurement_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        INSERT INTO mockcorp_ledger(tenant,entry_type,operation,amount_cents,balance_after_cents)
        SELECT s.tenant,'opening','migration_opening_balance',
          (s.state->>'balance_cents')::integer,(s.state->>'balance_cents')::integer
        FROM mockcorp_state s WHERE NOT EXISTS
          (SELECT 1 FROM mockcorp_ledger l WHERE l.tenant=s.tenant);
        CREATE FUNCTION caseflow_immutable_financial_row() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'append_only_financial_record'; END $$;
        CREATE TRIGGER mockcorp_ledger_immutable BEFORE UPDATE OR DELETE ON mockcorp_ledger
          FOR EACH ROW EXECUTE FUNCTION caseflow_immutable_financial_row();
        CREATE TRIGGER procurement_policy_immutable BEFORE UPDATE OR DELETE
          ON procurement_policy_versions
          FOR EACH ROW EXECUTE FUNCTION caseflow_immutable_financial_row();
        CREATE TABLE procurement_revisions (
          tenant text NOT NULL, parent_request_id text NOT NULL REFERENCES approval_requests(id),
          request_id text PRIMARY KEY REFERENCES approval_requests(id),
          reason text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE procurement_rule_checks (
          tenant text NOT NULL, request_id text NOT NULL REFERENCES approval_requests(id),
          policy_version text NOT NULL, threshold_cents integer NOT NULL CHECK(threshold_cents>=0),
          state text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(request_id,policy_version)
        );
    """)


def downgrade():
    op.execute("""
        DROP TABLE procurement_rule_checks;
        DROP TABLE procurement_revisions;
        DROP TRIGGER procurement_policy_immutable ON procurement_policy_versions;
        DROP TRIGGER mockcorp_ledger_immutable ON mockcorp_ledger;
        DROP FUNCTION caseflow_immutable_financial_row();
    """)
