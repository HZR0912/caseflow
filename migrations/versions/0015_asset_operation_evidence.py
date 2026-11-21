"""Atomic before/after evidence for bounded asset restoration."""

from alembic import op

revision = "0015_asset_operation_evidence"
down_revision = "0014_asset_inventory"
branch_labels = None
depends_on = None


def upgrade():
    # Existing directory replacement may update a linked person's active flag.
    # Keep referential integrity at commit while allowing that existing API.
    for table in ("asset_account_links", "asset_mapping_coverage"):
        op.execute(
            f"ALTER TABLE {table} ALTER CONSTRAINT {table}_tenant_person_id_fkey "
            "DEFERRABLE INITIALLY DEFERRED"
        )
    op.execute("""
        CREATE TABLE mockcorp_asset_effects (
            tenant text NOT NULL,
            receipt_key text NOT NULL,
            operation text NOT NULL,
            request_id text NOT NULL,
            resource_id text NOT NULL,
            system text NOT NULL,
            person_id text NOT NULL,
            changes jsonb NOT NULL,
            after_version text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(tenant,receipt_key)
        )
    """)


def downgrade():
    op.drop_table("mockcorp_asset_effects")
    for table in ("asset_account_links", "asset_mapping_coverage"):
        op.execute(
            f"ALTER TABLE {table} ALTER CONSTRAINT {table}_tenant_person_id_fkey NOT DEFERRABLE"
        )
