"""Private idempotent follow-up explanation cache, not business state."""

from alembic import op

revision = "0035_followup_explanations"
down_revision = "0034_onboarding_batches"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      CREATE TABLE assistant_followup_explanations (
        session_id uuid NOT NULL REFERENCES memory_sessions(id),
        explanation_key uuid NOT NULL, request_kind text NOT NULL, request_id text NOT NULL,
        fact_version text NOT NULL, status text NOT NULL, payload text,
        reserved_usd numeric(18,8) NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(session_id,explanation_key)
      )
    """)


def downgrade():
    op.execute("DROP TABLE assistant_followup_explanations")
