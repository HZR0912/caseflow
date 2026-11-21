"""Enum-only entry routing and usage, without storing user text."""

from alembic import op

revision = "0036_assistant_routings"
down_revision = "0035_followup_explanations"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      CREATE TABLE assistant_routings (
        tenant text NOT NULL, owner_id text NOT NULL, routing_key uuid NOT NULL,
        input_hash text NOT NULL,
        status text NOT NULL CHECK (status IN ('running', 'completed')),
        result jsonb NOT NULL, mode text NOT NULL, provider text NOT NULL, model text NOT NULL,
        model_calls integer NOT NULL DEFAULT 0,
        input_tokens bigint NOT NULL DEFAULT 0, output_tokens bigint NOT NULL DEFAULT 0,
        usage_known boolean NOT NULL DEFAULT true,
        reserved_usd numeric(18,8) NOT NULL DEFAULT 0,
        reported_cost_usd numeric(18,8) NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant, owner_id, routing_key)
      )
    """)


def downgrade():
    op.execute("DROP TABLE assistant_routings")
