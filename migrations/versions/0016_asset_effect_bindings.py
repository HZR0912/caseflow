"""Bind new asset receipts to actual account/person identities; retain legacy evidence."""

from alembic import op

revision = "0016_asset_effect_bindings"
down_revision = "0015_asset_operation_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE mockcorp_asset_effects ADD COLUMN object_bindings jsonb")


def downgrade():
    op.execute("ALTER TABLE mockcorp_asset_effects DROP COLUMN object_bindings")
