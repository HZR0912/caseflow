"""Durable at-most-once reservations for submitted procurement classification."""

from alembic import op

revision = "0043_assistant_aftercare"
down_revision = "0042_seat_refund_claims"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE assistant_aftercare_classifications (
            tenant text NOT NULL,
            owner_id text NOT NULL,
            session_id uuid NOT NULL REFERENCES memory_sessions(id) ON DELETE CASCADE,
            turn_key uuid NOT NULL,
            input_hash text NOT NULL,
            expected_version bigint NOT NULL CHECK (expected_version >= 0),
            reserved_usd numeric(18,8) NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant, owner_id, session_id, turn_key)
        );
        CREATE INDEX assistant_aftercare_classifications_session_idx
            ON assistant_aftercare_classifications (session_id);
    """)


def downgrade():
    op.drop_table("assistant_aftercare_classifications")
