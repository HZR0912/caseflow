"""Persist a versioned confirmation fingerprint for initial P7 replay."""

import sqlalchemy as sa
from alembic import op

revision = "0030_p7_replay_hash"
down_revision = "0029_procurement_operations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("approval_requests", sa.Column("replay_hash_version", sa.SmallInteger()))
    op.add_column("approval_requests", sa.Column("replay_hash", sa.String(64)))
    op.create_check_constraint(
        "ck_approval_replay_hash_pair",
        "approval_requests",
        "(replay_hash_version IS NULL AND replay_hash IS NULL) OR "
        "(replay_hash_version = 1 AND replay_hash ~ '^[0-9a-f]{64}$')",
    )


def downgrade():
    op.drop_constraint("ck_approval_replay_hash_pair", "approval_requests", type_="check")
    op.drop_column("approval_requests", "replay_hash")
    op.drop_column("approval_requests", "replay_hash_version")
