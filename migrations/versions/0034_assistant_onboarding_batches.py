"""Coordinate single-person assistant sessions with one original aggregate purchase."""

from alembic import op

revision = "0034_onboarding_batches"
down_revision = "0033_assistant_runs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      CREATE TABLE assistant_onboarding_batches (
        id uuid PRIMARY KEY,
        session_id uuid NOT NULL UNIQUE REFERENCES memory_sessions(id),
        tenant text NOT NULL, owner_id text NOT NULL,
        creation_key uuid NOT NULL, input_hash text NOT NULL,
        demand_session_id uuid UNIQUE REFERENCES memory_sessions(id),
        item_ids jsonb NOT NULL CHECK(jsonb_typeof(item_ids)='array'),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(tenant,owner_id,creation_key)
      );
      CREATE TABLE assistant_onboarding_batch_members (
        batch_id uuid NOT NULL REFERENCES assistant_onboarding_batches(id),
        person_id text NOT NULL,
        session_id uuid NOT NULL UNIQUE REFERENCES memory_sessions(id),
        PRIMARY KEY(batch_id,person_id)
      );
    """)


def downgrade():
    op.execute("DROP TABLE assistant_onboarding_batch_members")
    op.execute("DROP TABLE assistant_onboarding_batches")
