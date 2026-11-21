"""P7: versioned procurement threshold and an append-only supplier ledger.

Additive only. No existing table, column or historical migration is rewritten.
"""

from alembic import op

revision = "0026_procurement_ledger"
down_revision = "0025_personnel_role_replanning"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE procurement_policy_versions (
          tenant text NOT NULL,
          version integer NOT NULL,
          threshold_cents integer NOT NULL,
          effective_from timestamptz NOT NULL,
          created_by text NOT NULL,
          reason text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant, version),
          CHECK(threshold_cents >= 0),
          CHECK(reason <> '')
        );
        CREATE INDEX procurement_policy_effective
          ON procurement_policy_versions(tenant, effective_from DESC, version DESC);

        CREATE TABLE mockcorp_ledger (
          tenant text NOT NULL,
          id bigserial PRIMARY KEY,
          entry_type text NOT NULL,
          order_id text,
          operation text NOT NULL,
          amount_cents integer NOT NULL,
          balance_after_cents integer NOT NULL,
          idempotency_key text,
          created_at timestamptz NOT NULL DEFAULT now(),
          CHECK(entry_type IN ('opening','purchase','refund')),
          CHECK(balance_after_cents >= 0)
        );
        CREATE INDEX mockcorp_ledger_order ON mockcorp_ledger(tenant, order_id, id);
        CREATE INDEX mockcorp_ledger_seq ON mockcorp_ledger(tenant, id);

        -- One money movement is written once per idempotency key. A replayed
        -- supplier call must not append a second journal entry.
        CREATE UNIQUE INDEX mockcorp_ledger_once ON mockcorp_ledger(tenant, idempotency_key)
          WHERE idempotency_key IS NOT NULL;

        -- Exactly one opening balance per tenant: migrated history gets a stated
        -- origin instead of an implied one.
        CREATE UNIQUE INDEX mockcorp_ledger_opening ON mockcorp_ledger(tenant)
          WHERE entry_type = 'opening';
    """)


def downgrade():
    op.execute("""
        DROP TABLE IF EXISTS mockcorp_ledger;
        DROP TABLE IF EXISTS procurement_policy_versions;
    """)
